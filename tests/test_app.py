# -*- coding: utf-8 -*-
"""Unit tests for configuration, the tree-constrained fetch guard, the
/view content-type decisions and the built-in /diff rendering.

These tests need no network: fetches are served from a fake adapter
registered on the requests session used by the app (requests_mock-style,
hand-rolled so no extra dependency is needed).
"""
import gzip as gzip_mod
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import diff_browser
from diff_browser.config import Config
from diff_browser.fetch import is_under_tree

TREE = "https://tree.example.com/results/"


def make_config(**overrides):
    env = {"DIFF_BROWSER_TREE_URL": TREE}
    env.update(overrides)
    return Config(env=env)


class ConfigTest(unittest.TestCase):
    def test_minimal(self):
        cfg = Config(env={"DIFF_BROWSER_TREE_URL": "https://tree.example.com/results"})
        self.assertEqual(cfg.tree_url, "https://tree.example.com/results/")
        self.assertEqual(cfg.diff_backend, "builtin")
        self.assertFalse(cfg.shortener_enabled)
        self.assertTrue(cfg.view_proxy_enabled)
        self.assertTrue(cfg.tree_configured)

    def test_unconfigured(self):
        cfg = Config(env={})
        self.assertEqual(cfg.tree_url, "/")
        self.assertFalse(cfg.tree_configured)
        self.assertFalse(cfg.shortener_enabled)

    def test_overrides(self):
        cfg = make_config(DIFF_BROWSER_DIFF_BACKEND="external",
                          DIFF_BROWSER_EXTERNAL_DIFF_URL="https://diff.example.com/d",
                          DIFF_BROWSER_SHORTENER_URL="https://short.example.com/new",
                          DIFF_BROWSER_VIEW_PROXY="off",
                          DIFF_BROWSER_DIFF_MAX_LINES="42")
        self.assertEqual(cfg.diff_backend, "external")
        self.assertEqual(cfg.external_diff_url, "https://diff.example.com/d")
        self.assertTrue(cfg.shortener_enabled)
        self.assertFalse(cfg.view_proxy_enabled)
        self.assertEqual(cfg.diff_max_lines, 42)

    def test_bad_backend_falls_back_to_builtin(self):
        cfg = make_config(DIFF_BROWSER_DIFF_BACKEND="nonsense")
        self.assertEqual(cfg.diff_backend, "builtin")


class IsUnderTreeTest(unittest.TestCase):
    def test_prefix_rules(self):
        self.assertTrue(is_under_tree(TREE + "a/b.txt", TREE))
        self.assertTrue(is_under_tree(TREE, TREE))
        self.assertFalse(is_under_tree("https://tree.example.com/other/a.txt", TREE))
        self.assertFalse(is_under_tree("https://evil.example.com/results/a.txt", TREE))
        self.assertFalse(is_under_tree("http://tree.example.com/results/a.txt", TREE))
        self.assertFalse(is_under_tree("/relative/path", TREE))
        self.assertFalse(is_under_tree("", TREE))


class FakeAdapter(object):
    """Serves canned responses for requests.get/post without network."""

    def __init__(self):
        self.pages = {}
        self.hits = 0
        self.hits_by_url = {}

    def register(self, url, body, content_type="text/html", encoding=None, status=200):
        self.pages[url] = (body, content_type, encoding, status)

    def __call__(self, url, **kwargs):
        from requests.models import Response
        self.hits += 1
        self.hits_by_url[url] = self.hits_by_url.get(url, 0) + 1
        entry = self.pages.get(url)
        status = entry[3] if entry else 404
        resp = Response()
        resp.status_code = status
        resp.url = url
        if entry is not None:
            body, content_type, encoding = entry[0], entry[1], entry[2]
            resp.headers["Content-Type"] = content_type
            if encoding:
                resp.headers["Content-Encoding"] = encoding
            resp.raw = _Raw(body)
        return resp


class _Raw(object):
    """Minimal file-like body for a streamed Response."""

    def __init__(self, data):
        self._data = data if isinstance(data, bytes) else data.encode("utf-8")
        self._pos = 0
        self.decode_content = False

    def read(self, amt=None):
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos:] if amt is None else self._data[self._pos:self._pos + amt]
        self._pos += len(chunk)
        return chunk

    def close(self):
        pass


class AppTestBase(unittest.TestCase):
    def setUp(self):
        self.adapter = FakeAdapter()
        import requests
        self._old_get = requests.get
        self._old_post = requests.post
        requests.get = self.adapter
        requests.post = self.adapter

    def tearDown(self):
        import requests
        requests.get = self._old_get
        requests.post = self._old_post


