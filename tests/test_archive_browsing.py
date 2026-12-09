# -*- coding: utf-8 -*-
"""End-to-end backend tests for in-archive browsing (KPQ-3328): /list
with '!' paths, the /member endpoint, and compare endpoints accepting
member URLs.

Run with either:
    python3 -m unittest discover -s tests
    pytest
"""
import io
import os
import sys
import tarfile
import tempfile
import unittest
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_app import TREE, AppTestBase, make_config  # noqa: E402
from test_archive_cache import _fixture_tar_bytes  # noqa: E402

import diff_browser  # noqa: E402

ARCHIVE1 = TREE + "runs/uuid1/RawData.tar.xz"
ARCHIVE2 = TREE + "runs/uuid2/RawData.tar.xz"
NESTED1 = TREE + "runs/nest1/RawData.tar.xz"
NESTED2 = TREE + "runs/nest2/RawData.tar.xz"


def _nested_fixture(topo_text):
    """outer RawData.tar.xz containing Config/topology-archive.tar.bz2,
    which itself contains a member tree (the user's real layout)."""
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w:bz2") as tar:
        def add(name, data, mtime):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = mtime
            tar.addfile(info, io.BytesIO(data))
        d = tarfile.TarInfo("nodes")
        d.type = tarfile.DIRTYPE
        d.mtime = 10
        tar.addfile(d)
        add("nodes/node0/cpulist", b"0-63\n", 11)
        add("nodes/node1/cpulist", b"64-127\n", 12)
        add("topology.txt", topo_text, 13)
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w:xz") as tar:
        info = tarfile.TarInfo("RawData/Config/topology-archive.tar.bz2")
        blob = inner.getvalue()
        info.size = len(blob)
        info.mtime = 20
        tar.addfile(info, io.BytesIO(blob))
        info = tarfile.TarInfo("RawData/summary.txt")
        data = b"outer summary\n"
        info.size = len(data)
        info.mtime = 21
        tar.addfile(info, io.BytesIO(data))
    return outer.getvalue()


def _nested_member_url(outer, inner_path, member):
    """Member URL of a member INSIDE a nested archive: the archive param
    is itself the nested archive's member URL."""
    inner_url = "/member?archive=%s&path=%s" % (
        quote(outer, safe=""), quote("RawData/Config/topology-archive.tar.bz2",
                                     safe=""))
    return "/member?archive=%s&path=%s" % (quote(inner_url, safe=""),
                                            quote(member, safe=""))


