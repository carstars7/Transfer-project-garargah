"""Unit tests for eitaa2bale (standard-library unittest, no network)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from eitaa2bale.bale import BaleClient, split_text
from eitaa2bale.config import ChannelPair, Settings, _parse_channels_env
from eitaa2bale.eitaa import EitaaClient, parse_channel_page
from eitaa2bale.state import State
from eitaa2bale.sync import Syncer, format_post_text

FIXTURE = (Path(__file__).parent / "fixtures" / "channel_page.html").read_text(encoding="utf-8")


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.posts = parse_channel_page(FIXTURE, "demochan")
        self.by_id = {p.id: p for p in self.posts}

    def test_all_posts_found_in_order(self):
        self.assertEqual([p.id for p in self.posts], [43, 44, 45, 46, 47, 48, 49, 50, 51, 52])

    def test_text_post_links_and_escaping(self):
        p = self.by_id[43]
        self.assertIn("اطلاعیه مهم", p.text)
        self.assertIn("[لینک](https://eitaa.com/demochan)", p.text)
        # raw markdown specials are escaped
        self.assertIn("\\*", p.text)
        self.assertIn("\\_", p.text)
        self.assertEqual(p.published_at, "2026-12-10T09:15:00+00:00")
        self.assertEqual(p.media, [])

    def test_photo(self):
        p = self.by_id[44]
        self.assertEqual(len(p.media), 1)
        m = p.media[0]
        self.assertEqual(m.kind, "photo")
        self.assertTrue(m.downloadable)
        self.assertTrue(m.url.startswith("https://eitaa.com/download_abc123def456?token="))
        self.assertEqual(p.text, "عکس با متن")

    def test_playable_video(self):
        p = self.by_id[45]
        self.assertEqual(p.forwarded_from, "هدایت شده از کانال دیگر")
        self.assertEqual([m.kind for m in p.media], ["video"])
        v = p.media[0]
        self.assertEqual(v.duration, 31)
        self.assertIn("/download_video222", v.url)
        self.assertIn("/download_thumb111", v.thumb_url)

    def test_not_supported_video_falls_back_to_preview_photo(self):
        p = self.by_id[46]
        self.assertEqual([m.kind for m in p.media], ["photo"])
        self.assertIsNotNone(p.media[0].data)  # decoded from data: URI
        self.assertIn("video", p.unsupported)

    def test_album_order(self):
        p = self.by_id[47]
        kinds = [(m.kind, m.url.split("?")[0]) for m in p.media]
        self.assertEqual(kinds, [
            ("photo", "https://eitaa.com/download_album1"),
            ("photo", "https://eitaa.com/download_album2"),
            ("video", "https://eitaa.com/download_albumvideo"),
        ])

    def test_reply(self):
        p = self.by_id[48]
        self.assertEqual(p.reply_to, 43)
        self.assertEqual(p.text, "پاسخ به پیام قبلی")  # reply preview text excluded

    def test_document(self):
        p = self.by_id[49]
        self.assertEqual(len(p.media), 1)
        d = p.media[0]
        self.assertEqual(d.kind, "document")
        self.assertFalse(d.downloadable)
        self.assertEqual(d.title, "EitaaTrends.pdf")

    def test_sticker(self):
        p = self.by_id[50]
        self.assertEqual([m.kind for m in p.media], ["sticker"])
        self.assertEqual(p.media[0].data[:4], b"\x89PNG")

    def test_service_message(self):
        p = self.by_id[51]
        self.assertTrue(p.is_service)
        # pinned notice: readable label only, never the eitaa.com link
        self.assertEqual(p.text, "سنجاق پیغام")

    def test_photo_without_text(self):
        p = self.by_id[52]
        self.assertEqual(p.text, "")
        self.assertEqual([m.kind for m in p.media], ["photo"])

    def test_paging_url(self):
        c = EitaaClient()
        self.assertEqual(c.channel_url("testentegal"), "https://eitaa.com/testentegal")
        self.assertEqual(c.channel_url("@testentegal", before=40), "https://eitaa.com/testentegal?before=40")


class FakeEitaa(EitaaClient):
    def __init__(self, pages, blob=b"FAKEDATA"):
        super().__init__()
        self.pages = pages  # list of html strings served for consecutive calls
        self.blob = blob
        self.calls = []
        self.downloads = []

    def fetch_channel_html(self, channel, before=None):
        self.calls.append((channel, before))
        idx = min(len(self.calls) - 1, len(self.pages) - 1)
        return self.pages[idx]

    def download(self, url, max_bytes):
        self.downloads.append(url)
        if "fail" in url:
            raise RuntimeError("boom")
        return self.blob


class FakeBale(BaleClient):
    def __init__(self):
        super().__init__("test-token")
        self.sent = []

    def call(self, method, fields=None, files=None, max_retries=3):
        self.sent.append({"method": method, "fields": fields or {},
                          "files": {k: (v[0], len(v[1])) for k, v in (files or {}).items()}})
        return {"message_id": len(self.sent)}

    def get_me(self):
        return {"id": 1, "username": "test_bot"}


class SyncTests(unittest.TestCase):
    def make_settings(self, **kw):
        base = dict(channels=[ChannelPair("demochan", "@testentegal")],
                    bale_token="test-token", initial_sync="skip")
        base.update(kw)
        return Settings(**base)

    def test_initial_sync_skip_sends_nothing_then_new_post_is_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            eitaa = FakeEitaa([FIXTURE])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=bale)
            syncer.run()
            self.assertEqual(bale.sent, [])
            entry = state.data["channels"]["demochan"]
            self.assertTrue(entry["initialized"])
            self.assertEqual(entry["last_seen_id"], 52)

            # newer page containing 52 and a brand-new 53
            new_page = FIXTURE.replace(
                "<!-- 43: plain text post with link -->",
                '<div class="etme_widget_message_wrap js-widget_message_wrap" id="53">'
                '<div class="etme_widget_message js-widget_message" data-post="demochan/53">'
                '<div class="etme_widget_message_bubble">'
                '<div class="etme_widget_message_text js-message_text">پیام جدید</div>'
                '</div></div></div><!-- 43: plain text post with link -->',
            )
            eitaa2 = FakeEitaa([new_page])
            syncer2 = Syncer(self.make_settings(), state, eitaa=eitaa2, bale=bale)
            syncer2.run()
            self.assertEqual(len(bale.sent), 1)
            self.assertEqual(bale.sent[0]["method"], "sendMessage")
            self.assertIn("پیام جدید", bale.sent[0]["fields"]["text"])
            self.assertEqual(state.data["channels"]["demochan"]["processed"]["53"]["status"], "ok")

    def test_catch_up_uses_pagination(self):
        page_new = make_page([63, 64, 65])
        page_old = make_page([60, 61, 62])
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            state.data["channels"]["demochan"] = {
                "bale": "@testentegal", "last_seen_id": 62, "processed": {}, "initialized": True,
            }
            eitaa = FakeEitaa([page_new, page_old])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=bale)
            syncer.run()
            # second fetch asks for posts older than the oldest id on the first page
            self.assertEqual(eitaa.calls[0][1], None)
            self.assertEqual(eitaa.calls[1][1], 63)
            # only the 3 new posts were sent; 60..62 are old and never sent
            self.assertEqual(len(bale.sent), 3)
            self.assertEqual(sorted(state.data["channels"]["demochan"]["processed"]),
                             ["63", "64", "65"])

    def test_dry_run_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            eitaa = FakeEitaa([FIXTURE])
            syncer = Syncer(self.make_settings(dry_run=True, initial_sync="all"), state,
                            eitaa=eitaa, bale=None)
            stats = syncer.run()
            self.assertEqual(stats["sent"], 0)

    def test_initial_sync_preview_matches_service_filter(self):
        # The public page of eitaa/testentegal only holds a pinned service post.
        page = make_page([1]).replace(
            '<div class="etme_widget_message_text js-message_text">پیام تازه 1</div>',
            '<div class="etme_widget_message_text js-message_text before_footer">'
            '<a class="etme_widget_message_author_name" href="/testentegal/">'
            '<span dir="auto">سنجاق پیغام</span></a> <span></span></div>')
        page = page.replace('class="etme_widget_message text_not_supported_wrap js-widget_message"',
                            'class="etme_widget_message text_not_supported_wrap service_message js-widget_message"')
        posts = parse_channel_page(page, "testentegal")
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].is_service)
        self.assertEqual(posts[0].text, "سنجاق پیغام")

    def test_send_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            eitaa = FakeEitaa([FIXTURE])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(send_latest=1), state, eitaa=eitaa, bale=bale)
            syncer.run()
            # post 52 is photo-only → one sendPhoto
            self.assertEqual([s["method"] for s in bale.sent], ["sendPhoto"])

    def test_photo_and_caption_then_followup_when_text_too_long(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            state.data["channels"]["demochan"] = {
                "bale": "@testentegal", "last_seen_id": 43, "processed": {
                    str(i): {"status": "ok", "attempts": 1} for i in (43,)
                }, "initialized": True,
            }
            eitaa = FakeEitaa([FIXTURE])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=bale)
            post = eitaa_post(44, "x" * 5000)
            pair = ChannelPair("demochan", "@testentegal")
            ok = syncer._deliver(pair, state.channel("demochan", "@testentegal"), post)
            self.assertTrue(ok)
            self.assertEqual([s["method"] for s in bale.sent], ["sendPhoto", "sendMessage"])
            self.assertEqual(len(bale.sent[0]["fields"]["caption"]), 4096)
            self.assertEqual(len(bale.sent[1]["fields"]["text"]), 904)

    def test_media_download_failure_falls_back_to_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            entry = state.channel("demochan", "@testentegal")
            eitaa = FakeEitaa([FIXTURE])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=bale)
            post = eitaa_post(44, "متن جایگزین")
            post.media[0].url = "https://eitaa.com/download_fail?token=x"
            pair = ChannelPair("demochan", "@testentegal")
            ok = syncer._deliver(pair, entry, post, force=True)
            self.assertTrue(ok)
            self.assertEqual([s["method"] for s in bale.sent], ["sendMessage"])
            self.assertIn("متن جایگزین", bale.sent[0]["fields"]["text"])

    def test_failed_send_is_retried_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            entry = state.channel("demochan", "@testentegal")
            eitaa = FakeEitaa([FIXTURE])

            class FlakyBale(FakeBale):
                def call(self, method, fields=None, files=None, max_retries=3):
                    raise RuntimeError("bale down")
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=FlakyBale())
            post = eitaa_post(43, "سلام")
            pair = ChannelPair("demochan", "@testentegal")
            self.assertFalse(syncer._deliver(pair, entry, post, force=True))
            self.assertEqual(entry["processed"]["43"]["status"], "failed")
            self.assertEqual(entry["processed"]["43"]["attempts"], 1)

    def test_document_post_adds_attachment_note_to_caption(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            entry = state.channel("demochan", "@testentegal")
            eitaa = FakeEitaa([FIXTURE])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=bale)
            posts = parse_channel_page(FIXTURE, "demochan")
            doc_post = next(p for p in posts if p.id == 49)
            pair = ChannelPair("demochan", "@testentegal")
            self.assertTrue(syncer._deliver(pair, entry, doc_post, force=True))
            self.assertEqual([s["method"] for s in bale.sent], ["sendMessage"])
            self.assertIn("EitaaTrends.pdf", bale.sent[0]["fields"]["text"])

    def test_service_message_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = State.load(os.path.join(tmp, "state.json"))
            state.data["channels"]["demochan"] = {
                "bale": "@testentegal", "last_seen_id": 50, "processed": {}, "initialized": True,
            }
            eitaa = FakeEitaa([FIXTURE])
            bale = FakeBale()
            syncer = Syncer(self.make_settings(), state, eitaa=eitaa, bale=bale)
            syncer.run()
            # only 52 (photo-only) is newer than 50 and is not a service message
            self.assertEqual([s["method"] for s in bale.sent], ["sendPhoto"])
            self.assertEqual(state.data["channels"]["demochan"]["processed"]["51"]["status"], "skipped")

    def test_state_roundtrip_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state", "state.json")
            state = State.load(path)
            entry = state.channel("demochan", "@testentegal")
            state.mark(entry, 10, "ok")
            self.assertTrue(state.save())
            self.assertFalse(state.save())  # unchanged → no rewrite
            again = State.load(path)
            self.assertTrue(again.is_done(again.channel("demochan", "@testentegal"), 10))

    def test_unchanged_baseline_does_not_dirty_state_or_refresh_timestamp(self):
        state = State.load("unused.json")
        entry = state.channel("demochan", "@testentegal")
        state.dirty = False

        state.set_baseline(entry, 42)
        first_timestamp = entry["initialized_at"]
        self.assertTrue(state.dirty)
        self.assertEqual(entry["last_seen_id"], 42)

        state.dirty = False
        state.set_baseline(entry, 42)
        self.assertFalse(state.dirty)
        self.assertEqual(entry["initialized_at"], first_timestamp)

        state.set_baseline(entry, 43)
        self.assertTrue(state.dirty)
        self.assertEqual(entry["last_seen_id"], 43)
        self.assertEqual(entry["initialized_at"], first_timestamp)

    def test_changing_rubika_destination_invalidates_old_rubika_message_ids(self):
        state = State.load("unused.json")
        entry = state.channel("demochan", "@testentegal", "rubika-old")
        state.mark(entry, 10, "ok", bale_ids=[7], bale_primary=7)
        record = entry["processed"]["10"]
        record.update({"rubika_status": "ok", "rubika_ids": ["old-id"],
                       "rubika_primary": "old-id", "rubika_fingerprint": "fp"})
        state.channel("demochan", "@testentegal", "rubika-new")
        self.assertNotIn("rubika_status", record)
        self.assertNotIn("rubika_ids", record)
        self.assertEqual(record["bale_primary"], 7)


def make_page(ids, text="پیام تازه"):
    """Build a minimal Eitaa channel page whose posts have the given ids."""
    blocks = []
    for i in ids:
        blocks.append(
            '<div class="etme_widget_message_wrap js-widget_message_wrap" id="%d">'
            '<div class="etme_widget_message text_not_supported_wrap js-widget_message" '
            'data-post="demochan/%d">'
            '<div class="etme_widget_message_bubble">'
            '<div class="etme_widget_message_text js-message_text">%s %d</div>'
            '</div></div></div>' % (i, i, text, i)
        )
    return ('<html><body><main><section class="etme_channel_history">'
            + "".join(blocks) + '</section></main></body></html>')


def eitaa_post(post_id, text):
    from eitaa2bale.eitaa import Post
    return Post(channel="demochan", id=post_id, text=text,
                media=[__import__("eitaa2bale.eitaa", fromlist=["MediaItem"]).MediaItem(
                    kind="photo", url="https://eitaa.com/download_ok?token=t", downloadable=True)])


class BaleClientTests(unittest.TestCase):
    def test_split_text(self):
        chunks = split_text("a" * 5000)
        self.assertEqual([len(c) for c in chunks], [4096, 904])

    def test_send_message_uses_json_and_returns_result(self):
        client = BaleClient("T")
        captured = {}

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"ok": True, "result": {"message_id": 7}}).encode()

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = req.data
            captured["ctype"] = req.headers.get("Content-type")
            return FakeResp()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = client.send_message("@chan", "سلام")
        self.assertEqual(result, {"message_id": 7})
        self.assertTrue(captured["url"].endswith("/botT/sendMessage"))
        self.assertEqual(json.loads(captured["body"]), {"chat_id": "@chan", "text": "سلام"})

    def test_send_photo_uses_multipart(self):
        client = BaleClient("T")
        captured = {}

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true, "result": {"message_id": 1}}'

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = req.data
            captured["ctype"] = req.headers.get("Content-type")
            return FakeResp()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            client.send_photo("@chan", b"\xff\xd8\xffJPEG", "photo.jpg", caption="cap")
        self.assertTrue(captured["url"].endswith("/botT/sendPhoto"))
        self.assertTrue(captured["ctype"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="photo"; filename="photo.jpg"', captured["body"])
        self.assertIn(b'name="caption"', captured["body"])
        self.assertIn(b"\xff\xd8\xffJPEG", captured["body"])

    def test_error_payload_raises(self):
        from eitaa2bale.bale import BaleError
        client = BaleClient("T")

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": false, "error_code": 400, "description": "chat not found"}'

        with mock.patch("urllib.request.urlopen", lambda req, timeout=None: FakeResp()):
            with self.assertRaises(BaleError):
                client.send_message("@chan", "x")


class ConfigTests(unittest.TestCase):
    def test_parse_channels_env(self):
        pairs = _parse_channels_env("testentegal:@testentegal, other=@dst, both:@b|r-chat")
        self.assertEqual([(p.eitaa, p.bale, p.rubika) for p in pairs], [
            ("testentegal", "@testentegal", ""), ("other", "@dst", ""),
            ("both", "@b", "r-chat"),
        ])

    def test_validate_requires_token(self):
        s = Settings(channels=[ChannelPair("a", "@b")], bale_token="")
        with self.assertRaises(ValueError):
            s.validate()


if __name__ == "__main__":
    unittest.main()