class ListRouteTest(AppTestBase):
    def test_list_serves_parsed_entries(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "fixtures", "autoindex_flat.html")) as f:
            page = f.read()
        # The scraper fetches fetch_subpath with a trailing slash.
        self.adapter.register(TREE + "sched/x/", page)
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get("/list", query_string={"path": "/sched/x"})
        self.assertEqual(resp.status_code, 200)
        entries = resp.get_json()
        self.assertEqual(len(entries), 9)
        by_name = {e["name"]: e for e in entries}
        self.assertEqual(by_name["summary.txt"]["size_bytes"], 3072)

    def test_list_unconfigured_tree(self):
        app = diff_browser.create_app(Config(env={}))
        resp = app.test_client().get("/list", query_string={"path": "/x"})
        self.assertEqual(resp.status_code, 503)
        self.assertIn("error", resp.get_json())


class ViewRouteTest(AppTestBase):
    def _app(self, **overrides):
        return diff_browser.create_app(make_config(**overrides))

    def test_text_file_forced_plain(self):
        # Even when the tree server mislabels a log as octet-stream, /view
        # serves it as text/plain so the browser renders it.
        self.adapter.register(TREE + "a/mpstat.log", b"cpu usage\n",
                              content_type="application/octet-stream")
        resp = self._app().test_client().get("/view?url=" + TREE + "a/mpstat.log")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/plain"))
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")

    def test_image_passthrough(self):
        self.adapter.register(TREE + "a/heat.png", b"\x89PNG-data",
                              content_type="image/png")
        resp = self._app().test_client().get("/view?url=" + TREE + "a/heat.png")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["Content-Type"], "image/png")

    def test_html_served_unsandboxed(self):
        # Tree pages are already script-executable at their canonical URL
        # on the same host; a CSP sandbox on the proxy path only broke
        # JS-driven pages (gallery black screens). Type honesty stays via
        # nosniff, and archive members keep the stricter policy.
        self.adapter.register(TREE + "a/gallery.html", b"<html><script>x</script>",
                              content_type="text/html")
        resp = self._app().test_client().get("/view?url=" + TREE + "a/gallery.html")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Content-Security-Policy", resp.headers)
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")

    def test_gz_transfer_decoded(self):
        # Server with 'AddEncoding gzip .gz': body arrives decoded with the
        # inner type; /view relays it.
        self.adapter.register(TREE + "a/gallery.html.gz", b"<html>gallery",
                              content_type="text/html; charset=UTF-8",
                              encoding="gzip")
        resp = self._app().test_client().get("/view?url=" + TREE + "a/gallery.html.gz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/html"))
        self.assertIn(b"gallery", resp.data)

    def test_gz_raw_member(self):
        # Server without the rule: raw application/gzip bytes, decompressed
        # here with the type from the inner name.
        payload = gzip_mod.compress(b"log line one\nlog line two\n")
        self.adapter.register(TREE + "a/mpstat.log.gz", payload,
                              content_type="application/gzip")
        resp = self._app().test_client().get("/view?url=" + TREE + "a/mpstat.log.gz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/plain"))
        self.assertIn(b"log line one", resp.data)

    def test_unknown_binary_offered_as_download(self):
        self.adapter.register(TREE + "a/data.tar.xz", b"\xfd7zXZ",
                              content_type="application/x-xz")
        resp = self._app().test_client().get("/view?url=" + TREE + "a/data.tar.xz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", resp.headers["Content-Disposition"])

    def test_outside_tree_rejected(self):
        self.adapter.register("https://evil.example.com/x", b"nope")
        resp = self._app().test_client().get("/view?url=https://evil.example.com/x")
        self.assertEqual(resp.status_code, 400)

    def test_proxy_disabled_redirects_to_raw_url(self):
        self.adapter.register(TREE + "a/mpstat.log", b"cpu usage\n")
        resp = self._app(DIFF_BROWSER_VIEW_PROXY="off").test_client().get(
            "/view?url=" + TREE + "a/mpstat.log")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], TREE + "a/mpstat.log")


