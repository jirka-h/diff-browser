# -*- coding: utf-8 -*-
"""Unit tests for the archive cache (KPQ-3328 phase 1).

A fixture .tar.xz is built in-test with tarfile: subdirectories, files
with known content and mtimes, and a dangling symlink, mirroring the
shape of real RawData.tar.xz archives (which root everything under
RawData/ and snapshot sysfs wiring as relative symlinks).

Run with either:
    python3 -m unittest discover -s tests
    pytest
"""
import io
import os
import sys
import tarfile
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_app import TREE, AppTestBase, make_config  # noqa: E402

from diff_browser import archive_cache as ac  # noqa: E402

ARCHIVE_URL = TREE + "runs/uuid1/RawData.tar.xz"
OTHER_ARCHIVE_URL = TREE + "runs/uuid2/RawData.tar.xz"


def _fixture_tar_bytes():
    """A small archive with the shapes that matter: nested dirs, files
    with distinct content/mtimes/sizes, an explicit dir entry, and a
    dangling relative symlink."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz") as tar:
        def add(name, data, mtime):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = mtime
            tar.addfile(info, io.BytesIO(data))
        d = tarfile.TarInfo("RawData/PS")
        d.type = tarfile.DIRTYPE
        d.mtime = 100
        tar.addfile(d)
        add("RawData/PS/results.txt", b"alpha\nbeta\n", 1000)
        add("RawData/PS/mpstat.log", b"cpu usage here\n" * 100, 1001)
        add("RawData/PS/trace.ascii", b"  ascii art\n", 1005)
        add("RawData/Config/sys/shmem_enabled", b"1\n", 1008)
        add("RawData/Config/sys/binary_blob", b"\x00\x01\x02\xff\xfe", 1009)
        add("RawData/Config/data.xml", b"<r><x/></r>\n", 1010)
        add("RawData/PS/kernel.config", b"CONFIG_FOO=y\n", 1006)
        add("RawData/PS/probe.stp", b"probe begin { } end\n", 1007)
        add("RawData/summary.txt", b"the summary\n", 1002)
        add("RawData/empty.txt", b"", 1003)
        link = tarfile.TarInfo("RawData/PS/dangling-link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../never/captured"
        link.mtime = 1004
        tar.addfile(link)
    return out.getvalue()


class ArchiveCacheTest(AppTestBase):
    def setUp(self):
        super(ArchiveCacheTest, self).setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.fixture = _fixture_tar_bytes()
        self.adapter.register(ARCHIVE_URL, self.fixture,
                              content_type="application/x-xz")
        self.other_fixture = _fixture_tar_bytes()
        self.adapter.register(OTHER_ARCHIVE_URL, self.other_fixture,
                              content_type="application/x-xz")
        self.downloads = [0]

        # Count downloads through the fake adapter (registration order
        # already counted; wrap to observe hits on the archive URL).

    def tearDown(self):
        self.tmp.cleanup()

    def _config(self, **overrides):
        return make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name, **overrides)

    def _store(self, **overrides):
        return ac.ArchiveStore(self._config(**overrides))

    # -- core behavior ------------------------------------------------------
    def test_index_and_member_reads(self):
        store = self._store()
        tar_path, index = store.ensure_cached(ARCHIVE_URL)
        self.assertTrue(os.path.exists(tar_path))
        members = index["members"]
        self.assertEqual(members["RawData/PS/results.txt"]["size"], 11)
        self.assertEqual(members["RawData/PS/results.txt"]["mtime"], 1000)
        self.assertEqual(members["RawData/PS/results.txt"]["type"], ac.TYPE_FILE)
        self.assertEqual(members["RawData/PS"]["type"], ac.TYPE_DIR)
        self.assertEqual(members["RawData/PS/dangling-link"]["type"], ac.TYPE_LINK)
        self.assertEqual(
            members["RawData/PS/dangling-link"]["linkname"],
            "../../never/captured")
        # Offsets are true data offsets into the plain tar.
        data, mtime = store.read_member(ARCHIVE_URL, "RawData/PS/results.txt")
        self.assertEqual(data, b"alpha\nbeta\n")
        self.assertEqual(mtime, 1000)
        data, _ = store.read_member(ARCHIVE_URL, "RawData/PS/mpstat.log")
        self.assertEqual(data, b"cpu usage here\n" * 100)
        # Empty members round-trip.
        data, _ = store.read_member(ARCHIVE_URL, "RawData/empty.txt")
        self.assertEqual(data, b"")
        # Member-name normalization accepts redundant forms.
        data, _ = store.read_member(ARCHIVE_URL, "./RawData//PS/results.txt")
        self.assertEqual(data, b"alpha\nbeta\n")

    def test_second_use_reuses_cache(self):
        store = self._store()
        store.ensure_cached(ARCHIVE_URL)
        hits = self.adapter.hits
        store.ensure_cached(ARCHIVE_URL)
        store.read_member(ARCHIVE_URL, "RawData/summary.txt")
        self.assertEqual(self.adapter.hits, hits)

    def test_listing(self):
        store = self._store()
        root = store.list_dir(ARCHIVE_URL, "")
        self.assertEqual([e["name"] for e in root], ["RawData"])
        self.assertEqual(root[0]["type"], ac.TYPE_DIR)
        raw = store.list_dir(ARCHIVE_URL, "RawData")
        self.assertEqual([e["name"] for e in raw],
                         ["Config", "PS", "empty.txt", "summary.txt"])
        by_name = {e["name"]: e for e in raw}
        self.assertEqual(by_name["PS"]["type"], ac.TYPE_DIR)
        self.assertEqual(by_name["summary.txt"]["type"], ac.TYPE_FILE)
        self.assertEqual(by_name["summary.txt"]["size"], 12)
        ps = store.list_dir(ARCHIVE_URL, "RawData/PS")
        self.assertEqual([e["name"] for e in ps],
                         ["dangling-link", "kernel.config", "mpstat.log",
                          "probe.stp", "results.txt", "trace.ascii"])
        by_name = {e["name"]: e for e in ps}
        self.assertEqual(by_name["dangling-link"]["type"], ac.TYPE_LINK)
        # Implicit directories (no explicit entry) list too.
        store2 = self._store()
        # Build an archive with only file members under a/b/.
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:xz") as tar:
            info = tarfile.TarInfo("x/y/f.txt")
            info.size = 3
            info.mtime = 5
            tar.addfile(info, io.BytesIO(b"abc"))
        url = TREE + "runs/uuid3/RawData.tar.xz"
        self.adapter.register(url, out.getvalue(), content_type="application/x-xz")
        entries = store2.list_dir(url, "")
        self.assertEqual([e["name"] for e in entries], ["x"])
        self.assertEqual(entries[0]["type"], ac.TYPE_DIR)
        self.assertEqual([e["name"] for e in store2.list_dir(url, "x")], ["y"])

    def test_non_regular_members_rejected(self):
        store = self._store()
        for member in ("RawData/PS/dangling-link", "RawData/PS", "nope"):
            with self.assertRaises(ac.ArchiveCacheError) as ctx:
                store.read_member(ARCHIVE_URL, member)
            self.assertEqual(ctx.exception.status, 404)

    # -- caps ---------------------------------------------------------------
    def test_uncompressed_cap(self):
        store = self._store(DIFF_BROWSER_ARCHIVE_MAX_UNCOMPRESSED="1000")
        with self.assertRaises(ac.ArchiveCacheError) as ctx:
            store.ensure_cached(ARCHIVE_URL)
        self.assertEqual(ctx.exception.status, 413)

    def test_member_count_cap(self):
        store = self._store(DIFF_BROWSER_ARCHIVE_MAX_MEMBERS="3")
        with self.assertRaises(ac.ArchiveCacheError) as ctx:
            store.ensure_cached(ARCHIVE_URL)
        self.assertEqual(ctx.exception.status, 413)
        # The failed build left nothing half-ready behind.
        key = ac.cache_key(ARCHIVE_URL)
        self.assertFalse(os.path.exists(store._tar_path(key)))

    # -- locking ------------------------------------------------------------
    def test_dead_lock_is_stolen(self):
        store = self._store()
        key = ac.cache_key(ARCHIVE_URL)
        os.makedirs(store._dir(key), exist_ok=True)
        with open(store._lock_path(key), "w") as f:
            f.write("4194303")  # PID_MAX: nothing runs there
        tar_path, index = store.ensure_cached(ARCHIVE_URL)
        self.assertIn("RawData/PS/results.txt", index["members"])
        self.assertFalse(os.path.exists(store._lock_path(key)))

    def test_live_lock_times_out(self):
        store = self._store()
        store.lock_timeout = 0.2
        key = ac.cache_key(ARCHIVE_URL)
        os.makedirs(store._dir(key), exist_ok=True)
        with open(store._lock_path(key), "w") as f:
            f.write(str(os.getpid()))  # we are alive
        with self.assertRaises(ac.ArchiveCacheError) as ctx:
            store.ensure_cached(ARCHIVE_URL)
        self.assertEqual(ctx.exception.status, 503)

    # -- eviction and startup cleanup ----------------------------------------
    def test_ttl_eviction(self):
        store = self._store(DIFF_BROWSER_ARCHIVE_TTL="1")
        store.ensure_cached(ARCHIVE_URL)
        key = ac.cache_key(ARCHIVE_URL)
        # Age the atime past the (zero) TTL.
        with open(store._atime_path(key), "w") as f:
            f.write(str(time.time() - 10))
        store.ensure_cached(OTHER_ARCHIVE_URL)
        self.assertFalse(os.path.exists(store._dir(key)))

    def test_size_cap_evicts_oldest_first(self):
        store = self._store()
        store.ensure_cached(ARCHIVE_URL)
        # Make the first archive look old, the total budget tiny.
        key1 = ac.cache_key(ARCHIVE_URL)
        with open(store._atime_path(key1), "w") as f:
            f.write(str(time.time() - 1000))
        store.config.archive_cache_max = 1
        store.ensure_cached(OTHER_ARCHIVE_URL)
        self.assertFalse(os.path.exists(store._dir(key1)))
        self.assertTrue(
            os.path.exists(store._tar_path(ac.cache_key(OTHER_ARCHIVE_URL))))

    def test_startup_cleanup_removes_incomplete_builds(self):
        store = self._store()
        key = ac.cache_key(ARCHIVE_URL)
        d = store._dir(key)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "data.tar.part"), "wb") as f:
            f.write(b"partial")
        with open(store._lock_path(key), "w") as f:
            f.write("4194303")  # dead builder
        store.cleanup_startup()
        self.assertFalse(os.path.exists(d))
        # A ready entry with no lock survives.
        store.ensure_cached(OTHER_ARCHIVE_URL)
        store.cleanup_startup()
        self.assertTrue(
            os.path.exists(store._tar_path(ac.cache_key(OTHER_ARCHIVE_URL))))


if __name__ == "__main__":
    unittest.main()
