"""Download logic for the media bot: yt-dlp + ffmpeg.

Everything user-facing raises UserError with an Arabic message.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

import requests
import yt_dlp

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "48"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
# compress down to this so the upload has headroom under Telegram's 50 MB bot limit
TARGET_SEND_MB = int(os.getenv("TARGET_SEND_MB", "45"))
TARGET_SEND_BYTES = TARGET_SEND_MB * 1024 * 1024
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "10"))
MAX_DURATION_MIN = int(os.getenv("MAX_DURATION_MIN", "120"))
COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE") or ""
FFMPEG = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = os.getenv("FFPROBE_PATH") or shutil.which("ffprobe") or "ffprobe"

log = logging.getLogger("mediabot.dl")

VIDEO_CAPS = (1080, 720, 480, 360)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv", ".3gp", ".ts"}


class UserError(Exception):
    """An error whose message is ready to show the user (Arabic)."""

    def __init__(self, ar: str, detail: str = ""):
        super().__init__(ar)
        self.ar = ar
        self.detail = detail


@dataclass
class Media:
    path: str = ""
    kind: str = "video"  # video | audio | image | link
    title: str = ""
    duration: int = 0
    width: int = 0
    height: int = 0
    source_url: str = ""
    compressed: bool = False
    original_size: int = 0
    direct_url: str = ""
    part: int = 0
    parts: int = 0

    @property
    def size(self) -> int:
        if not self.path:
            return 0
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0


ProgressCb = Optional[Callable[[str, float, str], None]]


# ---------------------------------------------------------------- errors

_ERROR_MAP = [
    ("sign in to confirm you", "يوتيوب رافض التحميل من السيرفر (طلب تسجيل دخول). محتاج كوكيز يوتيوب تتحمّل على السيرفر."),
    ("failed to extract any player response", "يوتيوب رافض التحميل من السيرفر (طلب تسجيل دخول). محتاج كوكيز يوتيوب تتحمّل على السيرفر."),
    ("confirm you're not a bot", "يوتيوب رافض التحميل من السيرفر (طلب تسجيل دخول). محتاج كوكيز يوتيوب تتحمّل على السيرفر."),
    ("instagram sent an empty media response", "إنستجرام رافض التحميل من غير تسجيل دخول. محتاج كوكيز إنستجرام تتحمّل على السيرفر."),
    ("empty media response", "الموقع رجّع محتوى فاضي، غالبًا محتاج تسجيل دخول (كوكيز)."),
    ("login required", "المحتوى ده محتاج تسجيل دخول، مش متاح من غير حساب."),
    ("requires authentication", "المحتوى ده محتاج تسجيل دخول، مش متاح من غير حساب."),
    ("rate-limit", "الموقع رافض الطلبات دلوقتي (rate limit). جرب بعد شوية."),
    ("private", "المحتوى ده خاص، مش هينفع أحمّله."),
    ("not available", "المحتوى مش متاح (اتشال أو محجوب)."),
    ("unavailable", "المحتوى مش متاح (اتشال أو محجوب)."),
    ("unsupported url", "اللينك ده مش مدعوم."),
    ("is not a valid url", "اللينك مش صحيح."),
    ("http error 404", "اللينك مش موجود (404)."),
    ("http error 403", "الموقع رافض التحميل (403)."),
    ("http error 429", "الموقع رافض الطلبات دلوقتي. جرب بعد شوية."),
    ("geo", "المحتوى محجوب جغرافيًا."),
    ("timed out", "التنزيل خد وقت أطول من المسموح. جرب تاني."),
    ("unable to download webpage", "مش قادر أوصل للموقع. جرب تاني."),
    ("failed to resolve", "مش قادر أوصل للموقع (مشكلة شبكة)."),
    ("no video formats found", "مفيش صيغة قابلة للتحميل في اللينك ده."),
    ("this video is only available for", "المحتوى متاح لمشتركين بس."),
    ("members-only", "المحتوى لأعضاء القناة بس."),
    ("premieres in", "الفيديو لسه مطلعش."),
    ("live event will begin", "البث لسه مبدأش."),
]


def translate_error(raw: str) -> str:
    low = raw.lower()
    for needle, ar in _ERROR_MAP:
        if needle in low:
            return ar
    return "مش قادر أحمّل اللينك ده. السبب: " + _short(raw)


def _short(raw: str, limit: int = 180) -> str:
    line = " ".join(str(raw).split())
    for marker in ("; please report", "Please report", "You might want to", "See  https"):
        if marker in line:
            line = line.split(marker)[0]
    line = line.replace("ERROR: ", "").strip()
    return line[:limit] if line else "سبب غير معروف"


# ---------------------------------------------------------------- yt-dlp

def _base_opts(workdir: str) -> dict:
    opts = {
        "outtmpl": os.path.join(workdir, "%(id).40s.%(ext)s"),
        "paths": {"home": workdir},
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "ignoreerrors": False,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 25,
        "concurrent_fragment_downloads": 3,
        "ffmpeg_location": FFMPEG,
        "nocheckcertificate": True,
        "no_color": True,
        "restrictfilenames": True,
        "trim_file_name": 80,
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


def _extract(url: str, workdir: str, playlist: bool = True) -> dict:
    opts = _base_opts(workdir)
    opts["noplaylist"] = not playlist
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise UserError(translate_error(str(exc)), str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - never leak a stack trace to chat
        raise UserError(translate_error(str(exc)), str(exc)) from exc


def _entries(info: dict) -> list[dict]:
    if not info:
        return []
    if info.get("_type") in ("playlist", "multi_video") and info.get("entries"):
        return [e for e in info["entries"] if e]
    return [info]


def _estimate_bytes(fmt: dict, duration: float) -> Optional[int]:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return int(size)
    tbr = fmt.get("tbr")
    if tbr and duration:
        return int(tbr * 1000 / 8 * duration)
    return None


def choose_height_cap(info: dict) -> int:
    """Pick the biggest height that is likely to fit under the upload limit."""
    duration = float(info.get("duration") or 0)
    formats = [f for f in (info.get("formats") or []) if f.get("vcodec") not in (None, "none")]
    if not formats or not duration:
        return VIDEO_CAPS[0]
    best_audio = 0
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none"):
            est = _estimate_bytes(f, duration) or 0
            best_audio = max(best_audio, est)
    for cap in VIDEO_CAPS:
        candidates = [f for f in formats if (f.get("height") or 0) <= cap]
        if not candidates:
            continue
        # prefer mp4/h264 for Telegram compatibility
        candidates.sort(
            key=lambda f: (
                1 if (f.get("ext") == "mp4" or f.get("vcodec", "").startswith("avc")) else 0,
                f.get("height") or 0,
                f.get("tbr") or 0,
            ),
            reverse=True,
        )
        est = _estimate_bytes(candidates[0], duration)
        if est is None:
            return cap
        if est + best_audio <= MAX_UPLOAD_BYTES * 0.92:
            return cap
    return VIDEO_CAPS[-1]


def _video_format(cap: int) -> str:
    return (
        f"bv*[height<={cap}][ext=mp4]+ba[ext=m4a]/"
        f"b[height<={cap}][ext=mp4]/"
        f"bv*[height<={cap}]+ba/"
        f"b[height<={cap}]/"
        f"bv*+ba/b"
    )


def _duration_of(path: str) -> float:
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=60,
        )
        return float((out.stdout or "0").strip() or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _probe_dims(path: str) -> tuple[int, int]:
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "csv=s=x:p=0", path],
            capture_output=True, text=True, timeout=60,
        )
        w, h = (out.stdout or "0x0").strip().split("x")[:2]
        return int(w), int(h)
    except Exception:  # noqa: BLE001
        return 0, 0


# ---------------------------------------------------------------- post-processing

def shrink_video(src: str, out_path: str, target_bytes: Optional[int] = None) -> str:
    """Re-encode to fit under `target_bytes`, keeping the best resolution that fits.

    One pass: CRF for quality, capped by a bitrate budget so the size is bounded.
    Falls back to a tighter bitrate pass if the first result is still too big.
    """
    target = target_bytes or TARGET_SEND_BYTES
    duration = _duration_of(src) or 1
    _, height = _probe_dims(src)
    total_kbps = int(target * 8 * 0.9 / duration / 1000)
    audio_kbps = 96 if total_kbps > 500 else 64
    video_kbps = max(120, total_kbps - audio_kbps)

    # pick the largest resolution whose budget is still sane at that size
    ladder = [(height or 1080, 1400), (720, 900), (480, 500), (360, 280), (240, 150)]
    target_h = 240
    for cap, min_kbps in ladder:
        if video_kbps >= min_kbps and (not height or cap <= height):
            target_h = cap
            break

    crf = 26 if video_kbps > 1200 else 28
    scale = f"scale=-2:'min({target_h},ih)'"
    attempts = [(crf, video_kbps), (30, int(video_kbps * 0.8))]

    for idx, (q, kbps) in enumerate(attempts):
        out = out_path if idx == 0 else out_path.replace(".mp4", f"_{idx}.mp4")
        cmd = [
            FFMPEG, "-y", "-i", src, "-vf", scale,
            "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main",
            "-pix_fmt", "yuv420p", "-crf", str(q),
            "-maxrate", f"{int(kbps * 1.15)}k", "-bufsize", f"{kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2",
            "-movflags", "+faststart", out,
        ]
        subprocess.run(cmd, capture_output=True, timeout=2400, check=False)
        if os.path.exists(out) and os.path.getsize(out) > 0:
            if os.path.getsize(out) <= target:
                return out
            out_path = out  # keep the smaller attempt as the fallback
    if os.path.exists(out_path) and 0 < os.path.getsize(out_path) <= MAX_UPLOAD_BYTES:
        return out_path
    raise UserError("مقدرتش أضغط الفيديو لحد الحجم المسموح.")



def split_video(src: str, workdir: str, target_bytes: Optional[int] = None,
                max_parts: int = 12) -> list[str]:
    """Cut a video into stream-copied parts (no re-encode, original quality).

    Uses ffmpeg's segment muxer so the timeline is partitioned at keyframes
    (no overlap, no duplicate frames). Retries with shorter segments if a part
    still comes out over the upload limit.
    """
    target = target_bytes or TARGET_SEND_BYTES
    size = os.path.getsize(src)
    duration = _duration_of(src)
    if not duration or duration <= 0:
        raise UserError("مقدرتش أقيس مدة الفيديو عشان أقسّمه.")

    est_parts = max(2, math.ceil(size / (target * 0.85)))
    if est_parts > max_parts:
        raise UserError("الفيديو كبير جدًا على التقسيم.")
    seg = duration / est_parts

    for _attempt in range(3):
        for name in os.listdir(workdir):
            if name.startswith("part_") and name.endswith(".mp4"):
                try:
                    os.remove(os.path.join(workdir, name))
                except OSError:
                    pass
        pattern = os.path.join(workdir, "part_%02d.mp4")
        cmd = [
            FFMPEG, "-y", "-i", src, "-map", "0", "-c", "copy",
            "-f", "segment", "-segment_time", f"{seg:.3f}",
            "-reset_timestamps", "1", pattern,
        ]
        subprocess.run(cmd, capture_output=True, timeout=1800, check=False)
        parts = sorted(
            os.path.join(workdir, n) for n in os.listdir(workdir)
            if n.startswith("part_") and n.endswith(".mp4") and os.path.getsize(os.path.join(workdir, n)) > 0
        )
        if len(parts) >= 2 and len(parts) <= max_parts and all(
            os.path.getsize(p) <= MAX_UPLOAD_BYTES for p in parts
        ):
            return parts
        seg *= 0.7

    raise UserError("التقسيم من غير إعادة ترميز مش مظبوط على الملف ده.")


def url_of(entry: dict) -> str:
    return entry.get("webpage_url") or entry.get("original_url") or entry.get("url") or ""


def direct_link(entry: dict) -> str:
    """Best direct media URL from a yt-dlp entry, for sending instead of a file."""
    formats = [f for f in (entry.get("formats") or []) if f.get("url")]
    if not formats:
        return entry.get("url") or ""
    formats.sort(key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)), reverse=True)
    return formats[0]["url"]


def shrink_audio(src: str, out_path: str, kbps: int = 96) -> str:
    subprocess.run(
        [FFMPEG, "-y", "-i", src, "-c:a", "libmp3lame", "-b:a", f"{kbps}k", out_path],
        capture_output=True, timeout=900, check=False,
    )
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    raise UserError("الصوت كبير ومقدرتش أصغّره.")



# ------------------------------------------------------- tiktok public fallback

TIKTOK_HOSTS = ("tiktok.com", "vt.tiktok.com", "vm.tiktok.com")
TIKWM_HOSTS = tuple(
    h.strip().rstrip("/")
    for h in os.getenv("TIKWM_HOSTS", "https://www.tikwm.com,https://tikwm.com").split(",")
    if h.strip()
)
TIKWM_API = os.getenv("TIKWM_API", "")  # optional single-host override
UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


def is_tiktok(url: str) -> bool:
    host = (urlsplit(url).netloc or "").lower()
    return any(host == h or host.endswith("." + h) for h in TIKTOK_HOSTS)


UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)


def _music_url(data: dict) -> str:
    """The extractor gives music as a plain URL, and sometimes as an object."""
    music = data.get("music")
    if isinstance(music, dict):
        return music.get("play") or music.get("playUrl") or ""
    if isinstance(music, str):
        return music
    info = data.get("music_info")
    if isinstance(info, dict):
        return info.get("play") or ""
    return ""


def _page_html(url: str) -> str:
    """Fetch the post page with plain HTTP first, then through yt-dlp's stack."""
    errors = []
    try:
        resp = requests.get(url, timeout=25, headers={
            "User-Agent": UA_MOBILE,
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.tiktok.com/",
        })
        if resp.status_code == 200 and "__UNIVERSAL_DATA_FOR_REHYDRATION__" in resp.text:
            return resp.text
        errors.append(f"requests: status {resp.status_code}, {len(resp.text or '')} bytes")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"requests: {exc}")
    try:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True,
                "http_headers": {"User-Agent": UA_MOBILE,
                                 "Accept-Language": "en-US,en;q=0.9"}}
        with yt_dlp.YoutubeDL(opts) as ydl:
            handle = ydl.urlopen(url)
            html = handle.read().decode("utf-8", "replace")
        if "__UNIVERSAL_DATA_FOR_REHYDRATION__" in html:
            return html
        errors.append(f"yt-dlp: {len(html)} bytes without post data")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"yt-dlp: {exc}")
    raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.", " | ".join(errors))


