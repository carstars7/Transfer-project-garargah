"""Unit tests for the Rubika Bot API v3 client (network is fully mocked)."""

from __future__ import annotations

import json
import unittest
from urllib.parse import quote
from unittest import mock

from eitaa2bale.rubika import RubikaClient, RubikaError


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class RubikaClientTests(unittest.TestCase):
    def test_get_me_uses_v3_endpoint_and_unwraps_bot(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append((request, timeout))
            return FakeResponse({"status": "OK", "data": {"bot": {"username": "test_bot"}}})

        client = RubikaClient("SECRET-TOKEN")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = client.get_me()
        self.assertEqual(result["username"], "test_bot")
        request, timeout = calls[0]
        self.assertTrue(request.full_url.endswith("/v3/SECRET-TOKEN/getMe"))
        self.assertEqual(json.loads(request.data), {})
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(timeout, 90)

    def test_get_updates_calls_the_updates_method(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            return FakeResponse({"status": "OK", "data": {"updates": [
                {"chat_id": "rubika-chat-id", "channel_post": {"text": "test"}}
            ]}})

        client = RubikaClient("SECRET")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = client.get_updates()
        self.assertEqual(result["updates"][0]["chat_id"], "rubika-chat-id")
        self.assertTrue(calls[0].full_url.endswith("/v3/SECRET/getUpdates"))
        self.assertEqual(json.loads(calls[0].data), {})

    def test_api_error_is_reported_without_token(self):
        client = RubikaClient("VERY-SECRET")
        response = FakeResponse({"status": "ERROR", "error_type": "INVALID_TOKEN",
                                 "error_message": "token rejected"})
        with mock.patch("urllib.request.urlopen", lambda *_a, **_kw: response):
            with self.assertRaises(RubikaError) as caught:
                client.call("getMe", max_retries=1)
        self.assertIn("INVALID_TOKEN", str(caught.exception))
        self.assertNotIn("VERY-SECRET", str(caught.exception))

    def test_transport_error_redacts_token(self):
        client = RubikaClient("VERY-SECRET")

        def fail(_request, timeout=None):
            raise OSError("failed URL contained VERY-SECRET")

        with mock.patch("urllib.request.urlopen", fail):
            with self.assertRaises(RubikaError) as caught:
                client.call("getMe", max_retries=1)
        self.assertNotIn("VERY-SECRET", str(caught.exception))

    def test_url_encoded_token_is_redacted_from_transport_errors(self):
        token = "SECRET/with+reserved"
        encoded = quote(token, safe=":-_.")
        client = RubikaClient(token)

        def fail(_request, timeout=None):
            raise OSError(f"request failed at /v3/{encoded}/getMe")

        with mock.patch("urllib.request.urlopen", fail):
            with self.assertRaises(RubikaError) as caught:
                client.call("getMe", max_retries=1)
        self.assertNotIn(token, str(caught.exception))
        self.assertNotIn(encoded, str(caught.exception))

    def test_send_file_uploads_then_sends_file_with_reply(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            if request.full_url.endswith("/requestSendFile"):
                return FakeResponse({"status": "OK", "data": {
                    "upload_url": "https://upload.rubika.ir/upload-test"}})
            if request.full_url == "https://upload.rubika.ir/upload-test":
                return FakeResponse({"status": "OK", "data": {"file_id": "file-123"}})
            if request.full_url.endswith("/sendFile"):
                return FakeResponse({"status": "OK", "data": {"message_id": "message-456"}})
            self.fail(f"unexpected URL {request.full_url}")

        client = RubikaClient("SECRET")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = client.send_file(
                "chat-1", b"image bytes", "photo.jpg", "Image",
                text="توضیح", reply_to_message_id="parent-9",
            )
        self.assertEqual(result["message_id"], "message-456")
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[0].full_url.endswith("/v3/SECRET/requestSendFile"))
        self.assertEqual(json.loads(calls[0].data), {"type": "Image"})
        self.assertEqual(calls[1].get_header("Content-type").split(";", 1)[0], "multipart/form-data")
        self.assertIn(b'name="file"; filename="photo.jpg"', calls[1].data)
        self.assertIn(b"image bytes", calls[1].data)
        self.assertTrue(calls[2].full_url.endswith("/v3/SECRET/sendFile"))
        self.assertEqual(json.loads(calls[2].data), {
            "chat_id": "chat-1", "file_id": "file-123", "text": "توضیح",
            "reply_to_message_id": "parent-9",
        })

    def test_pin_and_unpin_use_bot_api_chat_methods(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            return FakeResponse({"status": "OK", "data": True})

        client = RubikaClient("TOKEN")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            client.pin_chat_message("chat-1", "msg-9")
            client.unpin_chat_message("chat-1", "msg-9")

        self.assertTrue(calls[0].full_url.endswith("/v3/TOKEN/pinChatMessage"))
        self.assertEqual(json.loads(calls[0].data), {
            "chat_id": "chat-1", "message_id": "msg-9", "disable_notification": True,
        })
        self.assertTrue(calls[1].full_url.endswith("/v3/TOKEN/unpinChatMessage"))
        self.assertEqual(json.loads(calls[1].data), {
            "chat_id": "chat-1", "message_id": "msg-9",
        })

    def test_location_coordinates_and_message_ids_are_strings(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            return FakeResponse({"status": "OK", "data": {"message_id": "loc-1"}})

        client = RubikaClient("TOKEN")
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = client.send_location("channel-id", 35.7, 51.4, "parent-2")
        self.assertEqual(result["message_id"], "loc-1")
        self.assertEqual(json.loads(calls[0].data), {
            "chat_id": "channel-id", "latitude": 35.7, "longitude": 51.4,
            "reply_to_message_id": "parent-2",
        })


if __name__ == "__main__":
    unittest.main()
