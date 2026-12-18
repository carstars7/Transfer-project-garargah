"""Minimal Bale Bot API client (sendMessage / sendPhoto / sendVideo / sendDocument).

Bale's Bot API is Telegram-compatible::

    https://tapi.bale.ai/bot<TOKEN>/<METHOD>

with multipart/form-data for uploads, and JSON responses of the shape
``{"ok": true, "result": ...}`` / ``{"ok": false, "error_code": 400, "description": "..."}``.
"""

from __future__ import annotations

import json
import mimetypes
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_API_BASE = "https://tapi.bale.ai"

# Documented Bale limits (docs.bale.ai): 50 MB for bot uploads, 4096 chars text.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 4096
MAX_CAPTION_CHARS = 4096  # Bale captions are longer than Telegram's 1024


class BaleError(RuntimeError):
    def __init__(self, message: str, error_code: Optional[int] = None,
                 description: str = "", retry_after: Optional[int] = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.description = description
        self.retry_after = retry_after


def split_text(text: str, limit: int = MAX_TEXT_CHARS) -> List[str]:
    """Split a long message at a paragraph/space boundary so each chunk fits."""
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit + 1]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n ")
    if rest:
        chunks.append(rest)
    return chunks


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------

def _encode_multipart(fields: Dict[str, str], files: Dict[str, Tuple[str, bytes, str]]) -> Tuple[bytes, str]:
    boundary = "----Eitaa2Bale" + uuid.uuid4().hex
    body = bytearray()

    def add_field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.extend(str(value).encode("utf-8"))
        body.extend(b"\r\n")

    for name, value in fields.items():
        if value is not None:
            add_field(name, str(value))

    for name, (filename, data, mime) in files.items():
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        )
        body.extend(f"Content-Type: {mime or 'application/octet-stream'}\r\n\r\n".encode())
        body.extend(data)
        body.extend(b"\r\n")

    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), f"multipart/form-data; boundary={boundary}"


class BaleClient:
    def __init__(self, token: str, api_base: str = DEFAULT_API_BASE, timeout: int = 90) -> None:
        if not token:
            raise ValueError("Bale bot token is empty")
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    # -- low level -------------------------------------------------------
    def _url(self, method: str) -> str:
        return f"{self.api_base}/bot{self.token}/{method}"

    def call(self, method: str, fields: Optional[Dict[str, Any]] = None,
             files: Optional[Dict[str, Tuple[str, bytes, str]]] = None,
             max_retries: int = 3) -> Any:
        fields = fields or {}
        if files:
            body, content_type = _encode_multipart(fields, files)
        else:
            body = json.dumps({k: v for k, v in fields.items() if v is not None}).encode("utf-8")
            content_type = "application/json"

        last_error: Optional[Exception] = None
        for attempt in range(max_retries):
            req = urllib.request.Request(self._url(method), data=body, method="POST",
                                         headers={"Content-Type": content_type,
                                                  "User-Agent": "eitaa2bale/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                if payload.get("ok"):
                    return payload.get("result")
                raise BaleError(
                    f"Bale {method} failed: {payload.get('description')}",
                    error_code=payload.get("error_code"),
                    description=payload.get("description", ""),
                    retry_after=(payload.get("parameters") or {}).get("retry_after"),
                )
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {}
                retry_after = (payload.get("parameters") or {}).get("retry_after")
                if exc.code == 429 and retry_after and attempt < max_retries - 1:
                    time.sleep(min(int(retry_after), 60))
                    continue
                raise BaleError(f"Bale {method} HTTP {exc.code}: {payload.get('description') or raw[:200]}",
                                error_code=exc.code, description=payload.get("description", ""),
                                retry_after=retry_after) from None
            except BaleError:
                raise  # API-level error: retrying the same payload will not help
            except Exception as exc:  # network error
                last_error = exc
                if attempt < max_retries - 1:
                    time.sleep(2 * (attempt + 1))
                    continue
        raise BaleError(f"Bale {method} request failed: {last_error!r}")

    # -- convenience wrappers -------------------------------------------
    def get_me(self) -> Dict[str, Any]:
        return self.call("getMe")

    def send_message(self, chat_id: str, text: str, **extra: Any) -> Any:
        parts = split_text(text)
        result = None
        for idx, chunk in enumerate(parts):
            fields: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if idx == 0:
                fields.update({k: v for k, v in extra.items() if v is not None})
            result = self.call("sendMessage", fields)
        return result

    def _send_file(self, method: str, field_name: str, chat_id: str, data: bytes,
                   filename: str, caption: Optional[str] = None, **extra: Any) -> Any:
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        fields: Dict[str, Any] = {"chat_id": chat_id}
        if caption:
            # The caption belongs to a single media item; long texts must be
            # sent as a separate follow-up message (handled by the caller).
            fields["caption"] = caption[:MAX_CAPTION_CHARS]
        fields.update({k: v for k, v in extra.items() if v is not None})
        return self.call(method, fields, files={field_name: (filename, data, mime)})

    def send_photo(self, chat_id: str, data: bytes, filename: str = "photo.jpg",
                   caption: Optional[str] = None, **extra: Any) -> Any:
        return self._send_file("sendPhoto", "photo", chat_id, data, filename, caption, **extra)

    def send_video(self, chat_id: str, data: bytes, filename: str = "video.mp4",
                   caption: Optional[str] = None, **extra: Any) -> Any:
        return self._send_file("sendVideo", "video", chat_id, data, filename, caption, **extra)

    def send_document(self, chat_id: str, data: bytes, filename: str = "file.bin",
                      caption: Optional[str] = None, **extra: Any) -> Any:
        return self._send_file("sendDocument", "document", chat_id, data, filename, caption, **extra)
