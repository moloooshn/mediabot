"""Download logic for the media bot: yt-dlp + ffmpeg.

Everything user-facing raises UserError with an Arabic message.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional

import yt_dlp

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "48"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "10"))
MAX_DURATION_MIN = int(os.getenv("MAX_DURATION_MIN", "120"))
COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE") or ""
FFMPEG = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = os.getenv("FFPROBE_PATH") or shutil.which("ffprobe") or "ffprobe"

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
    path: str
    kind: str  # video | audio | image
    title: str = ""
    duration: int = 0
    width: int = 0
    height: int = 0
    source_url: str = ""

    @property
    def size(self) -> int:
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

def shrink_video(src: str, out_path: str) -> str:
    """Re-encode to fit under MAX_UPLOAD_BYTES by computing a bitrate budget."""
    duration = _duration_of(src) or 1
    budget_bits = MAX_UPLOAD_BYTES * 8 * 0.88
    total_kbps = max(180, int(budget_bits / duration / 1000))
    audio_kbps = 96 if total_kbps > 400 else 64
    video_kbps = max(120, total_kbps - audio_kbps)
    width, height = _probe_dims(src)
    scale = "scale='min(1280,iw)':-2"
    if height and height <= 720:
        scale = "scale='min(960,iw)':-2"
    cmd = [
        FFMPEG, "-y", "-i", src, "-vf", scale,
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.25)}k",
        "-bufsize", f"{video_kbps * 2}k",
        "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2",
        "-movflags", "+faststart", out_path,
    ]
    subprocess.run(cmd, capture_output=True, timeout=1800, check=False)
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    raise UserError("الفيديو كبير ومقدرتش أصغّره. جرب جودة أقل أو فيديو أقصر.")


def shrink_audio(src: str, out_path: str, kbps: int = 96) -> str:
    subprocess.run(
        [FFMPEG, "-y", "-i", src, "-c:a", "libmp3lame", "-b:a", f"{kbps}k", out_path],
        capture_output=True, timeout=900, check=False,
    )
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    raise UserError("الصوت كبير ومقدرتش أصغّره.")


# ---------------------------------------------------------------- main entry

def fetch(
    url: str,
    mode: str = "video",
    workdir: Optional[str] = None,
    progress: ProgressCb = None,
) -> list[Media]:
    """Download `url`. mode: video | audio | auto.

    auto  -> video for video posts, images for image posts/carousels
    audio -> mp3 only
    """
    workdir = workdir or tempfile.mkdtemp(prefix="mediabot-")
    info = _extract(url, workdir)
    entries = _entries(info)
    if not entries:
        raise UserError("مفيش حاجة في اللينك ده أقدر أحمّلها.")

    truncated = False
    if len(entries) > MAX_ITEMS:
        entries = entries[:MAX_ITEMS]
        truncated = True

    out: list[Media] = []
    for entry in entries:
        out.extend(_one(entry, workdir, mode, progress))

    if not out:
        raise UserError("اللينك اتحمّل بس مفيش ملف نافع طلع منه.")

    for media in out:
        media.source_url = url
    if truncated:
        out[0].title = (out[0].title + " (أول ١٠ عناصر)").strip()
    return out


def _one(entry: dict, workdir: str, mode: str, progress: ProgressCb) -> list[Media]:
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
    return _download_video(entry, workdir, title, progress)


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


def _download_video(entry: dict, workdir: str, title: str, progress: ProgressCb) -> list[Media]:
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

    if os.path.getsize(path) > MAX_UPLOAD_BYTES:
        shrunk = os.path.join(workdir, "shrunk_" + os.path.basename(path))
        path = shrink_video(path, shrunk)
    if os.path.getsize(path) > MAX_UPLOAD_BYTES:
        raise UserError(
            f"الفيديو أكبر من {MAX_UPLOAD_MB} ميجا حتى بعد الضغط. جرّب رابط أقصر."
        )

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
