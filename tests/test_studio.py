import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
import studio as s

class StudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = s.connect(Path(self.tmp.name) / "test.sqlite3")
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def test_draft_and_edit(self):
        key = s.add(self.db, "manual", "VK", "Привет")
        s.edit(self.db, key, "Новый текст")
        self.assertEqual(s.get(self.db, key)["body"], "Новый текст")
        self.assertEqual(s.get(self.db, key)["status"], "draft")
    def test_bundle_atomic(self):
        b = {"text": "hello", "targets": [{"platform":"manual"}, {"platform":"telegram","destination":"invalid"}]}
        with self.assertRaises(ValueError): s.add_bundle(self.db, b)
        self.assertEqual(s.export(self.db), [])
        b["targets"][1]["destination"] = "@mychannel"
        self.assertEqual(len(s.add_bundle(self.db, b)), 2)
    def test_duplicate_bundle_rejected(self):
        with self.assertRaises(ValueError):
            s.add_bundle(self.db, {"text":"x","targets":[{"platform":"manual"},{"platform":"manual"}]})
    def test_dates(self):
        self.assertEqual(s.parse_date("2027-01-02T10:00:00+03:00"), "2027-01-02T07:00:00+00:00")
        with self.assertRaises(ValueError): s.parse_date("2027-01-02T10:00:00")
    def test_future_never_sent(self):
        key = s.add(self.db, "telegram", "@mychannel", "hello", "2099-01-01T00:00:00Z")
        send = Mock()
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, {}, send)
        send.assert_not_called()
    def test_confirmation_and_no_credentials(self):
        key = s.add(self.db, "telegram", "@mychannel", "hello")
        send = Mock()
        with self.assertRaises(ValueError): s.publish(self.db, key, "yes", {}, send)
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, {}, send)
        send.assert_not_called()
        self.assertEqual(s.get(self.db, key)["status"], "draft")
    def test_telegram_success_and_no_duplicate(self):
        key = s.add(self.db, "telegram", "@mychannel", "hello")
        send = Mock(return_value={"ok":True,"result":{"message_id":42}})
        env = {"TELEGRAM_BOT_TOKEN":"123:abc"}
        self.assertEqual(s.publish(self.db, key, "PUBLISH "+key, env, send), "42")
        self.assertEqual(send.call_args.args[2]["chat_id"], "@mychannel")
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, env, send)
        self.assertEqual(send.call_count, 1)
        self.assertNotIn("123:abc", json.dumps(s.export(self.db)))
    def test_ambiguous_failure_blocks_retry(self):
        key = s.add(self.db, "telegram", "@mychannel", "hello")
        send = Mock(side_effect=TimeoutError())
        env = {"TELEGRAM_BOT_TOKEN":"123:abc"}
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, env, send)
        self.assertEqual(s.get(self.db, key)["status"], "unknown")
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, env, send)
        self.assertEqual(send.call_count, 1)
    def test_mastodon_spec(self):
        p = {"id":"abc","platform":"mastodon","destination":"https://social.example.org","body":"hello"}
        url, headers, data = s.request_spec(p, {"MASTODON_URL":"https://social.example.org", "MASTODON_ACCESS_TOKEN":"secret"})
        self.assertEqual(url, "https://social.example.org/api/v1/statuses")
        self.assertEqual(headers["Idempotency-Key"], "abc")
        self.assertEqual(data["visibility"], "public")
    def test_bad_origins(self):
        for url in ["http://example.org", "https://127.0.0.1", "https://localhost", "https://a.local", "https://user:pass@example.org", "https://example.org/path", "https://example.org:123"]:
            with self.subTest(url=url), self.assertRaises(ValueError): s.mastodon_origin(url)
    def test_manual_never_sent(self):
        key = s.add(self.db, "manual", "VK", "x")
        send = Mock()
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, {}, send)
        send.assert_not_called()
    def test_missing_remote_id_blocks_retry(self):
        key = s.add(self.db, "telegram", "@mychannel", "hello")
        send = Mock(return_value={"ok":True,"result":{}})
        with self.assertRaises(ValueError):
            s.publish(self.db, key, "PUBLISH "+key, {"TELEGRAM_BOT_TOKEN":"123:abc"}, send)
        self.assertEqual(s.get(self.db, key)["status"], "unknown")
    def test_bundle_target_date_and_invalid_media(self):
        bundle = {"text":"hello","due":"2027-01-02T10:00:00Z",
                  "targets":[{"platform":"manual","destination":"VK","due":"2027-01-03T10:00:00Z"},
                             {"platform":"manual","destination":"LinkedIn","media":42}]}
        with self.assertRaises(ValueError): s.add_bundle(self.db, bundle)
        self.assertEqual(s.export(self.db), [])
        bundle["targets"][1]["media"] = []
        keys = s.add_bundle(self.db, bundle)
        self.assertEqual(s.get(self.db, keys[0])["due"], "2027-01-03T10:00:00+00:00")
        self.assertEqual(s.get(self.db, keys[1])["due"], "2027-01-02T10:00:00+00:00")
    def test_page_form_and_escaping(self):
        from html.parser import HTMLParser
        class FormParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.csrf = None
                self.options = []
            def handle_starttag(self, tag, attrs):
                data = dict(attrs)
                if tag == "input" and data.get("name") == "csrf":
                    self.csrf = data.get("value")
            def handle_data(self, data):
                if data in s.PLATFORMS:
                    self.options.append(data)
        page = s.render_page([{"id":"123", "platform":"vk", "status":"draft",
                               "destination":"<x>", "body":"<script>x</script>"}], "TOKEN")
        parser = FormParser()
        parser.feed(page)
        self.assertEqual(parser.csrf, "TOKEN")
        self.assertEqual(set(parser.options), set(s.PLATFORMS))
        self.assertNotIn("<script>x</script>", page)
    def test_validation(self):
        with self.assertRaises(ValueError): s.add(self.db, "mastodon", "", "x"*501)
        with self.assertRaises(ValueError): s.add(self.db, "telegram", "oops", "text")
        with self.assertRaises(ValueError): s.add(self.db, "manual", "", " ")
if __name__ == "__main__": unittest.main()
