# -*- coding: utf-8 -*-
"""Optional diffoscope integration: rich comparison as a background job.

diffoscope (GPL-3.0+, invoked strictly as a subprocess: no code linkage)
compares files, archives and directories in depth and emits a
self-contained HTML report. This module runs it on a pair of tree files
and caches the report under the cache directory, keyed by the pair.

Runtime reality, measured on the deployment host with diffoscope 297:
plain logs compare in about a second and PNG plots in a few seconds, but
the worst case in our trees, two RawData.tar.xz archives (~4k members
each), runs for more than ten minutes. A synchronous request is not
viable; instead a detached job does the work, with the filesystem as the
coordination point across gunicorn workers:

    <cache>/diffoscope/<pair-hash>.html      finished report (atomic)
    <cache>/diffoscope/<pair-hash>.running   marker while a job is alive
    <cache>/diffoscope/<pair-hash>.log       job output for debugging

The endpoint serves the finished report, starts a job when none exists,
and answers with a polling page while one runs. Failures and timeouts
are written into the report slot as small error pages so polling always
terminates.
"""
import argparse
import glob
import hashlib
import html
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import quote, urlparse

from .content import EMBED_MAX_BYTES, sniff_is_text
from .fetch import TreeFetchError, fetch_content, parse_member_url

# Keep the cache bounded; each report is tens to hundreds of kilobytes.
MAX_CACHED_REPORTS = 200

_PAGE_TEMPLATE = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<title>diffoscope</title></head>"
    "<body style=\"font-family: sans-serif; margin: 2em;\">"
    "<h1>%s</h1><p>%s</p></body></html>")


def available(config):
    """True when the diffoscope binary is installed."""
    return shutil.which(config.diffoscope_path) is not None


# Same set the picker routes to the rich comparison automatically.
ARCHIVE_RE = re.compile(
    r'\.(tar(\.(gz|bz2|xz|zst))?|tgz|txz|zip|xz|rpm|iso|squashfs)$', re.IGNORECASE)


def is_archive_pair(url1, url2):
    """True when both inputs are archives or other containers."""
    return bool(ARCHIVE_RE.search(url1) and ARCHIVE_RE.search(url2))


def pair_hash(url1, url2):
    """Cache key for an ordered pair of URLs."""
    return hashlib.sha256((url1 + "\n" + url2).encode("utf-8")).hexdigest()


class DiffoscopeStore(object):
    """Filesystem layout and state machine for one deployment's cache."""

    def __init__(self, config):
        self.config = config
        self.dir = os.path.join(config.cache_dir, "diffoscope")

    def report_path(self, pair):
        return os.path.join(self.dir, pair + ".html")

    def marker_path(self, pair):
        return os.path.join(self.dir, pair + ".running")

    def log_path(self, pair):
        return os.path.join(self.dir, pair + ".log")

    def ensure_dir(self):
        os.makedirs(self.dir, exist_ok=True)

    def status(self, url1, url2):
        """('done', report_path), ('running', marker_age_seconds) or
        ('idle', None). Markers carry the job's PID: a marker whose
        process no longer exists (container restart, crash) is cleared
        so the next request restarts the comparison; markers without a
        readable PID fall back to an age heuristic."""
        pair = pair_hash(url1, url2)
        report = self.report_path(pair)
        if os.path.exists(report):
            return "done", report
        marker = self.marker_path(pair)
        if os.path.exists(marker):
            age = time.time() - os.path.getmtime(marker)
            pid = self._marker_pid(marker)
            if pid is not None:
                if age > 30 and not os.path.exists("/proc/%d" % pid):
                    try:
                        os.unlink(marker)
                    except OSError:
                        pass
                    return "idle", None
            elif age > 2 * (self.config.diffoscope_timeout + 60):
                try:
                    os.unlink(marker)
                except OSError:
                    pass
                return "idle", None
            return "running", age
        return "idle", None

    @staticmethod
    def _marker_pid(marker):
        try:
            with open(marker) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def start(self, url1, url2):
        """Start a detached job for the pair. True when this call created
        the marker (and spawned the job); False when a report already
        exists, a job is already running, or another worker won the
        marker race."""
        self.ensure_dir()
        pair = pair_hash(url1, url2)
        if os.path.exists(self.report_path(pair)):
            return False
        try:
            fd = os.open(self.marker_path(pair),
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
        except FileExistsError:
            return False
        # Re-exec the job entry point as a detached process; it re-reads
        # the same environment (and therefore the same configuration, CA
        # bundle included) as the app itself. Invoked via -c rather than
        # -m so runpy does not double-import the module.
        env = dict(os.environ)
        package_parent = os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = package_parent + os.pathsep + env.get("PYTHONPATH", "")
        log = open(self.log_path(pair), "wb")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys; from diff_browser import diffoscope; "
                 "diffoscope.main(sys.argv[1:])",
                 "--url1", url1, "--url2", url2],
                stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                start_new_session=True, env=env, cwd="/")
            # The PID lets status() detect dead jobs via /proc (PIDs do
            # not survive a container restart).
            with open(self.marker_path(pair), "w") as f:
                f.write(str(proc.pid))
        finally:
            log.close()
        return True

    def evict_old_reports(self):
        """Bound the cache: keep the newest MAX_CACHED_REPORTS reports."""
        reports = sorted(glob.glob(os.path.join(self.dir, "*.html")),
                         key=os.path.getmtime)
        for stale in reports[:-MAX_CACHED_REPORTS]:
            for path in (stale, stale[:-len(".html")] + ".log"):
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _write_page(path, title, message):
    with open(path, "w", encoding="utf-8") as f:
        f.write(_PAGE_TEMPLATE % (html.escape(title), html.escape(message)))


