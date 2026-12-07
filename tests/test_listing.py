# -*- coding: utf-8 -*-
"""Unit tests for the mod_autoindex listing scraper.

Run with either:
    python3 -m unittest discover -s tests
    pytest

The HTML fixtures are real listings captured from a results tree and
sanitized (machine names and internal build identifiers replaced):
  autoindex_flat.html    a results directory: files with sizes/mtimes plus
                         subdirectories (size '-')
  autoindex_rundirs.html a run-directory listing whose entry names contain
                         ':' (HH:MM:SS timestamps), which Apache prefixes
                         with './' in hrefs
Synthetic cases below cover the remaining parser branches: Apache's
default 'DD-Mon-YYYY' date format, 'IndexOptions IconsAreLinks' rows, and
table-less listings that must fall back to a plain anchor walk without
metadata.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from diff_browser import listing

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
BASE_URL = "https://tree.example.com/results/"


def _load(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


class NormalizeSubpathTest(unittest.TestCase):
    def test_canonical_forms(self):
        self.assertEqual(listing.normalize_subpath(""), "")
        self.assertEqual(listing.normalize_subpath("/"), "")
        self.assertEqual(listing.normalize_subpath("/a/b/"), "/a/b/")
        self.assertEqual(listing.normalize_subpath("a//b/"), "/a/b/")

    def test_dot_segments_and_double_slashes(self):
        # The './' prefix Apache puts on ':'-containing names must vanish.
        self.assertEqual(listing.normalize_subpath("/host/./name:12/"), "/host/name:12/")
        self.assertEqual(listing.normalize_subpath("/host/././name/"), "/host/name/")

    def test_dotdot_resolves_against_root(self):
        self.assertEqual(listing.normalize_subpath("/a/b/../../c/"), "/c/")
        self.assertEqual(listing.normalize_subpath("../../"), "")


class ParseSizeTest(unittest.TestCase):
    def test_plain_bytes(self):
        self.assertEqual(listing.parse_size("16"), 16)
        self.assertEqual(listing.parse_size("130"), 130)

    def test_suffixed(self):
        self.assertEqual(listing.parse_size("3.0K"), 3072)
        self.assertEqual(listing.parse_size("232K"), 232 * 1024)
        self.assertEqual(listing.parse_size("1.2M"), int(1.2 * 1024 * 1024))
        self.assertEqual(listing.parse_size("2G"), 2 * 1024 ** 3)
        self.assertEqual(listing.parse_size("8.5k"), int(8.5 * 1024))

    def test_absent_or_garbage(self):
        for value in (None, "", "-", "dir", "1.2X", "K"):
            self.assertIsNone(listing.parse_size(value))


class ParseMtimeTest(unittest.TestCase):
    def test_iso_style(self):
        self.assertEqual(listing.parse_mtime("2026-10-19 18:42"), "2026-10-19T18:42")

    def test_apache_default_style(self):
        self.assertEqual(listing.parse_mtime("19-Oct-2026 12:40"), "2026-10-19T12:40")
        self.assertEqual(listing.parse_mtime("05-Jan-2026 09:05"), "2026-01-05T09:05")

    def test_seconds_are_kept_when_present(self):
        # mod_autoindex emits minute precision, but other listing sources
        # may carry seconds; the parser must not drop them.
        self.assertEqual(listing.parse_mtime("2026-10-19 18:42:26"), "2026-10-19T18:42:26")
        self.assertEqual(listing.parse_mtime("19-Oct-2026 12:40:05"), "2026-10-19T12:40:05")

    def test_absent_or_garbage(self):
        for value in (None, "", "&nbsp;", "tomorrow", "2026-13-45 99:99",
                      "19-Foo-2026 12:40", "2026-10-19"):
            self.assertIsNone(listing.parse_mtime(value))


class ParseAutoindexTest(unittest.TestCase):
    def test_flat_listing_metadata(self):
        entries = listing.parse_autoindex(_load("autoindex_flat.html"), "/sched/x/", BASE_URL)
        by_name = {e["name"]: e for e in entries}
        self.assertIn("summary.txt", by_name)

        e = by_name["summary.txt"]
        self.assertFalse(e["is_dir"])
        self.assertEqual(e["size_human"], "3.0K")
        self.assertEqual(e["size_bytes"], 3072)
        self.assertEqual(e["mtime"], "2026-10-19T18:42")
        self.assertEqual(e["full_url"], BASE_URL + "sched/x/summary.txt")
        self.assertEqual(e["path"], "/sched/x/summary.txt")

        # Plain byte counts (' 16 ') parse and keep their raw display form.
        e = by_name["vm_qemu_map.txt"]
        self.assertEqual(e["size_bytes"], 16)
        self.assertEqual(e["size_human"], "16")

        # Directories: no size, but mtime is present.
        d = by_name["vm_0"]
        self.assertTrue(d["is_dir"])
        self.assertIsNone(d["size_bytes"])
        self.assertIsNone(d["size_human"])
        self.assertEqual(d["mtime"], "2026-10-19T18:41")

        # Header sort links, the parent directory and the hr rows are not
        # entries.
        names = set(by_name)
        self.assertNotIn("Parent Directory", names)
        self.assertNotIn("Name", names)
        self.assertNotIn("Last modified", names)

    def test_colon_names_keep_canonical_paths(self):
        # Run-directory names carry HH:MM:SS and get './'-prefixed hrefs;
        # normalize_subpath must strip those back to canonical paths.
        subpath = "/sched/results/Other/2026-Jan-01-Example_suite/host.example.com/"
        entries = listing.parse_autoindex(_load("autoindex_rundirs.html"), subpath, BASE_URL)
        self.assertTrue(entries)
        name = "7.4.0-rc1+_2026-11-04_11:23:13_2_num_vms_4_vcpus_NUM_VMS_2"
        by_name = {e["name"]: e for e in entries}
        self.assertIn(name, by_name)
        e = by_name[name]
        self.assertTrue(e["is_dir"])
        self.assertEqual(e["path"], subpath + name + "/")
        expected_url = (BASE_URL + "sched/results/Other/"
                        + "2026-Jan-01-Example_suite/host.example.com/" + name + "/")
        self.assertEqual(e["full_url"], expected_url)
        self.assertEqual(e["mtime"], "2026-11-04T17:25")
        self.assertIsNone(e["size_bytes"])

    def test_icons_are_links_rows(self):
        # 'IndexOptions IconsAreLinks' wraps the row icon in a nameless <a>
        # with the entry's href; the named anchor follows in the next cell
        # and metadata must be read relative to that cell, not the icon's.
        html = (
            "<html><body><table>"
            "<tr><th><a href='?C=N;O=A'>Name</a></th>"
            "<th><a href='?C=M;O=A'>Last modified</a></th></tr>"
            "<tr><td><a href='b.txt'><img src='/icons/text.gif' alt='[TXT]'></a></td>"
            "<td><a href='b.txt'>b.txt</a></td>"
            "<td align='right'>2026-10-19 18:42</td>"
            "<td align='right'>4.4K</td></tr>"
            "</table></body></html>")
        entries = listing.parse_autoindex(html, "/x/", BASE_URL)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["name"], "b.txt")
        self.assertFalse(e["is_dir"])
        self.assertEqual(e["size_bytes"], int(4.4 * 1024))
        self.assertEqual(e["size_human"], "4.4K")
        self.assertEqual(e["mtime"], "2026-10-19T18:42")

    def test_tableless_listing_falls_back_without_metadata(self):
        html = ("<html><body><pre>"
                "<a href='a.log'>a.log</a>\n"
                "<a href='dir/'>dir/</a>\n"
                "<a href='../'>Parent Directory</a>\n"
                "</pre></body></html>")
        entries = listing.parse_autoindex(html, "/x/", BASE_URL)
        self.assertEqual([e["name"] for e in entries], ["a.log", "dir"])
        self.assertTrue(entries[1]["is_dir"])
        for e in entries:
            self.assertIsNone(e["mtime"])
            self.assertIsNone(e["size_bytes"])
            self.assertIsNone(e["size_human"])

    def test_empty_directory_yields_no_entries(self):
        html = ("<html><body><table>"
                "<tr><th><a href='?C=N;O=A'>Name</a></th></tr>"
                "<tr><td><a href='/up/'>Parent Directory</a></td></tr>"
                "</table></body></html>")
        self.assertEqual(listing.parse_autoindex(html, "/x/", BASE_URL), [])


if __name__ == "__main__":
    unittest.main()
