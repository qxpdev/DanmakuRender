"""使用模拟浏览器 Cookie 验证同步，不访问网站。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class FakeBrowserContext:
    def __init__(self, cookies):
        self.exported = cookies
        self.urls = None

    def cookies(self, urls):
        self.urls = urls
        return self.exported


class TestSyncDouyuCookies(unittest.TestCase):
    def test_replaces_only_when_effective_cookies_change_and_clears_on_expiry(self):
        from tools.sync_douyu_cookies import sync_cookies

        context = FakeBrowserContext([
            {"name": "acf_uid", "value": "42", "expires": -1},
            {"name": "acf_auth", "value": "synthetic", "expires": -1},
            {"name": "old", "value": "expired", "expires": 1},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "private" / "cookies.json"
            self.assertEqual(sync_cookies(context, output), (True, True))
            self.assertEqual(context.urls, "https://www.douyu.com/")
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), {
                "acf_uid": "42", "acf_auth": "synthetic",
            })

            context.exported.reverse()
            with patch("tools.sync_douyu_cookies.os.replace") as replace:
                self.assertEqual(sync_cookies(context, output), (True, False))
                replace.assert_not_called()

            context.exported[1]["expires"] = 1
            self.assertEqual(sync_cookies(context, output), (False, True))
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), {})
            self.assertEqual(sync_cookies(context, output), (False, False))

    def test_failed_replace_keeps_last_good_file_and_removes_temp_file(self):
        from tools.sync_douyu_cookies import sync_cookies

        context = FakeBrowserContext([
            {"name": "acf_uid", "value": "42", "expires": -1},
            {"name": "dy_auth", "value": "new", "expires": -1},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "cookies.json"
            output.write_text('{"acf_uid":"42","dy_auth":"old"}', encoding="utf-8")
            with patch("tools.sync_douyu_cookies.os.replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    sync_cookies(context, output)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), {
                "acf_uid": "42", "dy_auth": "old",
            })
            self.assertEqual(list(output.parent.iterdir()), [output])