class DiffRouteTest(AppTestBase):
    def test_diff_renders_table(self):
        self.adapter.register(TREE + "a/one.log", b"alpha\nbeta\ngamma\n")
        self.adapter.register(TREE + "b/two.log", b"alpha\nBETA\ndelta\n")
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get("/diff?url1=" + TREE + "a/one.log&url2=" + TREE + "b/two.log")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode()
        self.assertIn('class="diff"', html)
        self.assertIn("diff_sub", html)
        self.assertIn("diff_add", html)
        self.assertIn("one.log", html)
        self.assertIn("two.log", html)

    def test_diff_identical(self):
        self.adapter.register(TREE + "a/one.log", b"same\n")
        self.adapter.register(TREE + "b/one.log", b"same\n")
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get("/diff?url1=" + TREE + "a/one.log&url2=" + TREE + "b/one.log")
        html = resp.data.decode()
        self.assertIn("identical", html)
        # The identical content is displayed below the notice.
        self.assertIn("file-content", html)
        self.assertIn("same", html)

    def test_diff_identical_binary_not_embedded(self):
        blob = bytes(range(256)) * 8
        self.adapter.register(TREE + "a/blob.bin", blob)
        self.adapter.register(TREE + "b/blob.bin", blob)
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get(
            "/diff?url1=" + TREE + "a/blob.bin&url2=" + TREE + "b/blob.bin")
        html = resp.data.decode()
        self.assertIn("identical", html)
        self.assertNotIn("file-content", html)

    def test_diff_line_cap_fallback(self):
        self.adapter.register(TREE + "a/big.log", b"\n".join(b"line %d" % i for i in range(500)))
        self.adapter.register(TREE + "b/big.log", b"\n".join(b"LINE %d" % i for i in range(500)))
        app = diff_browser.create_app(make_config(DIFF_BROWSER_DIFF_MAX_LINES="100"))
        resp = app.test_client().get("/diff?url1=" + TREE + "a/big.log&url2=" + TREE + "b/big.log")
        self.assertIn("exceed the inline diff limit", resp.data.decode())

    def test_diff_outside_tree_rejected(self):
        self.adapter.register(TREE + "a/one.log", b"x\n")
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get(
            "/diff?url1=https://evil.example.com/x&url2=" + TREE + "a/one.log")
        self.assertEqual(resp.status_code, 400)

    def test_diff_page_rich_link_follows_availability(self):
        self.adapter.register(TREE + "a/one.log", b"alpha\n")
        self.adapter.register(TREE + "b/two.log", b"beta\n")
        app = diff_browser.create_app(make_config(
            DIFF_BROWSER_DIFFOSCOPE_PATH="/bin/sh"))
        html = app.test_client().get(
            "/diff?url1=" + TREE + "a/one.log&url2=" + TREE + "b/two.log").data.decode()
        self.assertIn("Rich comparison", html)
        app = diff_browser.create_app(make_config(
            DIFF_BROWSER_DIFFOSCOPE_PATH="/nonexistent/tool"))
        html = app.test_client().get(
            "/diff?url1=" + TREE + "a/one.log&url2=" + TREE + "b/two.log").data.decode()
        self.assertNotIn("Rich comparison", html)


class MiscRoutesTest(AppTestBase):
    def test_health(self):
        app = diff_browser.create_app(make_config(
            DIFF_BROWSER_DIFFOSCOPE_PATH="/nonexistent/tool"))
        resp = app.test_client().get("/health")
        self.assertEqual(resp.get_json(),
                         {"status": "ok", "tree_configured": True,
                          "diffoscope": False})

    def test_shorten_unconfigured(self):
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get("/shorten?url=https://x/")
        self.assertEqual(resp.status_code, 503)

    def test_picker_bootstrap(self):
        app = diff_browser.create_app(make_config(
            DIFF_BROWSER_SHORTENER_URL="https://short.example.com/new",
            DIFF_BROWSER_DIFFOSCOPE_PATH="/nonexistent/tool"))
        resp = app.test_client().get("/?base=/a/&target=/b/")
        html = resp.data.decode()
        self.assertIn('"shortenerEnabled": true', html)
        self.assertIn('"diffoscopeAvailable": false', html)
        self.assertIn('"baseUrl": "https://tree.example.com/results/"', html)
        self.assertIn("static/picker.js", html)
        # The second compare button is gone; the smart one documents the
        # right-click modifier in its tooltip.
        self.assertNotIn("rich-compare-btn", html)
        self.assertIn("Right-click: rich diffoscope comparison", html)

    def test_image_compare_bootstrap(self):
        app = diff_browser.create_app(make_config())
        resp = app.test_client().get(
            "/image-compare?base=u1&target=u2&layout=overlay&opacity=70&scale=150&tx=5&ty=-5")
        html = resp.data.decode()
        self.assertIn('"layout": "overlay"', html)
        self.assertIn('"opacity": 70', html)
        self.assertIn("static/image_compare.js", html)


if __name__ == "__main__":
    unittest.main()
