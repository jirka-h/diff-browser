# -*- coding: utf-8 -*-
"""Environment-driven configuration for the Diff Browser.

Every deployment-specific value (results-tree URL, optional shortener,
optional external diff service, diffoscope knobs, cache location, caps)
lives here and is set via environment variables, optionally loaded from a
`.env` file next to the deployment. Nothing deployment-specific is
hardcoded anywhere else in the package.

A minimal deployment only needs::

    DIFF_BROWSER_TREE_URL=https://example.com/results/

The shortener, external diff service and diffoscope integrations are all
optional: when their settings are unset the corresponding UI actions are
hidden or fall back to the built-in behavior.
"""
import os
import tempfile


def _load_dotenv(path=None):
    """Minimal .env loader: KEY=VALUE lines, '#' comments, no quoting magic.

    Existing environment variables win (a real env var overrides .env), so
    container deployments can keep a .env for defaults and override per
    instance. Deliberately not python-dotenv: the format actually used is
    three lines of behavior, and one less dependency is worth it.
    """
    if path is None:
        path = os.path.join(os.getcwd(), ".env")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if value[:1] == value[-1:] and value[:1] in ("'", '"'):
                value = value[1:-1]
            os.environ.setdefault(key, value)


def _bool(value, default=False):
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Config(object):
    """Snapshot of the environment, read once at app creation."""

    def __init__(self, env=None):
        if env is None:
            _load_dotenv()
            env = os.environ
        # The HTTP-served results tree to browse: an Apache mod_autoindex
        # style server (see contrib/apache-results-tree.conf.example).
        # Required; /list returns a clear error until it is set.
        self.tree_url = (env.get("DIFF_BROWSER_TREE_URL") or "").rstrip("/") + "/"

        # Compare backend: "builtin" (difflib side-by-side, no external
        # services), "external" (hand url1/url2 to a diff web service),
        # "diffoscope" (rich comparison via the diffoscope binary; wired up
        # by the diffoscope integration, optional at runtime).
        self.diff_backend = env.get("DIFF_BROWSER_DIFF_BACKEND") or "builtin"
        if self.diff_backend not in ("builtin", "external", "diffoscope"):
            self.diff_backend = "builtin"
        self.external_diff_url = (env.get("DIFF_BROWSER_EXTERNAL_DIFF_URL") or "").strip()

        # Optional URL shortener ("POST url=<value>" form API). When unset,
        # the short-link buttons are hidden and /shorten answers 503.
        self.shortener_url = (env.get("DIFF_BROWSER_SHORTENER_URL") or "").strip()

        # diffoscope integration knobs (used by the diffoscope backend).
        # The timeout bounds one background job; measured on the reference
        # deployment, two RawData.tar.xz archives (~4k members each) take
        # well over twenty minutes, so the default must accommodate that
        # (jobs run detached; long timeouts do not block any request).
        self.diffoscope_path = env.get("DIFF_BROWSER_DIFFOSCOPE_PATH") or "diffoscope"
        self.diffoscope_timeout = _int(env.get("DIFF_BROWSER_DIFFOSCOPE_TIMEOUT"), 1800)
        # Lines shown per diff block in reports. 0 keeps diffoscope's own
        # default (1024), which elides large blocks with a "Max diff block
        # lines reached" notice; raise it to show more of big diffs. The
        # 40 MB report ceiling still bounds pathological input.
        self.diffoscope_max_block_lines = _int(
            env.get("DIFF_BROWSER_DIFFOSCOPE_MAX_BLOCK_LINES"), 0)
        # Lines saved per diff block when comparing two whole archives
        # (passed as --max-diff-block-lines-saved). Measured on real
        # result trees: wide per-CPU logs inside RawData.tar.xz cost ~50 s
        # per member in character-level highlighting at the default; 20
        # saved lines brings that to ~1 s. Single-file pairs are
        # unaffected and keep the full detail.
        self.diffoscope_archive_saved_lines = _int(
            env.get("DIFF_BROWSER_DIFFOSCOPE_ARCHIVE_SAVED_LINES"), 20)
        # Glob patterns of archive members to exclude from diffoscope
        # comparisons, comma-separated. Result trees embed huge sysfs
        # snapshot archives (e.g. RawData/Config/sys/devices.tar.xz with
        # ~65k members) whose recursive comparison dominates the runtime;
        # excluding them cuts archive pairs to minutes. Excluded members
        # are still listed in the report's file-list difference.
        self.diffoscope_excludes = [
            p.strip() for p in (env.get("DIFF_BROWSER_DIFFOSCOPE_EXCLUDE") or "").split(",")
            if p.strip()]

        # Server-side cache for derived content (diffoscope reports,
        # archive indexes). Defaults to a per-instance directory under the
        # system temp directory.
        self.cache_dir = env.get("DIFF_BROWSER_CACHE_DIR") or os.path.join(
            tempfile.gettempdir(), "diff-browser-cache")

        # In-archive browsing (RawData.tar.xz): the archive cache keeps the
        # decompressed plain tar and serves members by seek. Caps follow
        # the observed trees: RawData.tar.xz up to 13.7 MB compressed /
        # ~109 MB uncompressed / ~4.3k members; the nested sysfs snapshot
        # archives inside it (devices.tar.xz, topology-archive.tar.bz2)
        # carry 62-65k members, so the member-count guard sits above that.
        self.archive_max_uncompressed = _int(
            env.get("DIFF_BROWSER_ARCHIVE_MAX_UNCOMPRESSED"), 2 * 1024 ** 3)
        # Cap on the downloaded (possibly transfer-decoded) archive body.
        # Distinct from the /view proxy cap: a server with 'AddEncoding
        # gzip .gz' delivers a .tar.gz already decoded, so the body can
        # legitimately be the full plain tar (observed: web.tar.gz, 29 MB
        # compressed / 153 MB decoded). Buffering is in memory, so keep it
        # well under the uncompressed budget.
        self.archive_max_download = _int(
            env.get("DIFF_BROWSER_ARCHIVE_MAX_DOWNLOAD"), 512 * 1024 ** 2)
        self.archive_max_members = _int(
            env.get("DIFF_BROWSER_ARCHIVE_MAX_MEMBERS"), 100000)
        self.archive_ttl = _int(env.get("DIFF_BROWSER_ARCHIVE_TTL"),
                                7 * 24 * 3600)
        self.archive_cache_max = _int(
            env.get("DIFF_BROWSER_ARCHIVE_CACHE_MAX"), 10 * 1024 ** 3)

        # /view content-normalization proxy (text/plain forcing, .gz
        # decompression). When off, double-click opens raw tree URLs and
        # /view redirects to the requested URL.
        self.view_proxy_enabled = _bool(env.get("DIFF_BROWSER_VIEW_PROXY"), True)
        # Deployment-specific extra extensions served as plain text
        # (comma-separated), merged into the built-in set. Browsers render
        # XML natively (application/xml), so .xml is not text/plain.
        self.extra_text_extensions = {
            "." + p.strip().lstrip(".").lower()
            for p in (env.get("DIFF_BROWSER_EXTRA_TEXT_EXTENSIONS") or "").split(",")
            if p.strip()}

        # Fetch guard rails: timeout for tree requests, and byte/line caps.
        # Files larger than the proxy cap are never proxied (the client is
        # redirected to the raw URL); diffs larger than the diff caps get
        # a "files differ" fallback page instead of a rendered table.
        self.fetch_timeout = _int(env.get("DIFF_BROWSER_FETCH_TIMEOUT"), 10)
        self.view_max_bytes = _int(env.get("DIFF_BROWSER_VIEW_MAX_BYTES"), 50 * 1024 * 1024)
        self.diff_max_bytes = _int(env.get("DIFF_BROWSER_DIFF_MAX_BYTES"), 5 * 1024 * 1024)
        self.diff_max_lines = _int(env.get("DIFF_BROWSER_DIFF_MAX_LINES"), 10000)

    @property
    def shortener_enabled(self):
        return bool(self.shortener_url)

    @property
    def tree_configured(self):
        return bool(self.tree_url.strip("/"))
