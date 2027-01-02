"""Telegram webhook bot: send a link, get the media back.

Run: uvicorn bot:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import datetime
import hmac
import logging
import os
import random
import re
import shutil
import string
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import requests

import downloader as dl
import texts
from telegram_api import Telegram, TelegramError

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("mediabot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()
MAX_JOBS = int(os.getenv("WORKERS", "2"))
MAX_PER_USER = int(os.getenv("MAX_PER_USER", "2"))

ALLOWED: set[int] = set()
for _part in re.split(r"[,\s]+", os.getenv("ALLOWED_USER_IDS", "").strip()):
    if _part.lstrip("-").isdigit():
        ALLOWED.add(int(_part))

GATE_CHANNEL = (os.getenv("CHANNEL_ID", "").strip()
                or os.getenv("CHANNEL_USERNAME", "").strip())
if GATE_CHANNEL and not GATE_CHANNEL.startswith("@") and not GATE_CHANNEL.lstrip("-").isdigit():
    GATE_CHANNEL = "@" + GATE_CHANNEL
GATE_URL = os.getenv("CHANNEL_URL", "").strip()
if not GATE_URL and GATE_CHANNEL.startswith("@"):
    GATE_URL = "https://t.me/" + GATE_CHANNEL.lstrip("@")

DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "20"))
QUOTA_OFFSET_HOURS = int(os.getenv("QUOTA_OFFSET_HOURS", "2"))
USAGE: dict[int, tuple[str, int]] = {}
USAGE_LOCK = threading.Lock()

MEMBERSHIP: dict[int, tuple[Optional[bool], float]] = {}
MEMBERSHIP_TTL = int(os.getenv("MEMBERSHIP_TTL_SECONDS", "600"))
GATE_PENDING: dict[int, tuple[str | list[str], str]] = {}
GATE_WARNED: set[int] = set()

URL_RE = re.compile(r"https?://[^\s<>\"',،؛]+", re.IGNORECASE)
SUPPORTED_HOSTS = (
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "instagram.com", "instagr.am",
    "tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "facebook.com", "fb.watch", "fb.com",
    "twitter.com", "x.com",
    "pinterest.com", "pin.it",
    "snapchat.com", "reddit.com", "vimeo.com", "dailymotion.com",
)

TG = Telegram(TOKEN)
UPDATES = ThreadPoolExecutor(max_workers=4, thread_name_prefix="upd")
JOBS = ThreadPoolExecutor(max_workers=MAX_JOBS, thread_name_prefix="job")

STARTED_AT = time.time()
UPDATES_TOTAL = 0
LAST_UPDATE_AT: Optional[float] = None
LAST_ERROR: Optional[str] = None
STATS_LOCK = threading.Lock()
SEEN_UPDATES: set[int] = set()
SEEN_LOCK = threading.Lock()
SEEN_MAX = 5000


def _note_error(message: str) -> None:
    """Keep the newest failure visible on /healthz so a monitor can see it."""
    global LAST_ERROR
    LAST_ERROR = time.strftime("%Y-%m-%d %H:%M:%S") + " " + message[:300]


def keepalive_enabled() -> bool:
    """Self-ping so a free host never idles the service out from under the bot."""
    flag = os.getenv("KEEPALIVE", "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return True
    return bool(PUBLIC_URL)


def start_tiktok_selfcheck() -> None:
    """Probe the public extractors at boot so the log shows what this host can reach."""
    target = os.getenv("TIKTOK_SELFCHECK_URL", "").strip()
    if not target:
        return

    def probe() -> None:
        import json as _json
        from urllib.parse import quote as _quote

        mobile = {
            "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                           "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                           "Mobile/15E148 Safari/604.1"),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.tiktok.com/",
            "Origin": "https://www.tiktok.com",
        }
        q = _quote(target, safe="")
        tests = [
            ("tikwm+fullheaders", "GET", f"https://www.tikwm.com/api/?url={q}", None),
            ("douyin.wtf", "GET", f"https://api.douyin.wtf/api/hybrid/video_data?url={q}&minimal=true", None),
            ("tiklydown", "GET", f"https://api.tiklydown.eu.org/api/download?url={q}", None),
            ("tikmate", "POST", "https://api.tikmate.app/api/lookup", {"url": target}),
            ("tiktok-oembed", "GET", f"https://www.tiktok.com/oembed?url={q}", None),
        ]
        for name, method, url, form in tests:
            try:
                if method == "POST":
                    r = requests.post(url, data=form, timeout=20, headers=mobile)
                else:
                    r = requests.get(url, timeout=20, headers=mobile)
                body = r.text or ""
                snippet = body.strip().replace("\n", " ")[:90]
                log.info("probe[%s] %s %s %s", name, r.status_code,
                         r.headers.get("content-type", "?"), snippet)
            except Exception as exc:  # noqa: BLE001
                log.warning("probe[%s] failed: %s", name, str(exc)[:160])

    threading.Thread(target=probe, name="tiktok-selfcheck", daemon=True).start()


def start_keepalive() -> None:
    if not keepalive_enabled():
        log.info("keepalive: off")
        return
    if not PUBLIC_URL:
        log.warning("keepalive: no public URL, skipped")
        return
    interval = max(120, int(os.getenv("KEEPALIVE_INTERVAL_SECONDS", "600")))
    url = PUBLIC_URL.rstrip("/") + "/healthz"

    def loop() -> None:
        while True:
            time.sleep(interval)
            try:
                resp = requests.get(url, timeout=30)
                log.info("keepalive ping -> %s", resp.status_code)
            except Exception as exc:  # noqa: BLE001
                log.warning("keepalive ping failed: %s", exc)

    threading.Thread(target=loop, name="keepalive", daemon=True).start()
    log.info("keepalive: every %ss -> %s", interval, url)


USER_ACTIVE: dict[int, int] = {}
USER_LOCK = threading.Lock()
PENDING: dict[str, tuple[str, float]] = {}  # key -> (url, created_at)
PENDING_LOCK = threading.Lock()

app = FastAPI(title="mediabot", docs_url=None, redoc_url=None)


# ------------------------------------------------------------------ helpers

def extract_urls(text: str) -> list[str]:
    """Return every URL in message order, trimming trailing punctuation."""
    return [match.group(0).rstrip(").,،؛»\"'") for match in URL_RE.finditer(text or "")]


def extract_url(text: str) -> Optional[str]:
    urls = extract_urls(text)
    return urls[0] if urls else None


def is_supported(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain)
               for domain in SUPPORTED_HOSTS)


def _human_size(num: int) -> str:
    if num >= 1024 * 1024:
        return f"{num / (1024 * 1024):.1f} ميجا"
    return f"{max(1, num // 1024)} كيلو"


def _remember(url: str) -> str:
    key = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    with PENDING_LOCK:
        now = time.time()
        for k, (_, ts) in list(PENDING.items()):
            if now - ts > 7200:
                PENDING.pop(k, None)
        PENDING[key] = (url, now)
    return key


def _recall(key: str) -> Optional[str]:
    with PENDING_LOCK:
        item = PENDING.get(key)
    return item[0] if item else None


def gate_enabled() -> bool:
    return bool(GATE_CHANNEL)


def check_membership(user_id: int, fresh: bool = False) -> Optional[bool]:
    """True = member, False = not a member, None = cannot verify (bot not admin)."""
    now = time.time()
    if not fresh:
        cached = MEMBERSHIP.get(user_id)
        if cached and now - cached[1] < MEMBERSHIP_TTL:
            return cached[0]
    try:
        res = TG.call("getChatMember", chat_id=GATE_CHANNEL, user_id=user_id) or {}
    except TelegramError as exc:
        desc = exc.description.lower()
        if "user not found" in desc or "participant" in desc:
            MEMBERSHIP[user_id] = (False, now)
            return False
        log.error(
            "subscription gate cannot verify membership on %s: %s "
            "(add the bot as an admin of the channel; the gate stays open until then)",
            GATE_CHANNEL, exc,
        )
        MEMBERSHIP[user_id] = (None, now)
        return None
    status = res.get("status", "")
    member = status in ("creator", "administrator", "member") or (
        status == "restricted" and bool(res.get("is_member"))
    )
    MEMBERSHIP[user_id] = (member, now)
    return member


def send_gate(chat_id: int) -> None:
    markup = {"inline_keyboard": [[{"text": texts.GATE_BUTTON, "callback_data": "gate:check"}]]}
    body = texts.GATE.format(link=GATE_URL) if GATE_URL else texts.GATE_NO_LINK
    try:
        TG.send_message(chat_id, body, reply_markup=markup)
    except TelegramError as exc:
        log.warning("could not deliver gate message to %s: %s", chat_id, exc)


def _today() -> str:
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=QUOTA_OFFSET_HOURS)
    return now.strftime("%Y-%m-%d")


def quota_used(user_id: int) -> int:
    with USAGE_LOCK:
        day, count = USAGE.get(user_id, (_today(), 0))
        if day != _today():
            return 0
        return count


def quota_charge(user_id: int) -> None:
    with USAGE_LOCK:
        day, count = USAGE.get(user_id, (_today(), 0))
        if day != _today():
            count = 0
        USAGE[user_id] = (_today(), count + 1)


def quota_left(user_id: int) -> int:
    if DAILY_LIMIT <= 0:
        return 10 ** 9
    return max(0, DAILY_LIMIT - quota_used(user_id))


def _slot(user_id: int) -> bool:
    with USER_LOCK:
        active = USER_ACTIVE.get(user_id, 0)
        if active >= MAX_PER_USER:
            return False
        USER_ACTIVE[user_id] = active + 1
        return True


def _free(user_id: int) -> None:
    with USER_LOCK:
        USER_ACTIVE[user_id] = max(0, USER_ACTIVE.get(user_id, 1) - 1)


# ------------------------------------------------------------------ sending

def _human(num: int) -> str:
    return _human_size(num) if num else "0"


def send_media(chat_id: int, medias: list[dl.Media], with_mp3_button: bool = True) -> None:
    videos = [m for m in medias if m.kind == "video"]
    audios = [m for m in medias if m.kind == "audio"]
    images = [m for m in medias if m.kind == "image"]
    links = [m for m in medias if m.kind == "link"]

    for media in links:
        TG.send_message(
            chat_id,
            texts.DIRECT_LINK.format(limit=dl.TARGET_SEND_MB, url=media.direct_url),
        )

    if images:
        caption = images[0].title
        for start in range(0, len(images), 10):
            chunk = images[start:start + 10]
            try:
                if len(chunk) == 1:
                    TG.send_photo(chat_id, chunk[0].path, caption=caption if start == 0 else "")
                else:
                    TG.send_media_group(chat_id, [c.path for c in chunk],
                                        caption=caption if start == 0 else "")
            except TelegramError as exc:
                log.warning("photo send failed (%s), falling back to document", exc)
                for item in chunk:
                    TG.send_document(chat_id, item.path, caption=item.title)

    for media in audios:
        TG.send_audio(chat_id, media.path, title=media.title, duration=media.duration)

    for media in videos:
        caption = media.title[:900]
        if media.parts:
            caption = texts.PART_NOTE.format(i=media.part, n=media.parts) + "\n" + caption
        if media.compressed:
            caption = texts.COMPRESSED_NOTE.format(
                before=_human(media.original_size), after=_human(media.size),
                limit=dl.TARGET_SEND_MB,
            ) + "\n" + caption
        markup = None
        if with_mp3_button and media.source_url and media.part in (0, 1):
            markup = {"inline_keyboard": [[{
                "text": texts.MP3_BUTTON,
                "callback_data": "mp3:" + _remember(media.source_url),
            }]]}
        try:
            TG.send_video(
                chat_id, media.path, caption=caption,
                duration=media.duration, width=media.width, height=media.height,
                reply_markup=markup,
            )
        except TelegramError as exc:
            if "too big" in exc.description.lower() or exc.code == 413:
                TG.send_message(chat_id, texts.TG_TOO_BIG)
                continue
            log.warning("sendVideo failed (%s), trying document", exc)
            TG.send_document(chat_id, media.path, caption=caption)


# ------------------------------------------------------------------ job

def run_job(chat_id: int, user_id: int, url: str, mode: str, strategy: str = "auto",
            release_slot: bool = True) -> None:
    started_at = time.time()
    status_id = None
    workdir = None
    try:
        status = TG.send_message(chat_id, texts.FETCHING)
        status_id = status.get("message_id")
    except TelegramError as exc:
        log.warning("cannot send status message: %s", exc)

    last_edit = {"at": 0.0}

    def progress(kind: str, pct: float, speed: str) -> None:
        if not status_id:
            return
        if kind in ("compress", "split"):
            template = texts.SPLITTING if kind == "split" else texts.COMPRESSING
            try:
                TG.edit_message(
                    chat_id, status_id,
                    template.format(size=_human(int(speed or 0))),
                )
            except TelegramError:
                pass
            return
        now = time.time()
        if now - last_edit["at"] < 4:
            return
        last_edit["at"] = now
        label = "الصوت" if kind == "audio" else "الفيديو" if kind == "video" else "الصور"
        speed_txt = f" · {speed}" if speed else ""
        try:
            TG.edit_message(chat_id, status_id,
                            texts.DOWNLOADING.format(kind=label, pct=int(pct), speed=speed_txt))
        except TelegramError:
            pass

    try:
        if strategy == "auto":
            try:
                plan = dl.probe_plan(url)
            except dl.UserError as exc:
                plan = {}
                log.info("probe failed for %s: %s", url, exc.ar)
            est = int(plan.get("est_bytes") or 0)
            if est > dl.MAX_UPLOAD_BYTES * 0.95 and not plan.get("multi"):
                key = _remember(url)
                _free(user_id)
                markup = {"inline_keyboard": [[
                    {"text": texts.SPLIT_BTN, "callback_data": f"big:split:{key}"},
                    {"text": texts.COMPRESS_BTN, "callback_data": f"big:compress:{key}"},
                ]]}
                if status_id:
                    try:
                        TG.edit_message(
                            chat_id, status_id,
                            texts.BIG_CHOICE.format(size=_human(est)),
                            reply_markup=markup,
                        )
                    except TelegramError:
                        TG.send_message(chat_id, texts.BIG_CHOICE.format(size=_human(est)),
                                        reply_markup=markup)
                else:
                    TG.send_message(chat_id, texts.BIG_CHOICE.format(size=_human(est)),
                                    reply_markup=markup)
                log.info("big file choice offered for %s (~%s MB)", url, est // (1024 * 1024))
                return

        medias = dl.fetch(url, mode=mode, progress=progress, strategy=strategy)
        workdir = os.path.dirname(medias[0].path)

        total = sum(m.size for m in medias)
        if status_id:
            try:
                TG.edit_message(chat_id, status_id, texts.UPLOADING.format(size=_human_size(total)))
            except TelegramError:
                pass

        send_media(chat_id, medias, with_mp3_button=(mode != "audio"))
        quota_charge(user_id)
        if status_id:
            TG.delete_message(chat_id, status_id)
        global LAST_ERROR
        LAST_ERROR = None
        log.info(
            "delivered %s file(s) to chat %s for %s (strategy=%s, parts=%s, compressed=%s, %ss)",
            len(medias), chat_id, url, strategy,
            medias[0].parts if medias else 0,
            any(m.compressed for m in medias),
            int(time.time() - started_at),
        )

    except dl.UserError as exc:
        _note_error(f"user error: {exc.ar}")
        log.info("user error for %s: %s | %s", url, exc.ar, exc.detail[:200])
        msg = "❌ " + exc.ar
        if status_id:
            try:
                TG.edit_message(chat_id, status_id, msg)
            except TelegramError:
                TG.send_message(chat_id, msg)
        else:
            TG.send_message(chat_id, msg)
    except TelegramError as exc:
        _note_error(f"telegram error: {exc}")
        log.warning("telegram error for %s: %s", url, exc)
        if status_id:
            TG.delete_message(chat_id, status_id)
        if "too big" in exc.description.lower():
            TG.send_message(chat_id, texts.TG_TOO_BIG)
    except Exception as exc:  # noqa: BLE001
        log.exception("unexpected failure for %s", url)
        try:
            TG.send_message(chat_id, texts.GENERIC_ERROR)
        except TelegramError:
            pass
    finally:
        if release_slot:
            _free(user_id)
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        elif os.getenv("TMPDIR"):
            pass


def run_batch(chat_id: int, user_id: int, urls: list[str], mode: str,
              strategy: str = "auto") -> None:
    """Run links in order, releasing each item before starting the next."""
    try:
        for url in urls:
            if DAILY_LIMIT > 0 and quota_left(user_id) <= 0:
                TG.send_message(chat_id, texts.DAILY_LIMIT.format(limit=DAILY_LIMIT))
                break
            try:
                run_job(chat_id, user_id, url, mode, strategy, release_slot=False)
            except Exception as exc:  # noqa: BLE001 - isolate unexpected per-link failures
                log.exception("batch item failed for %s: %s", url, exc)
                try:
                    TG.send_message(chat_id, texts.GENERIC_ERROR)
                except TelegramError:
                    pass
    finally:
        _free(user_id)


def enqueue(chat_id: int, user_id: int, url: str | list[str], mode: str,
            strategy: str = "auto") -> None:
    if gate_enabled():
        state = check_membership(user_id)
        if state is False:
            GATE_PENDING[user_id] = (url, mode)
            log.info("gate blocked user %s (not a member of %s) for %s", user_id, GATE_CHANNEL, url)
            send_gate(chat_id)
            return
        if state is None and user_id not in GATE_WARNED:
            GATE_WARNED.add(user_id)
            TG.send_message(chat_id, texts.GATE_UNAVAILABLE)
    if DAILY_LIMIT > 0 and quota_left(user_id) <= 0:
        log.info("daily quota reached for user %s (%s/%s)", user_id, quota_used(user_id), DAILY_LIMIT)
        TG.send_message(chat_id, texts.DAILY_LIMIT.format(limit=DAILY_LIMIT))
        return
    if not _slot(user_id):
        TG.send_message(chat_id, texts.QUEUED.format(n=MAX_PER_USER))
        return
    JOBS.submit(run_batch if isinstance(url, list) else run_job,
                chat_id, user_id, url, mode, strategy)


# ------------------------------------------------------------------ routing

def handle_update(update: dict) -> None:
    try:
        if "callback_query" in update:
            _handle_callback(update["callback_query"])
        elif "message" in update:
            _handle_message(update["message"])
    except Exception as exc:  # noqa: BLE001
        _note_error(f"route failed: {exc}")
        log.exception("failed to route update")


def _handle_callback(cb: dict) -> None:
    data = cb.get("data") or ""
    chat_id = (cb.get("message") or {}).get("chat", {}).get("id")
    user_id = (cb.get("from") or {}).get("id") or chat_id
    if not chat_id:
        return

    if data == "gate:check":
        state = check_membership(user_id, fresh=True)
        if state:
            TG.answer_callback(cb.get("id", ""), "تمام ✅")
            pending = GATE_PENDING.pop(user_id, None)
            if pending:
                enqueue(chat_id, user_id, pending[0], pending[1])
            else:
                TG.send_message(chat_id, texts.GATE_OK)
        else:
            TG.answer_callback(cb.get("id", ""), "لسه مش مشترك")
            TG.send_message(chat_id, texts.GATE_STILL)
        return

    if data.startswith("big:"):
        _, choice, key = (data.split(":", 2) + ["", ""])[:3]
        url = _recall(key)
        TG.answer_callback(cb.get("id", ""),
                           texts.CHOSEN_SPLIT if choice == "split" else texts.CHOSEN_COMPRESS)
        if ALLOWED and user_id not in ALLOWED:
            TG.send_message(chat_id, texts.NOT_ALLOWED.format(user_id=user_id))
            return
        if not url:
            TG.send_message(chat_id, "اللينك ده انتهت صلاحيته. ابعته تاني.")
            return
        enqueue(chat_id, user_id, url, "video", "split" if choice == "split" else "compress")
        return

    TG.answer_callback(cb.get("id", ""), "بجهّز الصوت...")
    if not data.startswith("mp3:") or not chat_id:
        return
    if ALLOWED and user_id not in ALLOWED:
        TG.send_message(chat_id, texts.NOT_ALLOWED.format(user_id=user_id))
        return
    url = _recall(data[4:])
    if not url:
        TG.send_message(chat_id, "اللينك ده انتهت صلاحيته. ابعته تاني مع /mp3.")
        return
    enqueue(chat_id, user_id, url, "audio")


def _handle_message(msg: dict) -> None:
    chat_id = msg.get("chat", {}).get("id")
    user_id = (msg.get("from") or {}).get("id") or chat_id
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not chat_id:
        return

    if ALLOWED and user_id not in ALLOWED:
        TG.send_message(chat_id, texts.NOT_ALLOWED.format(user_id=user_id))
        return

    lowered = text.lower()
    command = lowered.split()[0].split("@")[0] if lowered.startswith("/") else ""

    if command in ("/start", "/help"):
        TG.send_message(chat_id, texts.START)
        return
    if command == "/id":
        TG.send_message(chat_id, f"chat_id: {chat_id}\nuser_id: {user_id}")
        return

    mode = "video"
    if command == "/mp3":
        mode = "audio"
        text = text[len(text.split()[0]):].strip()

    urls = extract_urls(text)
    if not urls and msg.get("reply_to_message"):
        urls = extract_urls((msg["reply_to_message"].get("text") or ""))
        if urls and mode == "video":
            mode = "audio"

    if not urls:
        TG.send_message(chat_id, texts.NO_URL)
        return

    valid_urls = [url for url in urls if is_supported(url)]
    unsupported_count = len(urls) - len(valid_urls)
    if not valid_urls:
        TG.send_message(chat_id, texts.UNSUPPORTED)
        return
    if unsupported_count:
        TG.send_message(
            chat_id, texts.UNSUPPORTED_SKIPPED.format(count=unsupported_count)
        )

    enqueue(chat_id, user_id,
            valid_urls[0] if len(valid_urls) == 1 else valid_urls, mode)


# ------------------------------------------------------------------ web app

@app.post("/telegram")
async def telegram_webhook(request: Request):
    if SECRET:
        got = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(got, SECRET):
            log.warning("webhook call with bad secret from %s", request.client)
            return JSONResponse({"ok": True})
    try:
        update = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": True})
    uid = update.get("update_id")
    if isinstance(uid, int):
        with SEEN_LOCK:
            if uid in SEEN_UPDATES:
                log.info("duplicate update %s ignored", uid)
                return JSONResponse({"ok": True})
            SEEN_UPDATES.add(uid)
            if len(SEEN_UPDATES) > SEEN_MAX:
                SEEN_UPDATES.clear()
                SEEN_UPDATES.add(uid)
    global UPDATES_TOTAL, LAST_UPDATE_AT
    with STATS_LOCK:
        UPDATES_TOTAL += 1
        LAST_UPDATE_AT = time.time()
    log.info("update %s accepted (%s)", uid, "callback" if "callback_query" in update else "message")
    UPDATES.submit(handle_update, update)
    return JSONResponse({"ok": True})


@app.get("/")
@app.get("/healthz")
async def health():
    return JSONResponse({
        "ok": True,
        "service": "mediabot",
        "allowed_users": len(ALLOWED),
        "gate": GATE_CHANNEL or "off",
        "daily_limit": DAILY_LIMIT,
        "workers": MAX_JOBS,
        "keepalive": keepalive_enabled(),
        "uptime_s": int(time.time() - STARTED_AT),
        "updates": UPDATES_TOTAL,
        "last_update_age_s": (int(time.time() - LAST_UPDATE_AT) if LAST_UPDATE_AT else None),
        "last_error": LAST_ERROR,
    })


@app.on_event("startup")
async def on_startup() -> None:
    log.info("starting mediabot (token set: %s, allowed: %s, gate: %s)",
             bool(TOKEN), sorted(ALLOWED), GATE_CHANNEL or "off")
    base = WEBHOOK_URL or PUBLIC_URL
    if not TOKEN:
        log.error("TELEGRAM_BOT_TOKEN is not set; bot will not answer")
        return
    if not base:
        log.warning("WEBHOOK_URL not set; skipping setWebhook (register it manually)")
        return
    target = base.rstrip("/") + "/telegram"
    try:
        me = TG.get_me()
        log.info("bot identity: @%s", me.get("username"))
        try:
            before = TG.get_webhook_info()
            log.info("webhook before set: url=%s pending=%s last_error=%s",
                     before.get("url") or "-",
                     before.get("pending_update_count"),
                     before.get("last_error_message") or "none")
        except TelegramError as exc:
            log.warning("getWebhookInfo (before) failed: %s", exc)
        # drop_pending=False: a cold start must not throw away the message
        # that just woke the service.
        TG.set_webhook(target, SECRET, drop_pending=False)
        info = TG.get_webhook_info()
        log.info("webhook registered: %s (pending: %s, last_error: %s, max_connections: %s)",
                 info.get("url"), info.get("pending_update_count"),
                 info.get("last_error_message") or "none", info.get("max_connections"))
    except TelegramError as exc:
        log.error("setWebhook failed: %s", exc)
    start_keepalive()
    start_tiktok_selfcheck()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
