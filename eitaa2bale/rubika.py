"""Minimal Rubika Bot API v3 client used by the Eitaa forwarder.

Rubika's API is JSON POST at ``/v3/{token}/{method}``. Files are uploaded in
three steps: ``requestSendFile`` → multipart POST to the returned upload URL →
``sendFile`` with the resulting file id. Message ids are strings in this API.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

DEFAULT_API_BASE = "https://botapi.rubika.ir"
MAX_TEXT_CHARS = 4096
MAX_FILE_BYTES = 50 * 1024 * 1024


class RubikaError(RuntimeError):
    """Rubika API or transport error, with the bot token removed from messages."""

    def __init__(self, message: str, error_type: Optional[str] = None) -> None:
        super().__init__(message)
        self.error_type = error_type


def _multipart_file(filename: str, data: bytes, mime: str = "application/octet-stream") -> Tuple[bytes, str]:
    boundary = "----Eitaa2Rubika" + uuid.uuid4().hex
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    safe_name = (filename or "file.bin").replace("\r", "").replace("\n", "").replace('"', "")
    body.extend(f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode("utf-8"))
    body.extend(f"Content-Type: {mime or 'application/octet-stream'}\r\n\r\n".encode("ascii"))
    body.extend(data)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


class RubikaClient:
    def __init__(self, token: str, api_base: str = DEFAULT_API_BASE, timeout: int = 90) -> None:
        if not token:
            raise ValueError("Rubika bot token is empty")
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    def _url(self, method: str) -> str:
        token = quote(self.token, safe=":-_.")
        return f"{self.api_base}/v3/{token}/{method}"

    def _redact(self, value: Any) -> str:
        text = str(value)
        if not self.token:
            return text
        for candidate in (self.token, quote(self.token, safe=":-_."), quote(self.token, safe="")):
            if candidate:
                text = text.replace(candidate, "[redacted]")
        return text

    @staticmethod
    def _decode_payload(raw: bytes, method: str) -> Any:
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise RubikaError(f"Rubika {method} returned invalid JSON ({type(exc).__name__})") from None
        if not isinstance(payload, dict):
            raise RubikaError(f"Rubika {method} returned an unexpected response")

        status = str(payload.get("status") or "").upper()
        ok = payload.get("ok")
        if (status and status not in ("OK", "SUCCESS")) or ok is False:
            error_type = payload.get("error_type") or payload.get("error_code")
            description = payload.get("error_message") or payload.get("description") or payload.get("message")
            suffix = f" ({error_type})" if error_type else ""
            raise RubikaError(f"Rubika {method} failed{suffix}: {description or 'API error'}",
                              str(error_type) if error_type is not None else None)

        if "data" in payload:
            return payload.get("data")
        if "result" in payload:
            return payload.get("result")
        return payload

    def call(self, method: str, fields: Optional[Dict[str, Any]] = None,
             max_retries: int = 3) -> Any:
        body = json.dumps(fields or {}, ensure_ascii=False).encode("utf-8")
        last_error = "network error"
        for attempt in range(max_retries):
            req = urllib.request.Request(
                self._url(method), data=body, method="POST",
                headers={"Content-Type": "application/json", "User-Agent": "eitaa2rubika/1.0"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as response:
                    return self._decode_payload(response.read(), method)
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                try:
                    self._decode_payload(raw, method)
                except RubikaError as api_exc:
                    raise RubikaError(self._redact(api_exc), api_exc.error_type) from None
                raise RubikaError(f"Rubika {method} HTTP {exc.code}") from None
            except RubikaError as exc:
                sanitized = self._redact(exc)
                if sanitized != str(exc):
                    raise RubikaError(sanitized, exc.error_type) from None
                raise
            except Exception as exc:
                last_error = self._redact(f"{type(exc).__name__}: {exc}")
                if attempt < max_retries - 1:
                    time.sleep(2 * (attempt + 1))
        raise RubikaError(f"Rubika {method} request failed: {last_error}")

    def get_me(self) -> Dict[str, Any]:
        result = self.call("getMe")
        if isinstance(result, dict) and isinstance(result.get("bot"), dict):
            return result["bot"]
        return result if isinstance(result, dict) else {}

    def get_updates(self) -> Any:
        """Return pending bot updates, used to discover channel chat ids."""
        return self.call("getUpdates")

    def send_message(self, chat_id: str, text: str, **extra: Any) -> Any:
        fields: Dict[str, Any] = {"chat_id": str(chat_id), "text": text[:MAX_TEXT_CHARS]}
        for key in ("reply_to_message_id", "disable_notification", "metadata"):
            value = extra.get(key)
            if value is not None:
                fields[key] = str(value) if key == "reply_to_message_id" else value
        return self.call("sendMessage", fields)

    def request_send_file(self, file_type: str) -> Dict[str, Any]:
        result = self.call("requestSendFile", {"type": file_type})
        if not isinstance(result, dict):
            raise RubikaError("Rubika requestSendFile returned an unexpected response")
        return result

    def send_file(self, chat_id: str, data: bytes, filename: str, file_type: str,
                  text: Optional[str] = None, reply_to_message_id: Optional[str] = None) -> Any:
        """Upload a file with the documented Rubika requestSendFile flow."""
        import mimetypes

        info = self.request_send_file(file_type)
        upload_url = info.get("upload_url")
        if not isinstance(upload_url, str) or not upload_url.startswith("https://"):
            raise RubikaError("Rubika requestSendFile did not return a valid HTTPS upload URL")
        body, content_type = _multipart_file(
            filename, data, mimetypes.guess_type(filename)[0] or "application/octet-stream"
        )
        request = urllib.request.Request(
            upload_url, data=body, method="POST",
            headers={"Content-Type": content_type, "User-Agent": "eitaa2rubika/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                uploaded = self._decode_payload(response.read(), "file upload")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                self._decode_payload(raw, "file upload")
            except RubikaError as api_exc:
                raise RubikaError(self._redact(api_exc), api_exc.error_type) from None
            raise RubikaError(f"Rubika file upload HTTP {exc.code}") from None
        except RubikaError as exc:
            sanitized = self._redact(exc)
            if sanitized != str(exc):
                raise RubikaError(sanitized, exc.error_type) from None
            raise
        except Exception as exc:
            raise RubikaError(self._redact(f"Rubika file upload failed: {type(exc).__name__}: {exc}")) from None

        file_id = uploaded.get("file_id") if isinstance(uploaded, dict) else None
        if not file_id and isinstance(uploaded, dict) and isinstance(uploaded.get("file"), dict):
            file_id = uploaded["file"].get("file_id")
        if not file_id:
            raise RubikaError("Rubika file upload response did not contain file_id")

        fields: Dict[str, Any] = {"chat_id": str(chat_id), "file_id": str(file_id)}
        if text:
            fields["text"] = text[:MAX_TEXT_CHARS]
        if reply_to_message_id:
            fields["reply_to_message_id"] = str(reply_to_message_id)
        return self.call("sendFile", fields)

    def send_location(self, chat_id: str, latitude: float, longitude: float,
                      reply_to_message_id: Optional[str] = None) -> Any:
        fields: Dict[str, Any] = {
            "chat_id": str(chat_id), "latitude": latitude, "longitude": longitude,
        }
        if reply_to_message_id:
            fields["reply_to_message_id"] = str(reply_to_message_id)
        return self.call("sendLocation", fields)

    def send_contact(self, chat_id: str, first_name: str, phone_number: str,
                     last_name: Optional[str] = None,
                     reply_to_message_id: Optional[str] = None) -> Any:
        fields: Dict[str, Any] = {
            "chat_id": str(chat_id), "first_name": first_name, "phone_number": phone_number,
        }
        if last_name:
            fields["last_name"] = last_name
        if reply_to_message_id:
            fields["reply_to_message_id"] = str(reply_to_message_id)
        return self.call("sendContact", fields)

    def edit_message_text(self, chat_id: str, message_id: str, text: str) -> Any:
        return self.call("editMessageText", {
            "chat_id": str(chat_id), "message_id": str(message_id), "text": text[:MAX_TEXT_CHARS],
        })

    def delete_message(self, chat_id: str, message_id: str) -> Any:
        return self.call("deleteMessage", {"chat_id": str(chat_id), "message_id": str(message_id)})

    def pin_chat_message(self, chat_id: str, message_id: str,
                         disable_notification: bool = True) -> Any:
        return self.call("pinChatMessage", {
            "chat_id": str(chat_id),
            "message_id": str(message_id),
            "disable_notification": bool(disable_notification),
        })

    def unpin_chat_message(self, chat_id: str, message_id: str) -> Any:
        return self.call("unpinChatMessage", {
            "chat_id": str(chat_id),
            "message_id": str(message_id),
        })
