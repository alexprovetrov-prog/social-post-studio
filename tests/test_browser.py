import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
import studio as s

class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = s.connect(Path(self.temp.name) / "test.sqlite3")
    def tearDown(self):
        self.db.close()
        self.temp.cleanup()
    def test_all_official_links(self):
        for platform, url in s.BROWSER_URLS.items():
            with self.subTest(platform=platform):
                key = s.add(self.db, platform, "@mychannel" if platform=="telegram" else "", "Тест")
                opener = Mock(return_value=True); clipboard = Mock()
                result = s.assist(self.db, key, True, True, clipboard, opener)
                self.assertTrue(url.startswith("https://"))
                self.assertEqual(result["url"], url)
                opener.assert_called_once_with(url)
                clipboard.assert_called_once_with("Тест")
                self.assertEqual(s.get(self.db, key)["status"], "draft")
    def test_media_paths(self):
        file = Path(self.temp.name) / "clip.mp4"
        file.write_bytes(b"test")
        key = s.add(self.db, "youtube", "", "Описание", media=[str(file)])
        self.assertEqual(s.assist(self.db, key)["media"], [str(file.resolve())])
        file.unlink()
        with self.assertRaises(ValueError): s.assist(self.db, key)
    def test_manual_mark_requires_confirmation(self):
        key = s.add(self.db, "vk", "", "Тест")
        with self.assertRaises(ValueError): s.mark_manual(self.db, key, "yes")
        with self.assertRaises(ValueError): s.mark_manual(self.db, key, "MARK "+key, "http://example.org")
        self.assertEqual(s.get(self.db, key)["status"], "draft")
        s.mark_manual(self.db, key, "MARK "+key, "https://vk.com/wall1_2")
        self.assertEqual(s.get(self.db, key)["status"], "manual_published")
        with self.assertRaises(ValueError): s.assist(self.db, key)
    def test_no_api_for_browser_platform(self):
        key = s.add(self.db, "instagram", "", "Тест")
        send = Mock()
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, {}, send)
        send.assert_not_called()
    def test_media_never_sent_by_text_adapter(self):
        file = Path(self.temp.name) / "photo.jpg"
        file.write_bytes(b"test")
        key = s.add(self.db, "telegram", "@mychannel", "Тест", media=[str(file)])
        send = Mock()
        with self.assertRaises(ValueError): s.publish(self.db, key, "PUBLISH "+key, {"TELEGRAM_BOT_TOKEN":"123:abc"}, send)
        send.assert_not_called()
    def test_panel_renders(self):
        page = s.PAGE % ("", "<option>vk</option>", "test-csrf", "<p>Пусто</p>")
        self.assertIn("test-csrf", page)
        self.assertIn("<option>vk</option>", page)

if __name__ == "__main__": unittest.main()