def _tiktok_page_info(url: str) -> dict:
    """Read the post straight from tiktok.com when the public API is unavailable."""
    html = _page_html(url)
    match = re.search(r'id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                        f"no rehydration blob in {len(html)} bytes")
    try:
        blob = json.loads(match.group(1))
    except ValueError as exc:
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.", str(exc)) from exc
    scope = blob.get("__DEFAULT_SCOPE__") or {}
    item = (((scope.get("webapp.video-detail") or {}).get("itemInfo") or {})
            .get("itemStruct") or {})
    images: list[str] = []
    for entry in ((item.get("imagePost") or {}).get("images") or []):
        urls = ((entry.get("imageURL") or {}).get("urlList") or [])
        if urls:
            images.append(urls[0])
    video = ((item.get("video") or {}).get("playAddr") or "")
    return {
        "images": images,
        "music": ((item.get("music") or {}).get("playUrl") or ""),
        "title": item.get("desc") or "",
        "play": video,
        "hdplay": video,
    }


def _tiktok_jina_info(url: str) -> dict:
    """Fetch TikWM through Jina Reader with its documented request controls."""
    target = f"https://www.tikwm.com/api/?url={quote(url, safe='')}"
    proxy_url = "https://r.jina.ai/" + target
    headers = {
        "Accept": "text/plain",
        "DNT": "1",
        "X-No-Cache": "true",
    }
    for attempt in range(3):
        try:
            resp = requests.get(proxy_url, timeout=30, headers=headers)
        except Exception as exc:  # noqa: BLE001
            # Do not log the proxy URL: it contains the user-supplied TikTok link.
            raise _JinaTransportError(type(exc).__name__) from exc

        if resp.status_code == 429:
            log.warning("Jina Reader returned HTTP 429 (attempt %s/3)", attempt + 1)
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise UserError("تيك توك مش راضي يديني المحتوى دلوقتي — جرّب بعد دقيقة",
                            "Jina Reader returned HTTP 429 after 3 attempts")
        if resp.status_code != 200:
            log.warning("Jina Reader returned HTTP %s", resp.status_code)
            raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                            f"Jina Reader returned HTTP {resp.status_code}")
        break

    body = resp.text or ""
    start = body.find("{")
    if start < 0:
        log.warning("Jina Reader did not return a TikWM JSON object")
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                        "Jina Reader response did not contain JSON")
    try:
        payload, _ = json.JSONDecoder().raw_decode(body[start:])
    except ValueError as exc:
        log.warning("Jina Reader returned invalid JSON")
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                        "Jina Reader returned invalid JSON") from exc

    if (not isinstance(payload, dict) or payload.get("code") != 0
            or not isinstance(payload.get("data"), dict)):
        log.warning("Jina Reader did not return a successful TikWM result")
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                        "TikWM returned no public media")

    data = payload["data"]
    image_list = data.get("images")
    has_images = isinstance(image_list, list) and any(
        isinstance(item, str) and item.startswith(("http://", "https://"))
        for item in image_list
    )
    has_video = any(data.get(key) for key in ("hdplay", "play", "wmplay"))
    if not (has_images or has_video or _music_url(data)):
        log.warning("Jina Reader TikWM result had no public media URLs")
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                        "TikWM returned no public media")
    return data


