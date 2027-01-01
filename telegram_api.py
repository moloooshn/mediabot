"""Minimal Telegram Bot API client (raw HTTPS, no framework)."""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Optional

import requests

log = logging.getLogger("mediabot.tg")

API_BASE = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org")
UPLOAD_TIMEOUT = int(os.getenv("UPLOAD_TIMEOUT", "900"))


class TelegramError(Exception):
    def __init__(self, method: str, description: str, code: int = 0):
        super().__init__(f"{method}: {description}")
        self.method = method
        self.description = description
        self.code = code


class Telegram:
    def __init__(self, token: str, api_base: str = API_BASE):
        self.token = token
        self.api_base = api_base.rstrip("/")

    # -- low level ---------------------------------------------------
    def call(self, method: str, files: Optional[dict] = None, timeout: int = 60, **params: Any) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        payload = {k: v for k, v in params.items() if v is not None}
        for json_key in ("reply_markup", "link_preview_options"):
            if isinstance(payload.get(json_key), dict):
                payload[json_key] = json.dumps(payload[json_key])
        for attempt in range(3):
            try:
                if files:
                    resp = requests.post(url, data=payload, files=files, timeout=timeout)
                else:
                    resp = requests.post(url, data=payload, timeout=timeout)
            except requests.RequestException as exc:
                if attempt == 2:
                    raise TelegramError(method, f"network: {exc}") from exc
                time.sleep(2 * (attempt + 1))
                continue

            try:
                body = resp.json()
            except ValueError:
                raise TelegramError(method, f"bad response: {resp.text[:200]}", resp.status_code)

            if body.get("ok"):
                return body.get("result")
            desc = body.get("description", "unknown error")
            code = body.get("error_code", resp.status_code)
            if code == 429 and attempt < 2:
                wait = int((body.get("parameters") or {}).get("retry_after", 3)) + 1
                log.warning("429 on %s, sleeping %ss", method, wait)
                time.sleep(wait)
                continue
            raise TelegramError(method, desc, code)
        raise TelegramError(method, "retries exhausted")

    # -- helpers -----------------------------------------------------
    def send_message(self, chat_id: int, text: str, reply_markup: Optional[dict] = None,
                     reply_to: Optional[int] = None, disable_preview: bool = True) -> dict:
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text[:4000],
            reply_markup=reply_markup,
            reply_to_message_id=reply_to,
            link_preview_options={"is_disabled": disable_preview},
        )

    def edit_message(self, chat_id: int, message_id: int, text: str,
                     reply_markup: Optional[dict] = None) -> Any:
        return self.call(
            "editMessageText",
            chat_id=chat_id,
            message_id=message_id,
            text=text[:4000],
            reply_markup=reply_markup,
            link_preview_options={"is_disabled": True},
        )

    def delete_message(self, chat_id: int, message_id: int) -> Any:
        try:
            return self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TelegramError:
            return None

    def answer_callback(self, callback_id: str, text: str = "") -> Any:
        try:
            return self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:200] or None)
        except TelegramError:
            return None

    def send_video(self, chat_id: int, path: str, caption: str = "", duration: int = 0,
                   width: int = 0, height: int = 0, reply_markup: Optional[dict] = None) -> dict:
        with open(path, "rb") as fh:
            return self.call(
                "sendVideo",
                files={"video": (os.path.basename(path), fh, "video/mp4")},
                chat_id=chat_id,
                caption=caption[:1000],
                duration=duration or None,
                width=width or None,
                height=height or None,
                supports_streaming=True,
                reply_markup=reply_markup,
                timeout=UPLOAD_TIMEOUT,
            )

    def send_audio(self, chat_id: int, path: str, title: str = "", duration: int = 0) -> dict:
        with open(path, "rb") as fh:
            return self.call(
                "sendAudio",
                files={"audio": (os.path.basename(path), fh, "audio/mpeg")},
                chat_id=chat_id,
                title=title[:64] or None,
                duration=duration or None,
                timeout=UPLOAD_TIMEOUT,
            )

    def send_document(self, chat_id: int, path: str, caption: str = "") -> dict:
        with open(path, "rb") as fh:
            return self.call(
                "sendDocument",
                files={"document": (os.path.basename(path), fh, "application/octet-stream")},
                chat_id=chat_id,
                caption=caption[:1000],
                timeout=UPLOAD_TIMEOUT,
            )

    def send_photo(self, chat_id: int, path: str, caption: str = "") -> dict:
        with open(path, "rb") as fh:
            return self.call(
                "sendPhoto",
                files={"photo": (os.path.basename(path), fh, "image/jpeg")},
                chat_id=chat_id,
                caption=caption[:1000],
                timeout=UPLOAD_TIMEOUT,
            )

    def send_media_group(self, chat_id: int, paths: list[str], caption: str = "") -> dict:
        media, files = [], {}
        for idx, path in enumerate(paths[:10]):
            key = f"file{idx}"
            files[key] = (os.path.basename(path), open(path, "rb"), "image/jpeg")
            item = {"type": "photo", "media": f"attach://{key}"}
            if idx == 0 and caption:
                item["caption"] = caption[:1000]
            media.append(item)
        try:
            return self.call(
                "sendMediaGroup",
                files=files,
                chat_id=chat_id,
                media=media,
                timeout=UPLOAD_TIMEOUT,
            )
        finally:
            for file_info in files.values():
                try:
                    file_info[1].close()
                except Exception:  # noqa: BLE001
                    pass

    # -- setup -------------------------------------------------------
    def set_webhook(self, url: str, secret: str = "", drop_pending: bool = False) -> Any:
        return self.call(
            "setWebhook",
            url=url,
            secret_token=secret or None,
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=drop_pending,
            max_connections=8,
        )

    def get_me(self) -> dict:
        return self.call("getMe")

    def get_webhook_info(self) -> dict:
        return self.call("getWebhookInfo")
