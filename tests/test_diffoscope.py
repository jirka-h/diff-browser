# -*- coding: utf-8 -*-
"""Unit tests for the diffoscope integration: store state machine, the
job body (with stub diffoscope binaries), and the /diffoscope endpoint.

Run with either:
    python3 -m unittest discover -s tests
    pytest
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_app import TREE, AppTestBase, make_config  # noqa: E402

import diff_browser
from diff_browser import diffoscope as ds

U1 = TREE + "a/one.log"
U2 = TREE + "b/two.log"


def _write_script(path, body):
    with open(path, "w") as f:
        f.write(body)
    os.chmod(path, 0o755)
    return path


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name)
        self.store = ds.DiffoscopeStore(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_transitions(self):
        self.assertEqual(self.store.status(U1, U2), ("idle", None))
        self.store.ensure_dir()
        pair = ds.pair_hash(U1, U2)
        marker = self.store.marker_path(pair)
        # A live PID (ours): running.
        with open(marker, "w") as f:
            f.write(str(os.getpid()))
        state, info = self.store.status(U1, U2)
        self.assertEqual(state, "running")
        self.assertLess(info, 60)
        with open(self.store.report_path(pair), "w") as f:
            f.write("<html>report</html>")
        state, info = self.store.status(U1, U2)
        self.assertEqual(state, "done")
        self.assertEqual(info, self.store.report_path(pair))

    def test_dead_pid_marker_is_cleared(self):
        # A marker whose process no longer exists (container restart,
        # crash) must be cleared, not waited out.
        self.store.ensure_dir()
        pair = ds.pair_hash(U1, U2)
        marker = self.store.marker_path(pair)
        dead_pid = 4194303  # PID_MAX; nothing runs there.
        with open(marker, "w") as f:
            f.write(str(dead_pid))
        old = time.time() - 120
        os.utime(marker, (old, old))
        self.assertEqual(self.store.status(U1, U2), ("idle", None))
        self.assertFalse(os.path.exists(marker))

    def test_stale_marker_without_pid_is_cleared(self):
        self.store.ensure_dir()
        pair = ds.pair_hash(U1, U2)
        marker = self.store.marker_path(pair)
        with open(marker, "w") as f:
            f.write("")
        # Older than twice the timeout window: a dead job.
        old = time.time() - 2 * (self.cfg.diffoscope_timeout + 120)
        os.utime(marker, (old, old))
        self.assertEqual(self.store.status(U1, U2), ("idle", None))
        self.assertFalse(os.path.exists(marker))

    def test_start_wins_marker_race_only_once(self):
        self.store.ensure_dir()
        spawned = []
        import subprocess as subprocess_mod
        import types

        def fake_popen(*args, **kwargs):
            spawned.append(args[0])
            return types.SimpleNamespace(pid=4194303)

        real_popen = subprocess_mod.Popen
        subprocess_mod.Popen = fake_popen
        try:
            self.assertTrue(self.store.start(U1, U2))
            self.assertEqual(len(spawned), 1)
            # Second call loses the marker race: no exception, no new job.
            self.assertFalse(self.store.start(U1, U2))
            self.assertEqual(len(spawned), 1)
            # The marker records the spawned PID.
            with open(self.store.marker_path(ds.pair_hash(U1, U2))) as f:
                self.assertEqual(f.read(), "4194303")
            # The recorded pid is dead: status recovers to idle.
            marker = self.store.marker_path(ds.pair_hash(U1, U2))
            old = time.time() - 120
            os.utime(marker, (old, old))
            self.assertEqual(self.store.status(U1, U2), ("idle", None))
        finally:
            subprocess_mod.Popen = real_popen

    def test_available(self):
        self.assertFalse(ds.available(
            make_config(DIFF_BROWSER_DIFFOSCOPE_PATH="/nonexistent/tool")))
        self.assertTrue(ds.available(
            make_config(DIFF_BROWSER_DIFFOSCOPE_PATH="/bin/sh")))


class RunPairTest(AppTestBase):
    def setUp(self):
        super(RunPairTest, self).setUp()
        self.tmp = tempfile.TemporaryDirectory()
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir)
        self.ok_stub = _write_script(
            os.path.join(bin_dir, "ds-ok"),
            "#!/bin/sh\nprintf '<html>diffoscope report</html>' > \"$4\"\nexit 1\n")
        self.fail_stub = _write_script(
            os.path.join(bin_dir, "ds-fail"),
            "#!/bin/sh\necho boom\nexit 3\n")
        self.slow_stub = _write_script(
            os.path.join(bin_dir, "ds-slow"), "#!/bin/sh\nsleep 30\n")
        self.identical_stub = _write_script(
            os.path.join(bin_dir, "ds-identical"), "#!/bin/sh\nexit 0\n")
        self.args_stub = _write_script(
            os.path.join(bin_dir, "ds-args"),
            "#!/bin/sh\nprintf '<html>ARGS: %s</html>' \"$*\" > \"$4\"\nexit 1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _config(self, path, timeout=60):
        return make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name,
                           DIFF_BROWSER_DIFFOSCOPE_PATH=path,
                           DIFF_BROWSER_DIFFOSCOPE_TIMEOUT=str(timeout))

    def _register_inputs(self):
        self.adapter.register(U1, b"one\n", content_type="text/plain")
        self.adapter.register(U2, b"two\n", content_type="text/plain")

    def test_success_writes_report_and_cleans_up(self):
        self._register_inputs()
        cfg = self._config(self.ok_stub)
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        report = store.report_path(ds.pair_hash(U1, U2))
        with open(report) as f:
            self.assertIn("diffoscope report", f.read())
        # No marker, no partial, no downloaded inputs left behind; only
        # the finished report remains (the .log file belongs to detached
        # jobs started via store.start(), not to direct run_pair calls).
        self.assertEqual(os.listdir(store.dir),
                         [ds.pair_hash(U1, U2) + ".html"])
        state, _ = store.status(U1, U2)
        self.assertEqual(state, "done")

    def test_failure_becomes_error_report(self):
        self._register_inputs()
        cfg = self._config(self.fail_stub)
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            content = f.read()
        self.assertIn("comparison failed", content)
        self.assertIn("boom", content)
        self.assertEqual(store.status(U1, U2)[0], "done")

    def test_timeout_becomes_error_report(self):
        self._register_inputs()
        cfg = self._config(self.slow_stub, timeout=1)
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            self.assertIn("timed out", f.read())

    def test_fetch_error_becomes_error_report(self):
        # U2 not registered: the fetch fails inside the job.
        self.adapter.register(U1, b"one\n", content_type="text/plain")
        cfg = self._config(self.ok_stub)
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            self.assertIn("Could not fetch", f.read())

    def test_identical_inputs_get_friendly_notice(self):
        # diffoscope writes no report for identical inputs (exit 0, no
        # output file); the job must say so instead of reporting failure.
        self._register_inputs()
        cfg = self._config(self.identical_stub)
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            content = f.read()
        self.assertIn("identical", content)
        self.assertNotIn("failed", content)
        self.assertEqual(store.status(U1, U2)[0], "done")
        # The identical content is embedded below the notice, with a
        # link to the normalized view.
        self.assertIn("<pre", content)
        self.assertIn("one", content)  # the registered U1 body
        self.assertIn("view?url=", content)

    def test_max_block_lines_flags_are_passed(self):
        # The report-cap knob must reach the diffoscope command line.
        self._register_inputs()
        cfg = self._config(self.args_stub)
        cfg.diffoscope_max_block_lines = 500
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            content = f.read()
        self.assertIn("--max-diff-block-lines 500", content)
        self.assertIn("--max-page-diff-block-lines 500", content)

    def test_archive_pairs_get_depth_and_saved_lines_flags(self):
        # Whole-archive comparisons cap container recursion and saved
        # diff lines; single-file pairs must not be affected.
        for url in (TREE + "a/RawData.tar.xz", TREE + "b/RawData.tar.xz"):
            self.adapter.register(url, b"archive bytes",
                                  content_type="application/x-xz")
        cfg = self._config(self.args_stub)
        cfg.diffoscope_archive_saved_lines = 20
        ds.run_pair(TREE + "a/RawData.tar.xz", TREE + "b/RawData.tar.xz", cfg)
        store = ds.DiffoscopeStore(cfg)
        pair = ds.pair_hash(TREE + "a/RawData.tar.xz", TREE + "b/RawData.tar.xz")
        with open(store.report_path(pair)) as f:
            content = f.read()
        self.assertIn("--max-diff-block-lines-saved 20", content)
        # Single-file pair: no archive flags.
        self._register_inputs()
        ds.run_pair(U1, U2, cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            content = f.read()
        self.assertNotIn("--max-diff-block-lines-saved", content)

    def test_exclude_patterns_are_passed(self):
        # The exclusion knob must reach the diffoscope command line.
        self._register_inputs()
        cfg = self._config(self.args_stub)
        cfg.diffoscope_excludes = ["RawData/Config/sys/devices.tar.xz",
                                   "RawData/Config/topology-archive.tar.bz2"]
        ds.run_pair(U1, U2, cfg)
        store = ds.DiffoscopeStore(cfg)
        with open(store.report_path(ds.pair_hash(U1, U2))) as f:
            content = f.read()
        self.assertIn("--exclude RawData/Config/sys/devices.tar.xz", content)
        self.assertIn("--exclude RawData/Config/topology-archive.tar.bz2", content)


class DiffoscopeRouteTest(AppTestBase):
    def setUp(self):
        super(DiffoscopeRouteTest, self).setUp()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _app(self, path="/nonexistent/diffoscope", **extra):
        cfg = make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name,
                          DIFF_BROWSER_DIFFOSCOPE_PATH=path, **extra)
        return diff_browser.create_app(cfg)

    def test_unavailable_is_503(self):
        resp = self._app().test_client().get(
            "/diffoscope?url1=" + U1 + "&url2=" + U2)
        self.assertEqual(resp.status_code, 503)
        self.assertIn(b"not available", resp.data)

    def test_missing_params_and_outside_tree(self):
        client = self._app().test_client()
        resp = client.get("/diffoscope?url1=" + U1)
        self.assertEqual(resp.status_code, 400)
        resp = client.get("/diffoscope?url1=" + U1 + "&url2=https://evil.example.com/x")
        self.assertEqual(resp.status_code, 400)

    def test_running_answers_waiting_page(self):
        # A pre-existing marker: the endpoint must not spawn another job.
        cfg = make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name,
                          DIFF_BROWSER_DIFFOSCOPE_PATH="/bin/sh")
        store = ds.DiffoscopeStore(cfg)
        store.ensure_dir()
        with open(store.marker_path(ds.pair_hash(U1, U2)), "w") as f:
            f.write("")
        app = diff_browser.create_app(cfg)
        resp = app.test_client().get("/diffoscope?url1=" + U1 + "&url2=" + U2)
        self.assertEqual(resp.status_code, 202)
        self.assertIn(b"refresh", resp.data)
        self.assertIn(b"running in the background", resp.data)

    def test_done_serves_report_with_sandbox(self):
        cfg = make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name,
                          DIFF_BROWSER_DIFFOSCOPE_PATH="/bin/sh")
        store = ds.DiffoscopeStore(cfg)
        store.ensure_dir()
        report = store.report_path(ds.pair_hash(U1, U2))
        with open(report, "w") as f:
            f.write("<html>cached report</html>")
        app = diff_browser.create_app(cfg)
        resp = app.test_client().get("/diffoscope?url1=" + U1 + "&url2=" + U2)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"cached report", resp.data)
        self.assertEqual(resp.headers["Content-Security-Policy"], "sandbox")
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")

    def test_done_linkifies_header_names_and_title(self):
        cfg = make_config(DIFF_BROWSER_CACHE_DIR=self.tmp.name,
                          DIFF_BROWSER_DIFFOSCOPE_PATH="/bin/sh")
        store = ds.DiffoscopeStore(cfg)
        store.ensure_dir()
        report = store.report_path(ds.pair_hash(U1, U2))
        with open(report, "w") as f:
            f.write(
                "<html><head><title>/usr/bin/diffoscope a/one.log b/two.log"
                " --html /var/cache/x.part</title></head><body>"
                '<div><span class="diffsize">1.0 B</span></div>'
                '<div><span class="source">a/one.log</span> vs.</div>'
                '<div><span class="source">b/two.log</span></div>'
                '<div><span class="source">a/one.log/members/x</span></div>'
                "</body></html>")
        app = diff_browser.create_app(cfg)
        resp = app.test_client().get("/diffoscope?url1=" + U1 + "&url2=" + U2)
        body = resp.data.decode()
        # Header names become links to the real tree URLs.
        self.assertIn('<span class="source"><a href="%s">a/one.log</a></span>' % U1, body)
        self.assertIn('<span class="source"><a href="%s">b/two.log</a></span>' % U2, body)
        # Nested member paths are left alone.
        self.assertIn('<span class="source">a/one.log/members/x</span>', body)
        # The title no longer leaks the internal command line.
        self.assertIn("<title>a/one.log vs. b/two.log - diffoscope</title>", body)
        self.assertNotIn("/usr/bin/diffoscope", body)


if __name__ == "__main__":
    unittest.main()