class _JinaTransportError(Exception):
    """Jina could not be reached; no response body was available to inspect."""


def _tiktok_public_info(url: str) -> dict:
    """Ask public extractors for media URLs, without an account or cookies."""
    hosts = [TIKWM_API.rstrip("/")] if TIKWM_API else list(TIKWM_HOSTS)
    if not hosts:
        hosts = ["https://www.tikwm.com/api/?url="]
    blocked_hosts: set[str] = set()
    for attempt in range(4):
        host = hosts[attempt % len(hosts)]
        if host in blocked_hosts:
            continue
        endpoint = host if host.endswith("?url=") else host + "/api/?url="
        headers = {
            "User-Agent": UA_MOBILE if attempt % 2 == 0 else UA_DESKTOP,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.tikwm.com/",
        }
        resp = None
        try:
            resp = requests.get(endpoint + quote(url, safe=""), timeout=25, headers=headers)
            if resp.status_code == 403:
                blocked_hosts.add(host)
                log.warning("tiktok public extractor attempt %s returned HTTP 403", attempt + 1)
                if len(blocked_hosts) >= len(set(hosts)):
                    break
                continue
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            status = getattr(resp, "status_code", "?")
            log.warning("tiktok public extractor attempt %s failed: %s (status %s)",
                        attempt + 1, type(exc).__name__, status)
            time.sleep(1.5 * (attempt + 1))
            continue
        if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
            return payload["data"]
        log.warning("tiktok public extractor attempt %s returned HTTP %s, code=%s",
                    attempt + 1, getattr(resp, "status_code", "?"), payload.get("code"))
        time.sleep(1.5)

    try:
        log.info("TikWM unavailable; trying Jina Reader for public media")
        return _tiktok_jina_info(url)
    except _JinaTransportError as exc:
        log.warning("Jina Reader transport failed: %s", str(exc))
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.",
                        "Jina Reader transport failed") from exc


