"""Pure helpers of the build server. Run in the image (nothing on the host):
  docker run --rm -v "$PWD/server":/opt/web2apk/server --entrypoint python web2apk:deployed -m unittest discover -s tests -t . -v
"""
import asyncio
import unittest

import main


class ParseUrl(unittest.TestCase):
    def test_adds_https(self):
        self.assertEqual(main.parse_url(" example.com/path "), ("https://example.com/path", "example.com"))

    def test_keeps_http(self):
        self.assertEqual(main.parse_url("http://Example.com"), ("http://Example.com", "example.com"))

    def test_rejects(self):
        for bad in ("ftp://example.com", "https://", "exa mple.com", "javascript:alert(1)", "x" * 2100):
            with self.assertRaises(ValueError, msg=bad):
                main.parse_url(bad)


class Names(unittest.TestCase):
    def test_app_name(self):
        self.assertEqual(main.app_name("example.com"), "Example")
        self.assertEqual(main.app_name("www.shop.example.com"), "Shop")
        self.assertEqual(main.app_name("1.2.3.4"), "1.2.3.4")
        self.assertEqual(main.app_name("xn--e1afmkfd.com"), "Пример")  # punycode → readable

    def test_app_id_stable_per_url(self):
        # the same URL must map to the same package, or rebuilt APKs stop updating installed apps
        a = main.app_id("https://example.com/")
        self.assertEqual(a, main.app_id("https://example.com/"))
        self.assertNotEqual(a, main.app_id("https://example.org/"))
        self.assertRegex(a, r"^web2apk\.generated\.a[0-9a-f]{8}$")

    def test_android_string(self):
        self.assertEqual(main.android_string("Tom's \"App\" <b>&"), "Tom\\'s \\\"App\\\" &lt;b&gt;&amp;")
        self.assertEqual(main.android_string("@home"), "\\@home")
        self.assertEqual(main.android_string("?x"), "\\?x")


class Turnstile(unittest.TestCase):
    def test_skipped_without_secret(self):
        main.TURNSTILE_SECRET = ""
        self.assertTrue(asyncio.run(main.turnstile_ok("", None)))

    def test_token_required_with_secret(self):
        main.TURNSTILE_SECRET = "1x0000000000000000000000000000000AA"
        try:
            self.assertFalse(asyncio.run(main.turnstile_ok("", "203.0.113.7")))
        finally:
            main.TURNSTILE_SECRET = ""


if __name__ == "__main__":
    unittest.main()