def _write_identical_page(path, input_path, url):
    """The identical-files notice, with the content embedded below it when
    it is text (capped; identical binaries and .gz members just get the
    notice plus a view link)."""
    try:
        with open(input_path, "rb") as f:
            data = f.read(EMBED_MAX_BYTES + 1)
    except OSError:
        data = b""
    embed = ""
    if data and sniff_is_text(data):
        truncated = len(data) > EMBED_MAX_BYTES
        if truncated:
            data = data[:EMBED_MAX_BYTES]
        text = html.escape(data.decode("utf-8", errors="replace"))
        embed = ('<pre style="background:#fff;border:1px solid #ddd;'
                 'border-radius:6px;padding:0.6em 0.9em;font-family:'
                 'monospace;font-size:0.78em;overflow:auto;max-height:75vh;'
                 'white-space:pre;margin:0.6em 0;">%s</pre>' % text)
        if truncated:
            embed += ('<p style="font-size:0.9em;color:#666;">Showing the '
                      'first %d bytes of the identical files.</p>'
                      % EMBED_MAX_BYTES)
    view_link = ('<p style="font-size:0.9em;"><a href="view?url=%s">Open '
                 'the file with content-type normalization</a> (.gz members '
                 'decompress there).</p>' % quote(url, safe=""))
    page = _PAGE_TEMPLATE % (
        "Diffoscope comparison",
        "The two files are identical; diffoscope found no differences.")
    page = page.replace("</p></body></html>",
                        "</p>" + embed + view_link + "</body></html>")
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)


def _input_name(url):
    """File name for a comparison input, sanitized; the diffoscope report
    header shows the paths it was given. Archive members are named after
    the member (a member URL's own path is just '.../member'), tree files
    after the URL basename. Used by BOTH the download and the comparison
    arguments so the paths always agree."""
    member = parse_member_url(url)
    if member is not None:
        raw = os.path.basename(member[1].split("?")[0])
    else:
        raw = os.path.basename(urlparse(url).path)
    name = "".join(c if c.isalnum() or c in "._-" else "_" for c in raw or "")
    return name[:120] or "file"


def _download(url, config, dest_dir):
    """Fetch one input file into dest_dir under its real name, enforcing
    the proxy byte cap. Handles tree URLs and archive-member URLs alike
    (fetch_content serves members from the archive cache), so rich
    comparison works on selected members; member URLs are named after the
    member, keeping the report header readable."""
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, _input_name(url))
    data = fetch_content(url, config, config.view_max_bytes)
    with open(dest, "wb") as f:
        f.write(data)
    return dest