def _download_to(url: str, dest: str) -> str:
    try:
        with requests.get(url, stream=True, timeout=180,
                          headers={"User-Agent": UA_MOBILE}) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in resp.iter_content(1 << 16):
                    if chunk:
                        fh.write(chunk)
    except Exception as exc:  # noqa: BLE001
        raise UserError("نزّلت بيانات الفيديو بس الملف مقدرش يكمل. جرّب تاني.",
                        str(exc)) from exc
    if not os.path.exists(dest) or os.path.getsize(dest) == 0:
        raise UserError("نزّلت الفيديو بس الملف طلع فاضي. جرّب تاني.")
    return dest


def _sniff_image(path: str) -> str:
    """Telegram only accepts jpg/png/webp as photos: name the file by its real bytes."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return path
    ext = ".jpg"
    if head.startswith(b"\x89PNG"):
        ext = ".png"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        ext = ".webp"
    elif head[4:8] == b"ftyp" and b"heic" in head:
        ext = ".heic"
    if path.endswith(ext):
        return path
    target = os.path.splitext(path)[0] + ext
    try:
        os.replace(path, target)
        return target
    except OSError:
        return path


def _tiktok_fallback(url: str, workdir: str, mode: str, progress: ProgressCb,
                     strategy: str = "auto") -> list[Media]:
    data = _tiktok_public_info(url)
    title = (data.get("title") or "فيديو تيك توك").strip()[:120]
    images = data.get("images") or []
    if images and mode != "audio":
        out: list[Media] = []
        for idx, img_url in enumerate(images[:MAX_ITEMS], start=1):
            dest = os.path.join(workdir, f"img{idx:02d}.jpg")
            _download_to(img_url, dest)
            out.append(Media(path=_sniff_image(dest), kind="image", title=title))
        if out:
            music = _music_url(data)
            if music:
                try:
                    audio_path = _download_to(music, os.path.join(workdir, "music.mp3"))
                    out.append(Media(path=audio_path, kind="audio", title=title))
                except UserError as exc:
                    log.warning("tiktok music download failed: %s", exc.detail[:160])
            return out

    media_url = data.get("hdplay") or data.get("play") or data.get("wmplay")
    if not media_url:
        raise UserError("تيك توك رافض السيرفر دلوقتي — جرّب بعد شوية.")
    if progress:
        progress("video", 0, "")
    video_path = _download_to(media_url, os.path.join(workdir, "tiktok.mp4"))

    if mode == "audio":
        music_url = _music_url(data)
        if music_url:
            try:
                audio_path = _download_to(music_url, os.path.join(workdir, "tiktok.mp3"))
                return [Media(path=audio_path, kind="audio", title=title)]
            except UserError:
                pass
        audio_path = shrink_audio(video_path, os.path.join(workdir, "tiktok.mp3"))
        return [Media(path=audio_path, kind="audio", title=title,
                      duration=int(_duration_of(video_path) or 0))]

    duration = data.get("duration") or 0
    return _finish_video(video_path, workdir, title, progress, strategy,
                         {"duration": duration, "webpage_url": url})

# ---------------------------------------------------------------- main entry

def fetch(
    url: str,
    mode: str = "video",
    workdir: Optional[str] = None,
    progress: ProgressCb = None,
    strategy: str = "auto",
) -> list[Media]:
    """Download `url`. mode: video | audio | auto.

    auto  -> video for video posts, images for image posts/carousels
    audio -> mp3 only
    """
    workdir = workdir or tempfile.mkdtemp(prefix="mediabot-")
    try:
        info = _extract(url, workdir)
    except UserError:
        if is_tiktok(url):
            log.info("yt-dlp failed for %s, trying public tiktok extractor", url)
            out = _tiktok_fallback(url, workdir, mode, progress, strategy)
            for media in out:
                media.source_url = url
            return out
        raise
    entries = _entries(info)
    if not entries:
        raise UserError("مفيش حاجة في اللينك ده أقدر أحمّلها.")

    truncated = False
    if len(entries) > MAX_ITEMS:
        entries = entries[:MAX_ITEMS]
        truncated = True

    out: list[Media] = []
    for entry in entries:
        out.extend(_one(entry, workdir, mode, progress, strategy))

    if not out:
        raise UserError("اللينك اتحمّل بس مفيش ملف نافع طلع منه.")

    for media in out:
        media.source_url = url
    if truncated:
        out[0].title = (out[0].title + " (أول ١٠ عناصر)").strip()
    return out


def probe_plan(url: str) -> dict:
    """Look before downloading: title, duration and estimated size of the best pick.

    Returns {} when the plan cannot be estimated. Raises UserError for a bad link.
    """
    workdir = tempfile.mkdtemp(prefix="mediabot-probe-")
    try:
        try:
            info = _extract(url, workdir)
        except UserError:
            if not is_tiktok(url):
                raise
            data = _tiktok_public_info(url)
            if data.get("images"):
                return {"image": True, "title": data.get("title") or ""}
            size = int(data.get("hd_size") or data.get("size") or 0)
            return {
                "title": data.get("title") or "",
                "duration": float(data.get("duration") or 0),
                "est_bytes": size,
                "height": 0,
            }
        entries = _entries(info)
        if not entries:
            return {}
        if len(entries) > 1:
            return {"multi": True, "count": len(entries), "title": info.get("title") or ""}
        entry = entries[0]
        ext = (entry.get("ext") or "").lower()
        if ("." + ext) in IMAGE_EXTS:
            return {"image": True, "title": entry.get("title") or ""}
        duration = float(entry.get("duration") or 0)
        cap = choose_height_cap(entry)
        best_video = 0
        best_audio = 0
        for fmt in entry.get("formats") or []:
            est = _estimate_bytes(fmt, duration) or 0
            if fmt.get("vcodec") in (None, "none"):
                if fmt.get("acodec") not in (None, "none"):
                    best_audio = max(best_audio, est)
                continue
            if (fmt.get("height") or 0) <= cap:
                best_video = max(best_video, est)
        return {
            "title": entry.get("title") or "",
            "duration": duration,
            "est_bytes": best_video + best_audio,
            "height": cap,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _one(entry: dict, workdir: str, mode: str, progress: ProgressCb,
         strategy: str = "auto") -> list[Media]:
    ext = (entry.get("ext") or "").lower()
    has_video = entry.get("vcodec") not in (None, "none")
    has_audio = entry.get("acodec") not in (None, "none")
    is_image = ("." + ext) in IMAGE_EXTS or (
        not has_video
        and not has_audio
        and not entry.get("formats")
        and ("." + ext) not in VIDEO_EXTS
        and bool(entry.get("url"))
    )

    title = entry.get("title") or entry.get("description") or entry.get("id") or "ملف"
    title = " ".join(str(title).split())[:180]

    if mode == "audio" and not is_image:
        return _download_audio(entry, workdir, title, progress)

    if is_image:
        return _download_image(entry, workdir, title, progress)

    duration = float(entry.get("duration") or 0)
    if duration and duration > MAX_DURATION_MIN * 60:
        raise UserError(
            f"الفيديو طويل ({int(duration // 60)} دقيقة). تليجرام بيسمح بـ {MAX_UPLOAD_MB} ميجا بس، "
            "فمش هينفع يتبعت كامل."
        )
    return _download_video(entry, workdir, title, progress, strategy)


def _hooks(progress: ProgressCb, label: str) -> list:
    hook = _hook(progress, label)
    return [hook] if hook else []


def _hook(progress: ProgressCb, label: str):
    if progress is None:
        return None
    state = {"last": 0.0}

    def _cb(d: dict) -> None:
        if d.get("status") != "downloading":
            return
        now = __import__("time").time()
        if now - state["last"] < 3:
            return
        state["last"] = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        done = d.get("downloaded_bytes") or 0
        pct = (done / total * 100) if total else 0
        speed = d.get("_speed_str") or ""
        progress(label, pct, speed.strip())

    return _cb


def _download_video(entry: dict, workdir: str, title: str, progress: ProgressCb,
                    strategy: str = "auto") -> list[Media]:
    cap = choose_height_cap(entry)
    opts = _base_opts(workdir)
    opts.update({
        "format": _video_format(cap),
        "merge_output_format": "mp4",
        "progress_hooks": _hooks(progress, "video"),
        "format_sort": ["res", "ext:mp4:m4a", "codec:h264"],
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.process_ie_result(entry, download=True) or entry
            path = ydl.prepare_filename(info)
    except yt_dlp.utils.DownloadError as exc:
        raise UserError(translate_error(str(exc)), str(exc)) from exc

    path = _resolve_file(path, workdir)
    if not path:
        raise UserError("نزّلت الفيديو بس مقدرتش ألاقي الملف.")

    return _finish_video(path, workdir, title, progress, strategy, entry)


def _finish_video(path: str, workdir: str, title: str, progress: ProgressCb,
                  strategy: str = "auto", entry: Optional[dict] = None) -> list[Media]:
    """Shared size handling: original quality first, split, then compress."""
    entry = entry or {}
    original_size = os.path.getsize(path)

    # 1) big file -> cut into original-quality parts (stream copy, no re-encode)
    if original_size > MAX_UPLOAD_BYTES and strategy in ("auto", "split"):
        if progress:
            progress("split", 0, str(original_size))
        try:
            part_paths = split_video(path, workdir, TARGET_SEND_BYTES)
            medias = []
            for idx, part_path in enumerate(part_paths, start=1):
                w, h = _probe_dims(part_path)
                medias.append(Media(
                    path=part_path, kind="video", title=title,
                    duration=int(_duration_of(part_path) or 0),
                    width=w, height=h, part=idx, parts=len(part_paths),
                ))
            return medias
        except UserError:
            pass

    if original_size > MAX_UPLOAD_BYTES:
        # 2) split failed or the user asked for compression -> compress
        if progress:
            progress("compress", 0, str(original_size))
        try:
            path = shrink_video(path, os.path.join(workdir, "shrunk.mp4"), TARGET_SEND_BYTES)
            compressed = True
        except UserError:
            link = direct_link(entry)
            if link:
                return [Media(kind="link", title=title, direct_url=link, source_url=url_of(entry))]
            raise

        if os.path.getsize(path) > MAX_UPLOAD_BYTES:
            link = direct_link(entry)
            if link:
                return [Media(kind="link", title=title, direct_url=link, source_url=url_of(entry))]
            raise UserError(
                f"الفيديو أكبر من {MAX_UPLOAD_MB} ميجا حتى بعد الضغط. جرّب رابط أقصر."
            )
        w, h = _probe_dims(path)
        return [Media(
            path=path, kind="video", title=title,
            duration=int(_duration_of(path) or entry.get("duration") or 0),
            width=w, height=h, compressed=True, original_size=original_size,
        )]

    w, h = _probe_dims(path)
    return [Media(
        path=path,
        kind="video",
        title=title,
        duration=int(_duration_of(path) or entry.get("duration") or 0),
        width=w,
        height=h,
    )]


def _download_audio(entry: dict, workdir: str, title: str, progress: ProgressCb) -> list[Media]:
    opts = _base_opts(workdir)
    opts.update({
        "format": "bestaudio/best",
        "progress_hooks": _hooks(progress, "audio"),
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.process_ie_result(entry, download=True) or entry
    except yt_dlp.utils.DownloadError as exc:
        raise UserError(translate_error(str(exc)), str(exc)) from exc

    mp3s = sorted(
        (os.path.join(workdir, f) for f in os.listdir(workdir) if f.lower().endswith(".mp3")),
        key=os.path.getmtime,
    )
    if not mp3s:
        raise UserError("مفيش صوت في اللينك ده.")
    path = mp3s[-1]

    if os.path.getsize(path) > MAX_UPLOAD_BYTES:
        for kbps in (128, 96, 64):
            candidate = os.path.join(workdir, f"small_{kbps}.mp3")
            path = shrink_audio(path, candidate, kbps)
            if os.path.getsize(path) <= MAX_UPLOAD_BYTES:
                break
    if os.path.getsize(path) > MAX_UPLOAD_BYTES:
        raise UserError(f"الصوت أكبر من {MAX_UPLOAD_MB} ميجا حتى بعد الضغط.")

    return [Media(
        path=path,
        kind="audio",
        title=title,
        duration=int(_duration_of(path) or 0),
    )]


def _download_image(entry: dict, workdir: str, title: str, progress: ProgressCb) -> list[Media]:
    opts = _base_opts(workdir)
    opts["progress_hooks"] = _hooks(progress, "image")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.process_ie_result(entry, download=True) or entry
            path = ydl.prepare_filename(info)
    except yt_dlp.utils.DownloadError as exc:
        raise UserError(translate_error(str(exc)), str(exc)) from exc

    path = _resolve_file(path, workdir)
    if not path:
        raise UserError("نزّلت الصورة بس مقدرتش ألاقي الملف.")
    return [Media(path=path, kind="image", title=title)]


def _resolve_file(path: str, workdir: str) -> Optional[str]:
    if path and os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    base, _ = os.path.splitext(path or "")
    for ext in (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".jpg", ".jpeg", ".png", ".webp"):
        candidate = base + ext
        if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    # last resort: newest file in the workdir
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    files = [f for f in files if os.path.isfile(f) and os.path.getsize(f) > 0]
    return max(files, key=os.path.getmtime) if files else None
