"""Offline tests: routing, permissions, job flow, error messages, size logic.

Run: python tests/run_tests.py
No network, no Telegram token needed.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot as botmod  # noqa: E402
import downloader as dl  # noqa: E402
import texts  # noqa: E402
from telegram_api import Telegram, TelegramError  # noqa: E402

PASS, FAIL = [], []


def check(name: str, fn):
    try:
        fn()
        PASS.append(name)
        print(f"PASS  {name}")
    except Exception as exc:  # noqa: BLE001
        FAIL.append((name, exc))
        print(f"FAIL  {name}: {exc!r}")


class FakeTG:
    def __init__(self):
        self.calls = []
        self._mid = 100

    def _rec(self, name, **kw):
        self.calls.append((name, kw))
        self._mid += 1
        return {"message_id": self._mid}

    def send_message(self, chat_id, text, **kw):
        return self._rec("send_message", chat_id=chat_id, text=text, **kw)

    def edit_message(self, chat_id, message_id, text, **kw):
        return self._rec("edit_message", chat_id=chat_id, text=text, **kw)

    def delete_message(self, chat_id, message_id):
        return self._rec("delete_message", chat_id=chat_id, message_id=message_id)

    def answer_callback(self, cb_id, text=""):
        return self._rec("answer_callback", text=text)

    def send_video(self, chat_id, path, **kw):
        return self._rec("send_video", chat_id=chat_id, path=path, **kw)

    def send_audio(self, chat_id, path, **kw):
        return self._rec("send_audio", chat_id=chat_id, path=path, **kw)

    def send_photo(self, chat_id, path, **kw):
        return self._rec("send_photo", chat_id=chat_id, path=path, **kw)

    def send_media_group(self, chat_id, paths, **kw):
        return self._rec("send_media_group", chat_id=chat_id, paths=paths, **kw)

    def send_document(self, chat_id, path, **kw):
        return self._rec("send_document", chat_id=chat_id, path=path, **kw)

    def set_webhook(self, url="", secret="", drop_pending=True, **kw):
        return self._rec("set_webhook", url=url, secret=secret, drop_pending=drop_pending)

    def get_me(self):
        return {"username": "testbot"}

    def get_webhook_info(self):
        return {"url": "https://example.test/telegram", "pending_update_count": 0}

    member_status = "member"
    member_error = None
    member_calls = 0

    def call(self, method, files=None, timeout=60, **params):
        if method == "getChatMember":
            FakeTG.member_calls += 1
            if FakeTG.member_error:
                raise TelegramError(method, FakeTG.member_error, 400)
            return {"status": FakeTG.member_status, "user": {"id": params.get("user_id")}}
        return self._rec(method, **params)

    def texts_of(self, kind=None):
        return [c[1].get("text", "") for c in self.calls if kind is None or c[0] == kind]


def fresh_bot(allowed=()):
    dl.probe_plan = lambda url: {}
    botmod.TG = FakeTG()
    botmod.GATE_CHANNEL = ""
    botmod.MEMBERSHIP.clear()
    botmod.GATE_PENDING.clear()
    botmod.GATE_WARNED.clear()
    FakeTG.member_status = "member"
    FakeTG.member_error = None
    FakeTG.member_calls = 0
    botmod.ALLOWED = set(allowed)
    botmod.USER_ACTIVE.clear()
    botmod.PENDING.clear()
    return botmod.TG


def make_msg(text, user_id=7, chat_id=7, reply=None):
    msg = {
        "message_id": 1,
        "chat": {"id": chat_id},
        "from": {"id": user_id},
        "text": text,
    }
    if reply:
        msg["reply_to_message"] = {"text": reply}
    return msg


def tmp_video(seconds=2, size="320x240"):
    path = os.path.join(tempfile.mkdtemp(), "sample.mp4")
    os.system(
        f"ffmpeg -y -loglevel error -f lavfi -i testsrc=size={size}:rate=15 -t {seconds} "
        f"-c:v libx264 -pix_fmt yuv420p '{path}'"
    )
    return path


# ------------------------------------------------------------------ tests

def t_start():
    tg = fresh_bot()
    botmod.handle_update({"message": make_msg("/start")})
    assert texts.START in tg.texts_of("send_message")


def t_no_url():
    tg = fresh_bot()
    botmod.handle_update({"message": make_msg("ازيك يا صاحبي")})
    assert texts.NO_URL in tg.texts_of("send_message")


def t_unsupported():
    tg = fresh_bot()
    botmod.handle_update({"message": make_msg("https://example.com/page")})
    assert texts.UNSUPPORTED in tg.texts_of("send_message")


def t_not_allowed():
    tg = fresh_bot(allowed={999})
    botmod.handle_update({"message": make_msg("https://youtu.be/abc", user_id=7)})
    joined = " ".join(tg.texts_of())
    assert "999" not in joined and "7" in joined and "خاص" in joined


def t_url_routes_to_job():
    tg = fresh_bot()
    captured = []
    orig = botmod.enqueue
    botmod.enqueue = lambda *a: captured.append(a)
    try:
        botmod.handle_update({"message": make_msg("شوف ده https://www.tiktok.com/@x/video/123")})
        botmod.handle_update({"message": make_msg("/mp3 https://youtu.be/abc")})
        botmod.handle_update({"message": make_msg("https://youtu.be/abc", reply="")})
    finally:
        botmod.enqueue = orig
    assert len(captured) == 3, captured
    assert captured[0][3] == "video"
    assert captured[1][3] == "audio"
    assert captured[1][2].startswith("https://youtu.be/abc")
    assert captured[2][3] == "video"


def t_callback_mp3():
    fresh_bot()
    captured = []
    orig = botmod.enqueue
    botmod.enqueue = lambda *a: captured.append(a)
    try:
        key = botmod._remember("https://www.instagram.com/reel/xyz/")
        botmod.handle_update({"callback_query": {
            "id": "cb1", "data": "mp3:" + key,
            "from": {"id": 7}, "message": {"chat": {"id": 7}, "message_id": 5},
        }})
    finally:
        botmod.enqueue = orig
    assert captured and captured[0][3] == "audio", captured


def t_run_job_success():
    tg = fresh_bot()
    video = tmp_video()
    orig = dl.fetch
    dl.fetch = lambda url, mode="video", progress=None, workdir=None, strategy="auto": [
        dl.Media(path=video, kind="video", title="فيديو تجربة", duration=2, width=320, height=240,
                 source_url=url)
    ]
    try:
        botmod.run_job(7, 7, "https://youtu.be/abc", "video")
    finally:
        dl.fetch = orig
    names = [c[0] for c in tg.calls]
    assert "send_video" in names, names
    assert "delete_message" in names, names
    video_call = [c for c in tg.calls if c[0] == "send_video"][0]
    assert video_call[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("mp3:")


def t_run_job_user_error():
    tg = fresh_bot()
    orig = dl.fetch

    def boom(*a, **kw):
        raise dl.UserError("يوتيوب رافض التحميل من السيرفر.")

    dl.fetch = boom
    try:
        botmod.run_job(7, 7, "https://youtu.be/abc", "video")
    finally:
        dl.fetch = orig
    edited = " ".join(tg.texts_of("edit_message"))
    assert "❌" in edited and "يوتيوب" in edited, tg.calls


def t_run_job_unexpected_error():
    tg = fresh_bot()
    orig = dl.fetch

    def boom(*a, **kw):
        raise RuntimeError("kaboom")

    dl.fetch = boom
    try:
        botmod.run_job(7, 7, "https://youtu.be/abc", "video")
    finally:
        dl.fetch = orig
    assert texts.GENERIC_ERROR in " ".join(tg.texts_of("send_message"))


def t_too_big_message():
    tg = fresh_bot()
    video = tmp_video()
    orig = dl.fetch
    dl.fetch = lambda url, mode="video", progress=None, workdir=None, strategy="auto": [
        dl.Media(path=video, kind="video", title="big", source_url=url)
    ]
    orig_send = tg.send_video

    def refuse(chat_id, path, **kw):
        raise TelegramError("sendVideo", "Bad Request: file is too big", 400)

    tg.send_video = refuse
    try:
        botmod.run_job(7, 7, "https://youtu.be/abc", "video")
    finally:
        dl.fetch = orig
        tg.send_video = orig_send
    assert texts.TG_TOO_BIG in " ".join(tg.texts_of("send_message"))


def t_send_media_group_closes_files():
    path = os.path.join(tempfile.mkdtemp(), "album.jpg")
    with open(path, "wb") as fh:
        fh.write(b"photo")

    sent = Telegram("unused-token")
    sent_calls = []

    def successful_call(method, files=None, **params):
        sent_calls.append((method, files, params))
        return {"sent": True}

    sent.call = successful_call
    assert sent.send_media_group(7, [path], caption="caption") == {"sent": True}
    assert sent_calls[0][0] == "sendMediaGroup"
    assert all(upload[1].closed for upload in sent_calls[0][1].values())

    failed = Telegram("unused-token")
    failed_calls = []

    def failing_call(method, files=None, **params):
        failed_calls.append((method, files, params))
        raise TelegramError(method, "test failure", 500)

    failed.call = failing_call
    try:
        failed.send_media_group(7, [path])
    except TelegramError as exc:
        assert exc.description == "test failure", exc
    else:
        raise AssertionError("sendMediaGroup failure should propagate")
    assert all(upload[1].closed for upload in failed_calls[0][1].values())


def t_images_group():
    tg = fresh_bot()
    imgs = []
    for i in range(3):
        p = os.path.join(tempfile.mkdtemp(), f"{i}.jpg")
        os.system(f"ffmpeg -y -loglevel error -f lavfi -i color=c=red:s=64x64 -frames:v 1 '{p}'")
        imgs.append(dl.Media(path=p, kind="image", title="بوست صور", source_url="u"))
    botmod.send_media(7, imgs)
    assert any(c[0] == "send_media_group" for c in tg.calls), [c[0] for c in tg.calls]


def t_single_image():
    tg = fresh_bot()
    p = os.path.join(tempfile.mkdtemp(), "one.jpg")
    os.system(f"ffmpeg -y -loglevel error -f lavfi -i color=c=blue:s=64x64 -frames:v 1 '{p}'")
    botmod.send_media(7, [dl.Media(path=p, kind="image", title="صورة")])
    assert any(c[0] == "send_photo" for c in tg.calls)


def t_per_user_limit():
    tg = fresh_bot()
    for _ in range(botmod.MAX_PER_USER):
        assert botmod._slot(7)
    assert not botmod._slot(7)
    botmod._free(7)
    assert botmod._slot(7)


def t_choose_cap():
    info = {
        "duration": 60,
        "formats": [
            {"vcodec": "avc1", "acodec": "none", "height": 1080, "tbr": 9000, "ext": "mp4"},
            {"vcodec": "avc1", "acodec": "none", "height": 720, "tbr": 2500, "ext": "mp4"},
            {"vcodec": "avc1", "acodec": "none", "height": 360, "tbr": 600, "ext": "mp4"},
            {"vcodec": "none", "acodec": "mp4a", "tbr": 128, "ext": "m4a"},
        ],
    }
    assert dl.choose_height_cap(info) == 720, dl.choose_height_cap(info)
    info["formats"][1]["tbr"] = 20000
    assert dl.choose_height_cap(info) in (360, 480)


def t_compressed_caption():
    tg = fresh_bot()
    video = tmp_video()
    orig = dl.fetch
    dl.fetch = lambda url, mode="video", progress=None, workdir=None, strategy="auto": [
        dl.Media(path=video, kind="video", title="فيديو", compressed=True,
                 original_size=60 * 1024 * 1024, source_url=url)
    ]
    try:
        botmod.run_job(7, 7, "https://www.tiktok.com/@x/video/1", "video")
    finally:
        dl.fetch = orig
    caps = [c[1].get("caption", "") for c in tg.calls if c[0] == "send_video"]
    assert caps and "اتضغط" in caps[0], caps


def t_direct_link_message():
    tg = fresh_bot()
    orig = dl.fetch
    dl.fetch = lambda url, mode="video", progress=None, workdir=None, strategy="auto": [
        dl.Media(kind="link", title="big", direct_url="https://cdn.example/v.mp4")
    ]
    try:
        botmod.run_job(7, 7, "https://www.tiktok.com/@x/video/1", "video")
    finally:
        dl.fetch = orig
    texts_sent = " ".join(tg.texts_of("send_message"))
    assert "https://cdn.example/v.mp4" in texts_sent, tg.calls


def t_compress_status():
    tg = fresh_bot()
    orig = dl.fetch

    def fake(url, mode="video", progress=None, workdir=None, strategy="auto"):
        progress("compress", 0, str(60 * 1024 * 1024))
        return [dl.Media(path=tmp_video(), kind="video", title="x", source_url=url)]

    dl.fetch = fake
    try:
        botmod.run_job(7, 7, "https://www.tiktok.com/@x/video/1", "video")
    finally:
        dl.fetch = orig
    edited = " ".join(tg.texts_of("edit_message"))
    assert "بضغطه" in edited, tg.calls


def t_big_file_choice():
    tg = fresh_bot()
    dl.probe_plan = lambda url: {"est_bytes": 120 * 1024 * 1024, "duration": 600, "height": 720}
    captured = []
    orig_enq = botmod.enqueue
    botmod.enqueue = lambda *a: captured.append(a)
    try:
        botmod.run_job(7, 7, "https://www.tiktok.com/@x/video/1", "video")
    finally:
        botmod.enqueue = orig_enq
    msgs = [c for c in tg.calls if c[0] == "edit_message" or c[0] == "send_message"]
    assert msgs, tg.calls
    markup = msgs[-1][1].get("reply_markup") or {}
    buttons = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
    assert any(b.startswith("big:split:") for b in buttons), buttons
    assert any(b.startswith("big:compress:") for b in buttons), buttons
    assert not captured, "must not download before the user chooses"


def t_big_choice_callbacks():
    fresh_bot()
    captured = []
    orig_enq = botmod.enqueue
    botmod.enqueue = lambda *a: captured.append(a)
    try:
        key = botmod._remember("https://www.tiktok.com/@x/video/1")
        for choice in ("split", "compress"):
            botmod.handle_update({"callback_query": {
                "id": "cb", "data": f"big:{choice}:{key}",
                "from": {"id": 7}, "message": {"chat": {"id": 7}, "message_id": 5},
            }})
    finally:
        botmod.enqueue = orig_enq
    assert len(captured) == 2, captured
    assert captured[0][4] == "split", captured[0]
    assert captured[1][4] == "compress", captured[1]


class CapturePool:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append(args)


def t_gate_blocks_non_member():
    tg = fresh_bot()
    botmod.GATE_CHANNEL = "@alnada"
    botmod.GATE_URL = "https://t.me/alnada"
    FakeTG.member_status = "left"
    pool = CapturePool()
    orig_pool, botmod.JOBS = botmod.JOBS, pool
    try:
        botmod.handle_update({"message": make_msg("https://www.tiktok.com/@x/video/1")})
    finally:
        botmod.JOBS = orig_pool
    assert not pool.calls, "must not enqueue for a non-member"
    gate_msgs = [c for c in tg.calls if c[0] == "send_message"]
    assert gate_msgs and "قناة" in gate_msgs[-1][1]["text"], tg.calls
    markup = gate_msgs[-1][1].get("reply_markup") or {}
    assert markup["inline_keyboard"][0][0]["callback_data"] == "gate:check"


def t_gate_allows_member():
    fresh_bot()
    botmod.GATE_CHANNEL = "@alnada"
    FakeTG.member_status = "member"
    pool = CapturePool()
    orig_pool, botmod.JOBS = botmod.JOBS, pool
    try:
        botmod.handle_update({"message": make_msg("https://www.tiktok.com/@x/video/1")})
    finally:
        botmod.JOBS = orig_pool
    assert pool.calls, "member should be able to enqueue"


def t_gate_cache():
    fresh_bot()
    botmod.GATE_CHANNEL = "@alnada"
    FakeTG.member_status = "member"
    botmod.check_membership(7)
    botmod.check_membership(7)
    botmod.check_membership(7)
    assert FakeTG.member_calls == 1, FakeTG.member_calls
    botmod.check_membership(7, fresh=True)
    assert FakeTG.member_calls == 2, FakeTG.member_calls


def t_gate_bot_not_admin():
    tg = fresh_bot()
    botmod.GATE_CHANNEL = "@alnada"
    FakeTG.member_error = "Bad Request: not enough rights to get chat member"
    pool = CapturePool()
    orig_pool, botmod.JOBS = botmod.JOBS, pool
    try:
        botmod.handle_update({"message": make_msg("https://www.tiktok.com/@x/video/1")})
        botmod.handle_update({"message": make_msg("https://www.tiktok.com/@x/video/1")})
    finally:
        botmod.JOBS = orig_pool
    assert len(pool.calls) == 2, "broken gate must fail open"
    warns = [t for t in tg.texts_of("send_message") if "مش قادر أتأكد" in t]
    assert len(warns) == 1, warns


def t_gate_verify_button_runs_pending():
    tg = fresh_bot()
    botmod.GATE_CHANNEL = "@alnada"
    FakeTG.member_status = "left"
    pool = CapturePool()
    orig_pool, botmod.JOBS = botmod.JOBS, pool
    try:
        botmod.handle_update({"message": make_msg("https://www.tiktok.com/@x/video/1")})
        assert not pool.calls
        FakeTG.member_status = "member"
        botmod.handle_update({"callback_query": {
            "id": "cb", "data": "gate:check",
            "from": {"id": 7}, "message": {"chat": {"id": 7}, "message_id": 3},
        }})
    finally:
        botmod.JOBS = orig_pool
    assert pool.calls and pool.calls[0][2] == "https://www.tiktok.com/@x/video/1", pool.calls


def t_daily_quota():
    tg = fresh_bot()
    botmod.DAILY_LIMIT = 2
    botmod.USAGE.clear()
    pool = CapturePool()
    orig_pool, botmod.JOBS = botmod.JOBS, pool
    try:
        botmod.quota_charge(7)
        botmod.quota_charge(7)
        botmod.enqueue(7, 7, "https://www.tiktok.com/@x/video/1", "video")
    finally:
        botmod.JOBS = orig_pool
        botmod.DAILY_LIMIT = 20
    assert not pool.calls, "over-quota user must not get a job"
    assert any("تحميل في اليوم" in t for t in tg.texts_of("send_message")), tg.calls


def t_quota_resets_next_day():
    fresh_bot()
    botmod.USAGE[7] = ("2000-01-01", 99)
    assert botmod.quota_used(7) == 0
    botmod.quota_charge(7)
    assert botmod.quota_used(7) == 1


def t_tiktok_jina_video_proxy():
    old_get, old_api, old_hosts = dl.requests.get, dl.TIKWM_API, dl.TIKWM_HOSTS
    calls = []
    test_url = "https://vt.tiktok.com/example"
    result_payload = {
        "code": 0,
        "msg": "success",
        "data": {
            "title": "public test",
            "play": "https://cdn.example/video.mp4",
            "music": "https://cdn.example/music.mp3",
            "duration": 57,
        },
    }

    class Response:
        def __init__(self, status_code, text=""):
            self.status_code = status_code
            self.text = text

        def json(self):
            raise ValueError("not a direct JSON response")

    def fake_get(request_url, **kwargs):
        calls.append((request_url, kwargs))
        if request_url.startswith("https://r.jina.ai/"):
            return Response(200, "Title:\n\nURL Source: TikWM\n\nMarkdown Content:\n" + json.dumps(result_payload))
        return Response(403)

    try:
        dl.requests.get = fake_get
        dl.TIKWM_API = ""
        dl.TIKWM_HOSTS = ("https://www.tikwm.com", "https://tikwm.com")
        data = dl._tiktok_public_info(test_url)
    finally:
        dl.requests.get, dl.TIKWM_API, dl.TIKWM_HOSTS = old_get, old_api, old_hosts

    jina_call = next((item for item in calls if item[0].startswith("https://r.jina.ai/")), None)
    assert jina_call, calls
    assert quote(test_url, safe="") in jina_call[0]
    headers = jina_call[1]["headers"]
    assert headers["DNT"] == "1" and headers["X-No-Cache"] == "true", headers
    assert "Cookie" not in headers and "Authorization" not in headers, headers
    assert data["play"] == "https://cdn.example/video.mp4"
    assert data["music"] == "https://cdn.example/music.mp3"


def t_tiktok_jina_retries_429_with_backoff():
    old_get, old_sleep = dl.requests.get, dl.time.sleep
    calls, waits = [], []

    class Response:
        status_code = 429
        text = ""

    def fake_get(request_url, **kwargs):
        calls.append(request_url)
        return Response()

    try:
        dl.requests.get = fake_get
        dl.time.sleep = waits.append
        try:
            dl._tiktok_jina_info("https://vt.tiktok.com/retry-test")
        except dl.UserError as exc:
            assert "جرّب بعد دقيقة" in exc.ar, exc.ar
            assert "429" in exc.detail, exc.detail
        else:
            raise AssertionError("three 429 responses should fail temporarily")
    finally:
        dl.requests.get, dl.time.sleep = old_get, old_sleep

    assert len(calls) == 3, calls
    assert waits == [3, 6], waits


def t_tiktok_jina_images_and_music():
    old_get, old_api, old_hosts = dl.requests.get, dl.TIKWM_API, dl.TIKWM_HOSTS
    old_public, old_download, old_sniff = dl._tiktok_public_info, dl._download_to, dl._sniff_image
    calls = []
    test_url = "https://vt.tiktok.com/image-test"
    result_payload = {
        "code": 0,
        "msg": "success",
        "data": {
            "title": "public image post",
            "images": ["https://cdn.example/one.jpg", "https://cdn.example/two.jpg"],
            "music": "https://cdn.example/music.mp3",
        },
    }

    class Response:
        def __init__(self, status_code, text=""):
            self.status_code = status_code
            self.text = text

        def json(self):
            raise ValueError("not a direct JSON response")

    def fake_get(request_url, **kwargs):
        calls.append(request_url)
        if request_url.startswith("https://r.jina.ai/"):
            return Response(200, "Title:\n\nURL Source: TikWM\n\nMarkdown Content:\n" + json.dumps(result_payload))
        return Response(403)

    def fake_download(_url, dest):
        with open(dest, "wb") as fh:
            fh.write(b"test")
        return dest

    try:
        dl.requests.get = fake_get
        dl.TIKWM_API = ""
        dl.TIKWM_HOSTS = ("https://www.tikwm.com", "https://tikwm.com")
        data = dl._tiktok_public_info(test_url)
        dl._tiktok_public_info = lambda _url: data
        dl._download_to = fake_download
        dl._sniff_image = lambda path: path
        result = dl._tiktok_fallback(test_url, tempfile.mkdtemp(), "video", None)
    finally:
        dl.requests.get, dl.TIKWM_API, dl.TIKWM_HOSTS = old_get, old_api, old_hosts
        dl._tiktok_public_info, dl._download_to, dl._sniff_image = old_public, old_download, old_sniff

    assert any(url.startswith("https://r.jina.ai/") for url in calls), calls
    assert [media.kind for media in result] == ["image", "image", "audio"], result


def t_tiktok_jina_rejects_non_json_without_second_fetch():
    old_get, old_api, old_hosts, old_page = (
        dl.requests.get, dl.TIKWM_API, dl.TIKWM_HOSTS, dl._tiktok_page_info
    )
    calls = []

    class Response:
        def __init__(self, status_code, text=""):
            self.status_code = status_code
            self.text = text

        def json(self):
            raise ValueError("not a direct JSON response")

    def fake_get(request_url, **kwargs):
        calls.append(request_url)
        if request_url.startswith("https://r.jina.ai/"):
            return Response(200, "Sign in to view this content")
        return Response(403)

    def forbidden_second_fetch(_url):
        raise AssertionError("must stop after the proxy returns non-JSON content")

    try:
        dl.requests.get = fake_get
        dl.TIKWM_API = ""
        dl.TIKWM_HOSTS = ("https://www.tikwm.com", "https://tikwm.com")
        dl._tiktok_page_info = forbidden_second_fetch
        try:
            dl._tiktok_public_info("https://vt.tiktok.com/private-test")
        except dl.UserError:
            pass
        else:
            raise AssertionError("non-JSON proxy response should be rejected")
    finally:
        dl.requests.get, dl.TIKWM_API, dl.TIKWM_HOSTS = old_get, old_api, old_hosts
        dl._tiktok_page_info = old_page

    assert sum(url.startswith("https://r.jina.ai/") for url in calls) == 1, calls


def t_direct_link_pick():
    entry = {"url": "fallback", "formats": [
        {"url": "low", "height": 360, "tbr": 500},
        {"url": "high", "height": 1080, "tbr": 3000},
    ]}
    assert dl.direct_link(entry) == "high"
    assert dl.direct_link({"url": "only"}) == "only"


def t_error_translation():
    assert "يوتيوب" in dl.translate_error("ERROR: [youtube] x: Sign in to confirm you’re not a bot.")
    assert "خاص" in dl.translate_error("ERROR: Private video")
    assert "مش مدعوم" in dl.translate_error("ERROR: Unsupported URL: https://x.test")
    assert dl.translate_error("something weird happened").startswith("مش قادر")


def t_multiple_urls_route_to_batch():
    tg = fresh_bot()
    captured = []
    orig = botmod.enqueue
    botmod.enqueue = lambda *args: captured.append(args)
    try:
        botmod.handle_update({"message": make_msg(
            "اتفضل https://youtu.be/first?t=2. https://www.tiktok.com/@x/video/2 "
            "https://example.org/file"
        )})
    finally:
        botmod.enqueue = orig
    assert len(captured) == 1, captured
    assert captured[0][2] == [
        "https://youtu.be/first?t=2",
        "https://www.tiktok.com/@x/video/2",
    ], captured
    assert captured[0][3] == "video"
    assert any("1 لينك مش مدعوم" in text for text in tg.texts_of("send_message"))


def t_batch_sends_each_video_in_order_after_failure():
    tg = fresh_bot()
    old_fetch, old_limit = dl.fetch, botmod.DAILY_LIMIT
    botmod.DAILY_LIMIT = 0
    attempted = []

    def fake_fetch(url, **kwargs):
        attempted.append(url)
        if url.endswith("bad"):
            raise dl.UserError("لينك فشل")
        workdir = tempfile.mkdtemp()
        path = os.path.join(workdir, "video.mp4")
        with open(path, "wb") as media_file:
            media_file.write(b"video")
        return [dl.Media(path=path, kind="video", title=url, source_url=url)]

    dl.fetch = fake_fetch
    botmod.USER_ACTIVE[7] = 1
    urls = ["https://youtu.be/one", "https://youtu.be/bad", "https://youtu.be/three"]
    try:
        botmod.run_batch(7, 7, urls, "video")
    finally:
        dl.fetch, botmod.DAILY_LIMIT = old_fetch, old_limit
    sent = [call[1]["caption"] for call in tg.calls if call[0] == "send_video"]
    assert attempted == urls, attempted
    assert sent == [urls[0], urls[2]], sent
    assert any("❌ لينك فشل" in text for text in tg.texts_of("edit_message"))
    assert botmod.USER_ACTIVE.get(7, 0) == 0


def t_batch_continues_after_item_failure():
    tg = fresh_bot()
    old_run, old_limit = botmod.run_job, botmod.DAILY_LIMIT
    called = []
    botmod.DAILY_LIMIT = 0

    def fake_run(chat_id, user_id, url, mode, strategy="auto", release_slot=True):
        called.append((url, release_slot))
        if url.endswith("bad"):
            raise RuntimeError("one link failed")

    botmod.run_job = fake_run
    botmod.USER_ACTIVE[7] = 1
    try:
        botmod.run_batch(7, 7, ["https://youtu.be/bad", "https://youtu.be/good"], "video")
    finally:
        botmod.run_job, botmod.DAILY_LIMIT = old_run, old_limit
    assert called == [
        ("https://youtu.be/bad", False),
        ("https://youtu.be/good", False),
    ], called
    assert botmod.USER_ACTIVE.get(7, 0) == 0
    assert any(text == texts.GENERIC_ERROR for text in tg.texts_of("send_message"))


def t_extract_url():
    assert botmod.extract_url("خد https://youtu.be/abc?t=1.") == "https://youtu.be/abc?t=1"
    assert botmod.extract_url("مفيش لينك") is None
    assert botmod.extract_urls("https://youtu.be/1, https://youtu.be/2") == [
        "https://youtu.be/1", "https://youtu.be/2"
    ]
    assert botmod.is_supported("https://m.youtube.com/watch?v=1")
    assert not botmod.is_supported("https://youtube.com.attacker.example/watch?v=1")


def t_webhook_secret():
    fresh_bot()
    botmod.SECRET = "s3cret"
    from fastapi.testclient import TestClient
    client = TestClient(botmod.app)
    r = client.post("/telegram", json={"message": make_msg("/start")},
                    headers={"x-telegram-bot-api-secret-token": "wrong"})
    assert r.status_code == 200
    time.sleep(0.2)
    assert not botmod.TG.calls, botmod.TG.calls
    r = client.post("/telegram", json={"message": make_msg("/start")},
                    headers={"x-telegram-bot-api-secret-token": "s3cret"})
    assert r.status_code == 200
    time.sleep(0.3)
    assert botmod.TG.calls
    botmod.SECRET = ""


def t_health():
    from fastapi.testclient import TestClient
    client = TestClient(botmod.app)
    body = client.get("/").json()
    assert body["ok"] and body["service"] == "mediabot"


def t_webhook_keeps_pending():
    """A cold start must not drop the update that just woke the service."""
    import asyncio
    fake = FakeTG()
    old_tg, old_url, old_tok = botmod.TG, botmod.WEBHOOK_URL, botmod.TOKEN
    botmod.TG = fake
    botmod.TOKEN = "123:test"
    botmod.WEBHOOK_URL = "https://example.test"
    try:
        asyncio.run(botmod.on_startup())
    finally:
        botmod.TG, botmod.WEBHOOK_URL, botmod.TOKEN = old_tg, old_url, old_tok
    calls = [kw for name, kw in fake.calls if name == "set_webhook"]
    assert calls, "set_webhook was not called on startup"
    assert calls[0].get("drop_pending") is False, calls[0]


def t_keepalive_default_on_public_url():
    old = botmod.PUBLIC_URL
    try:
        botmod.PUBLIC_URL = "https://example.test"
        os.environ.pop("KEEPALIVE", None)
        assert botmod.keepalive_enabled() is True
        os.environ["KEEPALIVE"] = "0"
        assert botmod.keepalive_enabled() is False
    finally:
        os.environ.pop("KEEPALIVE", None)
        botmod.PUBLIC_URL = old


TESTS = [
    ("start command", t_start),
    ("no url", t_no_url),
    ("unsupported link", t_unsupported),
    ("allowlist rejects stranger", t_not_allowed),
    ("links route to jobs (video/mp3/reply)", t_url_routes_to_job),
    ("mp3 button callback", t_callback_mp3),
    ("job success sends video + mp3 button", t_run_job_success),
    ("user error shown in arabic", t_run_job_user_error),
    ("unexpected error handled", t_run_job_unexpected_error),
    ("telegram 'too big' handled", t_too_big_message),
    ("telegram album closes uploads on success and failure", t_send_media_group_closes_files),
    ("image carousel -> media group", t_images_group),
    ("single image -> sendPhoto", t_single_image),
    ("per-user concurrency limit", t_per_user_limit),
    ("height cap estimation", t_choose_cap),
    ("compressed caption", t_compressed_caption),
    ("direct link fallback message", t_direct_link_message),
    ("compress status message", t_compress_status),
    ("big file asks split vs compress", t_big_file_choice),
    ("big choice buttons route to strategy", t_big_choice_callbacks),
    ("gate blocks non-member", t_gate_blocks_non_member),
    ("gate allows member", t_gate_allows_member),
    ("gate caches membership", t_gate_cache),
    ("gate fails open when bot is not admin", t_gate_bot_not_admin),
    ("gate verify button runs pending link", t_gate_verify_button_runs_pending),
    ("daily quota blocks after limit", t_daily_quota),
    ("quota resets on a new day", t_quota_resets_next_day),
    ("TikTok Jina proxy parses public video + audio URLs", t_tiktok_jina_video_proxy),
    ("TikTok Jina retries 429 with increasing waits", t_tiktok_jina_retries_429_with_backoff),
    ("TikTok Jina proxy preserves images + music", t_tiktok_jina_images_and_music),
    ("TikTok Jina rejects non-JSON without another fetch", t_tiktok_jina_rejects_non_json_without_second_fetch),
    ("direct link pick", t_direct_link_pick),
    ("error translation", t_error_translation),
    ("url extraction", t_extract_url),
    ("multiple URLs route to one ordered batch", t_multiple_urls_route_to_batch),
    ("batch sends each video in order after a link fails", t_batch_sends_each_video_in_order_after_failure),
    ("batch continues after unexpected item failure", t_batch_continues_after_item_failure),
    ("webhook secret enforced", t_webhook_secret),
    ("health endpoint", t_health),
    ("startup keeps pending updates", t_webhook_keeps_pending),
    ("keepalive defaults on", t_keepalive_default_on_public_url),
]

if __name__ == "__main__":
    for name, fn in TESTS:
        check(name, fn)
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(1 if FAIL else 0)