def run_pair(url1, url2, config):
    """The job body: download both inputs, run diffoscope, publish the
    report atomically and clear the marker. Failures, timeouts and
    identical inputs become small notice pages so that polling always
    terminates."""
    store = DiffoscopeStore(config)
    pair = pair_hash(url1, url2)
    store.ensure_dir()
    report = store.report_path(pair)
    partial = report + ".part"
    # Inputs land in a per-pair scratch dir, split into a/ and b/ and
    # named after the real files; diffoscope runs with that dir as its
    # working directory and relative paths, so its report header shows
    # "a/<name> vs b/<name>" instead of internal cache paths.
    scratch = os.path.join(store.dir, "tmp", pair)
    try:
        _download(url1, config, os.path.join(scratch, "a"))
        _download(url2, config, os.path.join(scratch, "b"))
        rel1 = os.path.join("a", _input_name(url1))
        rel2 = os.path.join("b", _input_name(url2))
        cmd = [config.diffoscope_path, rel1, rel2, "--html", partial]
        if config.diffoscope_max_block_lines > 0:
            # diffoscope's default (1024 lines per diff block) elides
            # large blocks with a "Max diff block lines reached" notice;
            # deployments can raise it to show more of big diffs.
            cmd += ["--max-diff-block-lines",
                    str(config.diffoscope_max_block_lines),
                    "--max-page-diff-block-lines",
                    str(config.diffoscope_max_block_lines)]
        # Member exclusions: deployments can skip embedded snapshot
        # archives whose recursive comparison dominates the runtime (the
        # check happens at extraction time; excluded members do not
        # unpack and appear only in the file-list difference).
        for pattern in config.diffoscope_excludes:
            cmd += ["--exclude", pattern]
        if is_archive_pair(url1, url2):
            # Whole-archive comparisons need different economics than
            # single-file pairs, measured on real result trees
            # (RawData.tar.xz, ~3.2k members each): wide per-CPU logs
            # (mpstat on a 288-CPU machine) cost ~50 s per member in
            # character-level highlighting; capping the lines saved per
            # diff block brings that to ~1 s.
            cmd += ["--max-diff-block-lines-saved",
                    str(config.diffoscope_archive_saved_lines)]
        try:
            proc = subprocess.run(
                cmd, cwd=scratch, timeout=config.diffoscope_timeout,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            outcome = proc.returncode
            output = proc.stdout.decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            _write_page(partial, "Diffoscope comparison timed out",
                        "diffoscope timed out after %d seconds."
                        % config.diffoscope_timeout)
            outcome, output = 0, ""
        # diffoscope exits 0 for identical inputs, 1 for differences
        # found; anything else is a failure.
        if outcome not in (0, 1):
            _write_page(
                partial, "Diffoscope comparison failed",
                "diffoscope exited with status %d. Last output: %s"
                % (outcome, output.strip()[-500:] or "(none)"))
        if os.path.exists(partial) and os.path.getsize(partial) > 0:
            os.replace(partial, report)
        elif outcome == 0:
            # diffoscope writes no report when the inputs are identical;
            # the notice shows the (identical) content below the message.
            _write_identical_page(report, os.path.join(scratch, rel1), url1)
        else:
            _write_page(report, "Diffoscope comparison failed",
                        "diffoscope produced no report.")
        store.evict_old_reports()
    except TreeFetchError as e:
        _write_page(report, "Diffoscope comparison failed",
                    "Could not fetch the inputs: %s" % e)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        try:
            os.rmdir(os.path.join(store.dir, "tmp"))
        except OSError:
            pass
        try:
            os.unlink(partial)
        except OSError:
            pass
        try:
            os.unlink(store.marker_path(pair))
        except OSError:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run one diffoscope comparison as a background job.")
    parser.add_argument("--url1", required=True)
    parser.add_argument("--url2", required=True)
    args = parser.parse_args(argv)
    from .config import Config
    run_pair(args.url1, args.url2, Config())


if __name__ == "__main__":
    main()
