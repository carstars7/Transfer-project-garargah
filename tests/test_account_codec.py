"""End-to-end check of the account reader against the real eitaa-cli TL codec.

These tests need the optional ``eitaa-cli`` library.  They encode real TL
objects with its bundled layer-135 schema, decode them back exactly like the
client does after an HTTPS response, and feed the result to
``post_from_tl_message``.  This catches any mismatch between the schema field
names and the field names our reader expects.

Skipped automatically when ``eitaa-cli`` is not installed.
"""

from __future__ import annotations

import unittest

from eitaa2bale.eitaa_account import post_from_tl_message

try:
    from eitaa_cli.tl.codec import TLCodec
    HAVE_CODEC = True
except Exception:  # pragma: no cover - optional dependency
    HAVE_CODEC = False

# some bundled PhotoSize constructors carry an MTProto FileLocation
LOC = {"_": "fileLocation", "dc_id": 1, "volume_id": 1, "local_id": 2, "secret": 3}


@unittest.skipUnless(HAVE_CODEC, "eitaa-cli is not installed")
class CodecRoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.codec = TLCodec()

    def roundtrip(self, constructor, values):
        raw = self.codec.encode_constructor(constructor, values)
        return self.codec.decode_any(raw)

    def test_text_message_with_entities(self):
        # UTF-16 offsets: "سلام " = 5 units, "تست" = 3 units, " docs" = 5 units
        text = "سلام تست docs"
        decoded = self.roundtrip("message", {
            "id": 7,
            "date": 1766000000,
            "message": text,
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "entities": [
                {"_": "messageEntityBold", "offset": 5, "length": 3},
                {"_": "messageEntityTextUrl", "offset": 9, "length": 4, "url": "https://eitaa.com/x"},
            ],
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        self.assertEqual(post.id, 7)
        self.assertEqual(post.text, "سلام **تست** [docs](https://eitaa.com/x)")
        self.assertEqual(post.published_at, "2025-12-17T19:33:20+00:00")
        self.assertFalse(post.is_service)

    def test_photo_message(self):
        photo = {
            "_": "photo",
            "id": 555,
            "access_hash": 777,
            "file_reference": b"ref-1",
            "date": 1766000000,
            "sizes": [
                {"_": "photoStrippedSize", "type": "i", "bytes": b"tiny"},
                {"_": "photoSize", "type": "m", "location": LOC, "w": 320, "h": 240, "size": 9000},
                {"_": "photoSize", "type": "x", "location": LOC, "w": 800, "h": 600, "size": 30000},
            ],
            "dc_id": 1,
        }
        decoded = self.roundtrip("message", {
            "id": 8,
            "date": 1766000000,
            "message": "",
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "media": {"_": "messageMediaPhoto", "photo": photo},
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        self.assertEqual(len(post.media), 1)
        item = post.media[0]
        self.assertEqual(item.kind, "photo")
        self.assertTrue(item.downloadable)
        assert item.ref is not None
        location = item.ref["location"]
        self.assertEqual(location["_"], "inputPhotoFileLocation")
        self.assertEqual(location["id"], 555)
        self.assertEqual(location["access_hash"], 777)
        self.assertEqual(location["file_reference"], b"ref-1")
        self.assertEqual(location["thumb_size"], "x")
        self.assertEqual(item.ref["size"], 30000)
        self.assertEqual(item.filename, "photo-555.jpg")

    def test_document_message(self):
        document = {
            "_": "document",
            "id": 666,
            "access_hash": 888,
            "file_reference": b"ref-2",
            "date": 1766000000,
            "mime_type": "application/pdf",
            "size": 12345,
            "dc_id": 1,
            "attributes": [
                {"_": "documentAttributeFilename", "file_name": "گزارش.pdf"},
            ],
            "thumbs": [],
        }
        decoded = self.roundtrip("message", {
            "id": 9,
            "date": 1766000000,
            "message": "فایل",
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "media": {"_": "messageMediaDocument", "document": document},
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        item = post.media[0]
        self.assertEqual(item.kind, "document")
        self.assertTrue(item.downloadable)
        self.assertEqual(item.filename, "گزارش.pdf")
        assert item.ref is not None
        location = item.ref["location"]
        self.assertEqual(location["_"], "inputDocumentFileLocation")
        self.assertEqual(location["id"], 666)
        self.assertEqual(location["access_hash"], 888)
        self.assertEqual(location["file_reference"], b"ref-2")
        self.assertEqual(item.ref["size"], 12345)

    def test_video_message_with_thumbnail(self):
        document = {
            "_": "document",
            "id": 777,
            "access_hash": 999,
            "file_reference": b"ref-3",
            "date": 1766000000,
            "mime_type": "video/mp4",
            "size": 900000,
            "dc_id": 1,
            "attributes": [
                {"_": "documentAttributeVideo", "duration": 31, "w": 640, "h": 480},
                {"_": "documentAttributeFilename", "file_name": "clip.mp4"},
            ],
            "thumbs": [
                {"_": "photoSize", "type": "m", "location": LOC, "w": 160, "h": 120, "size": 3000},
            ],
        }
        decoded = self.roundtrip("message", {
            "id": 10,
            "date": 1766000000,
            "message": "",
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "media": {"_": "messageMediaDocument", "document": document},
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        item = post.media[0]
        self.assertEqual(item.kind, "video")
        self.assertEqual(item.duration, 31)
        assert item.thumb_ref is not None
        self.assertEqual(item.thumb_ref["location"]["thumb_size"], "m")
        self.assertEqual(item.thumb_ref["size"], 3000)

    def test_sticker_document(self):
        document = {
            "_": "document",
            "id": 888,
            "access_hash": 111,
            "file_reference": b"ref-4",
            "date": 1766000000,
            "mime_type": "image/webp",
            "size": 5000,
            "dc_id": 1,
            "attributes": [
                {"_": "documentAttributeSticker", "alt": "😀",
                 "stickerset": {"_": "inputStickerSetEmpty"}},
                {"_": "documentAttributeFilename", "file_name": "sticker.webp"},
            ],
            "thumbs": [],
        }
        decoded = self.roundtrip("message", {
            "id": 11,
            "date": 1766000000,
            "message": "",
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "media": {"_": "messageMediaDocument", "document": document},
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        self.assertEqual(post.media[0].kind, "sticker")

    def test_service_message(self):
        decoded = self.roundtrip("messageService", {
            "id": 1,
            "date": 1766000000,
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "action": {"_": "messageActionPinMessage"},
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        self.assertTrue(post.is_service)
        self.assertEqual(post.text, "سنجاق پیغام")

    def test_forward_header_from_name(self):
        decoded = self.roundtrip("message", {
            "id": 12,
            "date": 1766000000,
            "message": "متن",
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "fwd_from": {
                "_": "messageFwdHeader",
                "from_name": "کانال مبدأ",
                "date": 1765990000,
            },
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        self.assertEqual(post.forwarded_from, "هدایت شده از کانال مبدأ")

    def test_unknown_constructor_does_not_crash(self):
        # messageMediaUnsupported has no fields
        decoded = self.roundtrip("message", {
            "id": 13,
            "date": 1766000000,
            "message": "؟",
            "peer_id": {"_": "peerChannel", "channel_id": 12345},
            "flags": 0,
            "media": {"_": "messageMediaUnsupported"},
        })
        post = post_from_tl_message(decoded, "testentegal")
        assert post is not None
        self.assertEqual(post.media, [])


if __name__ == "__main__":
    unittest.main()