def _second_fixture():
    """Same shape as the first fixture, different content: comparable."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz") as tar:
        def add(name, data, mtime):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = mtime
            tar.addfile(info, io.BytesIO(data))
        add("RawData/PS/results.txt", b"alpha\ngamma\n", 2000)
        gz_member = tarfile.TarInfo("RawData/PS/gallery.html.gz")
        payload = b"<html>gallery</html>"
        import gzip as gzip_mod
        blob = gzip_mod.compress(payload)
        gz_member.size = len(blob)
        gz_member.mtime = 2001
        tar.addfile(gz_member, io.BytesIO(blob))
    return out.getvalue()


def _member_url(archive, path):
    return "/member?archive=%s&path=%s" % (quote(archive, safe=""),
                                           quote(path, safe=""))


class ArchiveBrowsingTest(AppTestBase):
    def setUp(self):
        super(ArchiveBrowsingTest, self).setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.adapter.register(ARCHIVE1, _fixture_tar_bytes(),
                              content_type="application/x-xz")
        self.adapter.register(ARCHIVE2, _second_fixture(),
                              content_type="application/x-xz")
        self.adapter.register(NESTED1, _nested_fixture(b"topo one\n"),
                              content_type="application/x-xz")
        self.adapter.register(NESTED2, _nested_fixture(b"topo two\n"),
                              content_type="application/x-xz")
        self.app = diff_browser.create_app(
            make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name))
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    # -- /list inside archives ---------------------------------------------
    def test_list_archive_root_and_subdir(self):
        resp = self.client.get(
            "/list", query_string={"path": "/runs/uuid1/RawData.tar.xz!"})
        self.assertEqual(resp.status_code, 200)
        entries = resp.get_json()
        self.assertEqual([e["name"] for e in entries], ["RawData"])
        self.assertTrue(entries[0]["is_dir"])
        self.assertEqual(entries[0]["path"],
                         "/runs/uuid1/RawData.tar.xz!/RawData/")

        resp = self.client.get(
            "/list", query_string={"path": "/runs/uuid1/RawData.tar.xz!/RawData/"})
        entries = resp.get_json()
        by_name = {e["name"]: e for e in entries}
        self.assertEqual(sorted(by_name),
                         ["Config", "PS", "empty.txt", "summary.txt"])
        self.assertTrue(by_name["PS"]["is_dir"])
        e = by_name["summary.txt"]
        self.assertFalse(e["is_dir"])
        self.assertEqual(e["size_bytes"], 12)
        self.assertEqual(e["size_human"], "12")
        self.assertEqual(e["mtime"], "1970-01-01T00:16")
        self.assertTrue(e["full_url"].startswith("member?archive="))
        self.assertIn("path=RawData%2Fsummary.txt", e["full_url"])

    def test_list_member_dir_files_and_symlinks(self):
        resp = self.client.get(
            "/list", query_string={"path": "/runs/uuid1/RawData.tar.xz!/RawData/PS/"})
        entries = resp.get_json()
        by_name = {e["name"]: e for e in entries}
        self.assertEqual(sorted(by_name),
                         ["dangling-link", "kernel.config", "mpstat.log",
                          "probe.stp", "results.txt", "trace.ascii"])
        self.assertIsNone(by_name["dangling-link"]["full_url"])
        self.assertTrue(by_name["dangling-link"].get("symlink"))
        self.assertIsNotNone(by_name["results.txt"]["full_url"])

    def test_list_rejects_non_archive_bang_path(self):
        resp = self.client.get("/list", query_string={"path": "/runs/uuid1!"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.get_json())

    def test_list_without_bang_unchanged(self):
        # A plain tree path must keep going through the Apache scrape.
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "fixtures", "autoindex_flat.html")) as f:
            self.adapter.register(TREE + "sched/x/", f.read())
        resp = self.client.get("/list", query_string={"path": "/sched/x"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()), 9)

    # -- /member ---------------------------------------------------------------
    def test_member_serving(self):
        url = _member_url(ARCHIVE1, "RawData/PS/results.txt")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"alpha\nbeta\n")
        self.assertTrue(resp.headers["Content-Type"].startswith("text/plain"))
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")

    def test_member_rejects_symlink_dir_and_missing(self):
        for path in ("RawData/PS/dangling-link", "RawData/PS", "no/such"):
            resp = self.client.get(_member_url(ARCHIVE1, path))
            self.assertEqual(resp.status_code, 404, path)

    def test_member_text_extension_types(self):
        # .ascii/.config/.stp render as plain text like .txt (application
        # override of the tree server's mime rules).
        for name in ("trace.ascii", "kernel.config", "probe.stp"):
            url = _member_url(ARCHIVE1, "RawData/PS/" + name)
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, name)
            self.assertTrue(resp.headers["Content-Type"].startswith(
                "text/plain"), name)

    def test_member_sniffs_extensionless_files(self):
        # sysfs-style extensionless text members render as text/plain;
        # binaries with the same lack of extension still download.
        text = self.client.get(_member_url(ARCHIVE1,
                                           "RawData/Config/sys/shmem_enabled"))
        self.assertEqual(text.status_code, 200)
        self.assertTrue(text.headers["Content-Type"].startswith("text/plain"))
        self.assertEqual(text.data, b"1\n")
        blob = self.client.get(_member_url(ARCHIVE1,
                                           "RawData/Config/sys/binary_blob"))
        self.assertEqual(blob.status_code, 200)
        self.assertEqual(blob.headers["Content-Type"],
                         "application/octet-stream")
        self.assertIn("attachment", blob.headers["Content-Disposition"])

    def test_member_xml_gets_native_type(self):
        resp = self.client.get(_member_url(ARCHIVE1, "RawData/Config/data.xml"))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith(
            "application/xml"))

    def test_extra_text_extensions_config(self):
        app = diff_browser.create_app(make_config(
            DIFF_BROWSER_CACHE_DIR=self.tmp.name,
            DIFF_BROWSER_EXTRA_TEXT_EXTENSIONS=".weird,FOO"))
        client = app.test_client()
        # Register a member with the extra extension in a fresh archive.
        import io as io_mod
        import tarfile as tarfile_mod
        out = io_mod.BytesIO()
        with tarfile_mod.open(fileobj=out, mode="w:xz") as tar:
            info = tarfile_mod.TarInfo("RawData/x/data.weird")
            info.size = 4
            info.mtime = 1
            tar.addfile(info, io_mod.BytesIO(b"weird text"))
        url = TREE + "runs/uuid9/RawData.tar.xz"
        self.adapter.register(url, out.getvalue(),
                              content_type="application/x-xz")
        resp = client.get(_member_url(url, "RawData/x/data.weird"))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/plain"))

    def test_nested_archive_listing(self):
        # The user's case: topology-archive.tar.bz2 inside RawData.tar.xz.
        path = "/runs/nest1/RawData.tar.xz!/RawData/Config/topology-archive.tar.bz2!"
        resp = self.client.get("/list", query_string={"path": path})
        self.assertEqual(resp.status_code, 200)
        entries = resp.get_json()
        self.assertEqual([e["name"] for e in entries],
                         ["nodes", "topology.txt"])
        self.assertTrue(entries[0]["is_dir"])
        self.assertEqual(entries[0]["path"], path + "/nodes/")
        e = entries[1]
        self.assertFalse(e["is_dir"])
        self.assertEqual(e["size_bytes"], len("topo one\n"))
        # The archive param is itself the nested archive's member URL
        # (path-absolute, quoted).
        self.assertTrue(
            e["full_url"].startswith("member?archive=%2Fmember%3F"))

        resp = self.client.get(
            "/list", query_string={"path": path + "/nodes/node0/"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([e["name"] for e in resp.get_json()], ["cpulist"])

    def test_nested_member_serving_and_diff(self):
        url1 = _nested_member_url(NESTED1, "", "topology.txt")
        url2 = _nested_member_url(NESTED2, "", "topology.txt")
        resp = self.client.get(url1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"topo one\n")
        resp = self.client.get("/diff?url1=%s&url2=%s"
                               % (quote(url1, safe=""), quote(url2, safe="")))
        self.assertEqual(resp.status_code, 200)
        # difflib escapes spaces in its table; assert on the diff marks.
        self.assertIn(b"diff_sub", resp.data)
        self.assertIn(b"diff_add", resp.data)

    def test_nested_chain_outside_tree_rejected(self):
        # A member URL whose nested archive resolves outside the tree.
        evil_inner = "/member?archive=%s&path=x.tar.bz2" % quote(
            "https://evil.example.com/a.tar.xz", safe="")
        url = "/member?archive=%s&path=whatever" % quote(evil_inner, safe="")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 400)

    def test_nested_depth_cap(self):
        path = "/runs/nest1/RawData.tar.xz"
        for _ in range(6):
            path += "!/RawData/Config/topology-archive.tar.bz2"
        resp = self.client.get("/list", query_string={"path": path})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("nesting", resp.get_json()["error"])

    def test_transfer_decoded_tar_gz_archive(self):
        # The web.tar.gz case: the server sets Content-Encoding: gzip, so
        # the HTTP client decodes the transfer and the downloaded body is
        # already the plain tar. The cache must sniff the bytes instead of
        # trusting the .tar.gz name.
        plain = io.BytesIO()
        with tarfile.open(fileobj=plain, mode="w") as tar:
            info = tarfile.TarInfo("web/index.html")
            data = b"<html>web</html>"
            info.size = len(data)
            info.mtime = 1
            tar.addfile(info, io.BytesIO(data))
        url = TREE + "sched/web.tar.gz"
        self.adapter.register(url, plain.getvalue(),
                              content_type="application/x-gzip")
        resp = self.client.get("/list", query_string={"path": "/sched/web.tar.gz!"})
        self.assertEqual(resp.status_code, 200)
        entries = resp.get_json()
        self.assertEqual([e["name"] for e in entries], ["web"])
        member = self.client.get(_member_url(url, "web/index.html"))
        self.assertEqual(member.data, b"<html>web</html>")

    def test_archive_download_cap_is_a_clean_error(self):
        # An archive whose (decoded) body exceeds the download cap answers
        # 413 JSON from /list, not an unhandled 500.
        cfg = make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name,
                          DIFF_BROWSER_ARCHIVE_MAX_DOWNLOAD="10")
        app = diff_browser.create_app(cfg)
        resp = app.test_client().get(
            "/list", query_string={"path": "/runs/uuid1/RawData.tar.xz!"})
        self.assertEqual(resp.status_code, 413)
        self.assertIn("error", resp.get_json())

    def test_member_rejects_outside_tree_archive(self):
        resp = self.client.get(_member_url("https://evil.example.com/a.tar.xz",
                                           "x"))
        self.assertEqual(resp.status_code, 400)

    # -- compare endpoints with member URLs --------------------------------------
    def test_diff_on_two_members(self):
        url1 = _member_url(ARCHIVE1, "RawData/PS/results.txt")
        url2 = _member_url(ARCHIVE2, "RawData/PS/results.txt")
        resp = self.client.get("/diff?url1=%s&url2=%s"
                               % (quote(url1, safe=""), quote(url2, safe="")))
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode()
        self.assertIn('class="diff"', html)
        self.assertIn("diff_sub", html)  # beta vs gamma

    def test_view_missing_member_is_404_not_500(self):
        url = _member_url(ARCHIVE1, "RawData/no/such/member")
        resp = self.client.get("/view?url=%s" % quote(url, safe=""))
        self.assertEqual(resp.status_code, 404)

    def test_view_member_gz(self):
        url = _member_url(ARCHIVE2, "RawData/PS/gallery.html.gz")
        resp = self.client.get("/view?url=%s" % quote(url, safe=""))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/html"))
        self.assertEqual(resp.data, b"<html>gallery</html>")

    def test_diff_rejects_member_with_outside_tree_archive(self):
        url1 = _member_url("https://evil.example.com/a.tar.xz", "x")
        url2 = _member_url(ARCHIVE1, "RawData/summary.txt")
        resp = self.client.get("/diff?url1=%s&url2=%s"
                               % (quote(url1, safe=""), quote(url2, safe="")))
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
