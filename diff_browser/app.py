# -*- coding: utf-8 -*-
"""Flask application: routes and wiring.

The Diff Browser is a thin, stateless orchestration layer over an
HTTP-served results tree (an Apache mod_autoindex style server; see
contrib/apache-results-tree.conf.example). The tree stays the data plane:
raw files, images and directory indexes keep their permanent public URLs
there, while this app serves only derived views -- listings scraped into
JSON, text diffs, normalized file views and image comparisons.

Routes:

  /                two-panel picker
  /list            one directory listing scraped from the tree
  /diff            built-in side-by-side text diff of two tree files
  /view            content-normalization proxy (text/plain forcing, .gz
                   decompression) for files on the tree
  /image-compare   side-by-side / overlay image comparison
  /shorten         optional URL shortener bridge
  /health          liveness and configuration probe
"""
import gzip
import html
import io
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import requests
from flask import (
    Blueprint,
    Flask,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
)

from . import archive_cache as archive_cache_mod
from . import diffoscope as diffoscope_mod
from . import shortener as shortener_mod
from .config import Config
from .content import EMBED_MAX_BYTES
from .content import sniff_is_text as _sniff_is_text
from .diffing import make_side_by_side
from .fetch import (
    TreeFetchError,
    archive_source_allowed,
    fetch_content,
    fetch_content_text,
    fetch_tree_response,
    is_under_tree,
    parse_member_url,
)
from .listing import normalize_subpath, parse_autoindex

views = Blueprint("views", __name__)

# Extensions served as plain text by /view: the content-type rules the
# reference deployment relies on, made generic (see
# contrib/apache-results-tree.conf.example).
TEXT_EXTENSIONS = {
    ".log", ".txt", ".text", ".list", ".out", ".output", ".csv", ".tsv",
    ".conf", ".config", ".cfg", ".ini", ".json", ".md", ".markdown",
    ".diff", ".patch", ".report", ".summary", ".yaml", ".yml", ".toml",
    ".topo", ".ascii", ".stp",
}
# Browsers render XML natively (collapsible tree view); the application/
# xml type keeps that instead of flattening it to text/plain.
XML_EXTENSIONS = {".xml"}
IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp",
    ".svg": "image/svg+xml", ".ico": "image/x-icon",
}
HTML_EXTENSIONS = {".html", ".htm"}


def _config():
    return current_app.config["DIFF_BROWSER"]


def _clamped_int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _basename(url):
    return (urlparse(url).path or "/").rsplit("/", 1)[-1] or url


@views.route("/")
def index():
    cfg = _config()
    return render_template("picker.html", bootstrap={
        "initialBasePath": normalize_subpath(request.args.get("base", "")),
        "initialTargetPath": normalize_subpath(request.args.get("target", "")),
        "baseUrl": cfg.tree_url,
        "diffBackend": cfg.diff_backend,
        "externalDiffUrl": cfg.external_diff_url,
        "shortenerEnabled": cfg.shortener_enabled,
        "viewProxyEnabled": cfg.view_proxy_enabled,
        "diffoscopeAvailable": diffoscope_mod.available(cfg),
    })


def _human_size(n):
    """Apache-style human size for member listings ('16', '3.0K')."""
    if n is None:
        return None
    for unit, threshold in (("", 1024), ("K", 1024 ** 2), ("M", 1024 ** 3),
                            ("G", 1024 ** 4)):
        if n < threshold:
            return "%d" % n if unit == "" else "%.1f%s" % (n / (threshold / 1024), unit)
    return "%.1fT" % (n / (1024 ** 4))




def _decide_content_type(name, data, cfg):
    """(content_type, inline) for a file the app serves itself (member or
    /view-normalized tree file). Known extensions map directly; unknown
    extensions (the sysfs snapshot case) fall back to content sniffing so
    small text files without extensions render instead of downloading."""
    root, ext = os.path.splitext(name.split("?")[0])
    ext = ext.lower()
    text_set = TEXT_EXTENSIONS | cfg.extra_text_extensions
    if ext in text_set:
        return "text/plain; charset=utf-8", True
    if ext in XML_EXTENSIONS:
        return "application/xml; charset=utf-8", True
    if ext in IMAGE_TYPES:
        return IMAGE_TYPES[ext], True
    if ext in HTML_EXTENSIONS:
        return "text/html; charset=utf-8", True
    if _sniff_is_text(data or b""):
        return "text/plain; charset=utf-8", True
    return "application/octet-stream", False


def _member_entry(cfg, archive_subpath, archive_url, member_dir, entry):
    """/list JSON entry for one archive member, in the same shape as
    tree entries (so every frontend feature works unchanged). Member
    files carry a relative app URL ('member?...') the frontend prefixes
    with the app base; copy/shortlink buttons are disabled for them."""
    name = entry["name"]
    path = archive_subpath + "!" + member_dir + name
    is_dir = entry["type"] == archive_cache_mod.TYPE_DIR
    item = {
        "name": name,
        "path": path + ("/" if is_dir else ""),
        "is_dir": is_dir,
        "full_url": None,
        "size_bytes": None if is_dir else entry["size"],
        "size_human": None if is_dir else _human_size(entry["size"]),
        # UTC, deterministic across hosts (tar mtimes are epoch-based;
        # the tree's own listings render in the server's zone).
        "mtime": (datetime.fromtimestamp(
            entry["mtime"], tz=timezone.utc).replace(tzinfo=None).isoformat(
            timespec="minutes") if entry["mtime"] else None),
    }
    if entry["type"] == archive_cache_mod.TYPE_FILE:
        item["full_url"] = "member?archive=%s&path=%s" % (
            quote(archive_url, safe=""),
            quote(archive_cache_mod.normalized_member_name(
                member_dir + name), safe=""))
    else:
        item["symlink"] = entry["type"] == archive_cache_mod.TYPE_LINK
    return item


MAX_ARCHIVE_NESTING = 5


def _archive_source_url(cfg, archive_subpath):
    """Source URL of the innermost archive in a '!'-chain: the tree URL
    for the outer archive, a member URL (served from the enclosing
    archive's cache) for each nested level."""
    head, _, chain = archive_subpath.partition("!")
    url = cfg.tree_url + head.lstrip("/")
    # filter(None, ...): a chain-less path yields partition's empty string,
    # and "".split("!") is [""] -- one bogus nesting level.
    for member_path in filter(None, chain.split("!")):
        # Leading slash: a path-absolute member URL, valid input for
        # fetch_content and the /member endpoint alike.
        url = "/member?archive=%s&path=%s" % (
            quote(url, safe=""),
            quote(archive_cache_mod.normalized_member_name(member_path),
                  safe=""))
    return url


def _list_archive_dir(cfg, subpath):
    """List a directory inside an archive for /list. The subpath crosses
    into archives at each '!': /sched/.../RawData.tar.xz!/PS lists the
    outer archive; .../RawData.tar.xz!/Config/inner.tar.bz2!/x lists a
    nested archive (the inner archive is cached like any other, keyed by
    its member URL)."""
    # Split at the LAST '!': everything before it identifies the archive
    # (possibly itself nested), everything after is the member directory.
    archive_subpath, _, member_dir = subpath.rpartition("!")
    if not archive_subpath:
        return jsonify({"error": "Malformed archive path"}), 400
    levels = archive_subpath.count("!") + 1
    if levels > MAX_ARCHIVE_NESTING:
        return jsonify({"error": "Archive nesting deeper than %d levels "
                                 "is not supported" % MAX_ARCHIVE_NESTING}), 400
    # Every level must be a supported archive: the outer by tree URL, the
    # nested ones by their member paths.
    outer_url = cfg.tree_url + archive_subpath.split("!")[0].lstrip("/")
    if not archive_cache_mod.is_supported_archive(outer_url):
        return jsonify({"error": "Not a browsable archive (.tar.xz, "
                                 ".tar.gz, .tar.bz2, .tar): %s"
                                 % archive_subpath.split("!")[0]}), 400
    for member_path in archive_subpath.split("!")[1:]:
        if not archive_cache_mod.normalized_member_name(member_path).lower().endswith(
                archive_cache_mod.SUPPORTED_SUFFIXES):
            return jsonify({"error": "Not a browsable archive (.tar.xz, "
                                     ".tar.gz, .tar.bz2, .tar): %s"
                                     % member_path}), 400
    archive_url = _archive_source_url(cfg, archive_subpath)
    store = archive_cache_mod.ArchiveStore(cfg)
    try:
        entries = store.list_dir(archive_url,
                                 archive_cache_mod.normalized_member_name(member_dir))
    except archive_cache_mod.ArchiveCacheError as e:
        current_app.logger.warning("Listing %s failed: %s", subpath, e)
        return jsonify({"error": str(e)}), e.status
    return jsonify([_member_entry(cfg, archive_subpath, archive_url,
                                  archive_cache_mod.normalized_member_name(member_dir) + "/",
                                  entry)
                    for entry in entries])


@views.route("/list")
def list_files():
    cfg = _config()
    if not cfg.tree_configured:
        return jsonify({"error": "No results tree configured "
                                 "(set DIFF_BROWSER_TREE_URL)"}), 503
    subpath = normalize_subpath(request.args.get("path", ""))
    # Paths containing '!' cross into an archive (KPQ-3328): the part
    # before '!' is the archive's tree path, the part after is a member
    # directory. Listed from the archive index, not scraped.
    if "!" in subpath:
        return _list_archive_dir(cfg, subpath)
    # Directories carry a trailing slash so the next listing concatenates
    # cleanly; lstrip('/') keeps the tree URL free of double slashes.
    fetch_subpath = subpath if not subpath or subpath.endswith("/") else subpath + "/"
    url = cfg.tree_url + fetch_subpath.lstrip("/")
    try:
        r = requests.get(url, timeout=cfg.fetch_timeout)
        r.raise_for_status()
    except requests.RequestException as e:
        current_app.logger.warning("Fetching %s failed: %s", url, e)
        return jsonify({"error": str(e)}), 502
    try:
        entries = parse_autoindex(r.text, fetch_subpath, cfg.tree_url)
    except Exception:
        current_app.logger.exception("Parsing listing %s failed", url)
        return jsonify({"error": "Failed to parse the directory listing"}), 500
    current_app.logger.debug("Found %d entries under %s", len(entries), url)
    return jsonify(entries)


@views.route("/diff")
def diff_files():
    cfg = _config()
    url1 = request.args.get("url1", "")
    url2 = request.args.get("url2", "")
    if not url1 or not url2:
        return render_template(
            "error.html", title="Diff",
            message="Missing 'url1' or 'url2' parameter."), 400
    try:
        text1 = fetch_content_text(url1, cfg, cfg.diff_max_bytes)
        text2 = fetch_content_text(url2, cfg, cfg.diff_max_bytes)
    except TreeFetchError as e:
        return render_template("error.html", title="Diff",
                               message=str(e)), e.status
    lines1 = text1.splitlines()
    lines2 = text2.splitlines()
    rich = diffoscope_mod.available(cfg)
    if len(lines1) > cfg.diff_max_lines or len(lines2) > cfg.diff_max_lines:
        return render_template(
            "diff.html", url1=url1, url2=url2, table=None, notice=(
                "One or both files exceed the inline diff limit of %d lines, "
                "so no side-by-side table is rendered. Use the file links "
                "in the header above to open the raw files."
                % cfg.diff_max_lines),
            diffoscope_available=rich, content=None, content_truncated=False)
    if text1 == text2:
        # Identical: show the content below the notice (the whole point of
        # the comparison is what the files say). Only for text-looking
        # content; identical binaries just get the notice.
        content = None
        content_truncated = False
        if text1 and "\x00" not in text1 \
                and text1.count("\ufffd") * 100 < len(text1):
            content_truncated = len(text1) > EMBED_MAX_BYTES
            content = text1[:EMBED_MAX_BYTES]
        return render_template("diff.html", url1=url1, url2=url2, table=None,
                               notice="The two files are identical.",
                               diffoscope_available=rich, content=content,
                               content_truncated=content_truncated)
    table = make_side_by_side(text1, text2, _basename(url1), _basename(url2))
    return render_template("diff.html", url1=url1, url2=url2, table=table,
                           notice=None, diffoscope_available=rich,
                           content=None, content_truncated=False)


def _view_member(url, cfg):
    """/view for an archive member: bytes from the archive cache, the same
    content-type rules as tree files (text forcing, .gz decompression with
    the inner name deciding the type)."""
    try:
        data = fetch_content(url, cfg, cfg.view_max_bytes)
    except TreeFetchError as e:
        return render_template("error.html", title="View",
                               message=str(e)), e.status
    member_path = parse_member_url(url)[1]
    name = os.path.basename(member_path.split("?")[0])
    root, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext == ".gz":
        inner = root
        try:
            import gzip as gzip_mod
            data = gzip_mod.decompress(data)
        except OSError:
            return render_template("error.html", title="View",
                                   message="Not a valid gzip member."), 400
        if len(data) > cfg.view_max_bytes:
            return render_template(
                "error.html", title="View",
                message="Decompressed content exceeds the %d byte proxy "
                        "limit." % cfg.view_max_bytes), 413
        name = inner
    content_type, inline = _decide_content_type(name, data, cfg)
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": '%s; filename="%s"' % (
            "inline" if inline else "attachment", _safe_filename(name)),
    }
    if content_type.startswith("text/html"):
        headers["Content-Security-Policy"] = "sandbox"
    return Response(data, content_type=content_type, headers=headers)


@views.route("/view")
def view_file():
    cfg = _config()
    url = request.args.get("url", "")
    if not url:
        return render_template("error.html", title="View",
                               message="Missing 'url' parameter."), 400
    if not cfg.tree_configured:
        return render_template("error.html", title="View",
                               message="No results tree configured "
                                       "(set DIFF_BROWSER_TREE_URL)."), 503
    if parse_member_url(url) is not None:
        # Archive members are validated through their archive (which must
        # live under the tree), not by the URL itself.
        if not cfg.view_proxy_enabled:
            return redirect(url)
        return _view_member(url, cfg)
    if not is_under_tree(url, cfg.tree_url):
        # Never become an open proxy: only tree URLs may be fetched.
        return render_template("error.html", title="View",
                               message="URL is not under the configured "
                                       "results tree."), 400
    if not cfg.view_proxy_enabled:
        # Proxy disabled: behave exactly like a plain link to the tree.
        return redirect(url)
    # HTML pages are compound documents and cannot be proxied transparently:
    # the gallery viewer, for one, is an autoindex scraper that reads
    # location.href, XHRs that very path and parses the Apache listing for
    # image links. Under the app's URL those requests hit the app (404s)
    # and the page renders as a black screen. Send HTML to its canonical
    # tree URL, where the same document works, fetching nothing.
    root, ext = os.path.splitext(url.split("?")[0])
    ext = ext.lower()
    if ext in HTML_EXTENSIONS:
        return redirect(url)
    # endswith needs the extensions as a tuple (HTML_EXTENSIONS is a set).
    if ext == ".gz" and root.lower().endswith(tuple(HTML_EXTENSIONS)):
        return redirect(url)
    try:
        resp = fetch_tree_response(url, cfg, max_bytes=cfg.view_max_bytes)
    except TreeFetchError as e:
        return render_template("error.html", title="View",
                               message=str(e)), e.status

    name = _basename(url)
    root, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext == ".gz":
        return _view_gz(resp, root, cfg, url)
    if ext in TEXT_EXTENSIONS:
        return _passthrough(resp, "text/plain; charset=utf-8", name, True)
    if ext in IMAGE_TYPES:
        return _passthrough(resp, IMAGE_TYPES[ext], name, True)
    if ext in HTML_EXTENSIONS:
        return _passthrough(resp, "text/html; charset=utf-8", name, True)
    # Unknown extension: sniff the first chunk. Extensionless sysfs/
    # procfs-style text files render; binaries still download.
    return _passthrough_sniffed(resp, name, cfg)


def _stream(resp):
    """Relay a fetched response body chunk by chunk, closing the upstream
    connection when done (or when the client disconnects)."""
    try:
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            yield chunk
    finally:
        resp.close()


def _safe_filename(name):
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in name)


def _passthrough_sniffed(resp, filename, cfg):
    """Passthrough for unknown-extension tree files: buffer the first
    chunk, sniff it, and stream the rest. Text-looking files
    (extensionless snapshots) render as text/plain; binaries download."""
    iterator = resp.iter_content(chunk_size=64 * 1024)
    try:
        first = next(iterator, b"")
    except StopIteration:
        first = b""
    except Exception:
        resp.close()
        raise
    if _sniff_is_text(first):
        content_type, inline = "text/plain; charset=utf-8", True
    else:
        content_type, inline = "application/octet-stream", False

    def relay():
        try:
            yield first
            for chunk in iterator:
                yield chunk
        finally:
            resp.close()

    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": '%s; filename="%s"' % (
            "inline" if inline else "attachment", _safe_filename(filename)),
    }
    return Response(relay(), content_type=content_type, headers=headers)


def _passthrough(resp, content_type, filename, inline):
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": '%s; filename="%s"' % (
            "inline" if inline else "attachment", _safe_filename(filename)),
    }
    # No CSP sandbox here: tree pages (HTML, SVG) are already
    # script-executable under the same host at their canonical URL (the
    # browser decodes AddEncoding-gzip galleries there); the app has no
    # cookies or privileged state. Sandboxing only the proxy path
    # protected nothing while breaking JS-driven pages (gallery.html.gz
    # rendered as a black screen). nosniff keeps the type honest;
    # archive members (/member, _view_member) keep their stricter policy.
    return Response(_stream(resp), content_type=content_type, headers=headers)


def _inner_content_type(inner_name, cfg):
    """Content type for the payload inside a .gz, from the inner filename
    (gallery.html.gz -> text/html)."""
    root, ext = os.path.splitext(inner_name)
    ext = ext.lower()
    if ext in TEXT_EXTENSIONS | cfg.extra_text_extensions:
        return "text/plain; charset=utf-8"
    if ext in HTML_EXTENSIONS:
        return "text/html; charset=utf-8"
    if ext in IMAGE_TYPES:
        return IMAGE_TYPES[ext]
    return "application/octet-stream"


def _view_gz(resp, inner_name, cfg, url):
    """Serve a .gz file decompressed, with the content type derived from
    the inner filename (gallery.html.gz renders as HTML).

    Two shapes exist in the wild, depending on the tree server's rules.
    An Apache with 'AddEncoding gzip .gz' answers with Content-Encoding:
    gzip and the inner file's content type, and the HTTP client has
    already decoded the body in transit -- relay it with the upstream
    type (the compressed size was capped by the fetch; the server is
    vouching for the payload the same way it does for a browser). A
    server without the rule sends application/gzip and the raw member
    bytes -- decompress here, streaming with a cap on the output size so
    a gzip bomb cannot exhaust memory."""
    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
        content_type = resp.headers.get("Content-Type") or _inner_content_type(inner_name, cfg)
        if content_type.startswith("text/html"):
            resp.close()
            return redirect(url)
        inline = content_type != "application/octet-stream"
        return _passthrough(resp, content_type, inner_name, inline)

    content_type = _inner_content_type(inner_name, cfg)
    inline = content_type != "application/octet-stream"
    try:
        compressed = b"".join(resp.iter_content(chunk_size=64 * 1024))
    finally:
        resp.close()
    try:
        gz = gzip.GzipFile(fileobj=io.BytesIO(compressed))
        chunks = []
        total = 0
        while True:
            chunk = gz.read(64 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > cfg.view_max_bytes:
                return render_template(
                    "error.html", title="View",
                    message="Decompressed content exceeds the %d byte proxy "
                            "limit." % cfg.view_max_bytes), 413
        data = b"".join(chunks)
    except OSError:
        return render_template("error.html", title="View",
                               message="Not a valid gzip file."), 400
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": 'inline; filename="%s"' % _safe_filename(inner_name),
    }
    # No sandbox for the same reason as _passthrough: the canonical tree
    # URL serves the same document executable; proxies must not break it.
    current_app.logger.debug("Serving %s decompressed (%d bytes, %s)",
                             url, len(data), content_type)
    return Response(data, content_type=content_type, headers=headers)


def _serve_diffoscope_report(path, url1, url2):
    """Serve a cached report with its top-level file names linkified.

    diffoscope only knows the scratch names (a/<file>, b/<file>); the
    app knows the tree URLs they came from (they are the cache key), so
    the header names become links to the real files. The report <title>
    is also rewritten: diffoscope puts its whole command line there,
    internal cache paths included. The raw report on disk is left
    untouched."""
    with open(path, encoding="utf-8", errors="replace") as f:
        report = f.read()
    name1 = diffoscope_mod._input_name(url1)
    name2 = diffoscope_mod._input_name(url2)
    for name, url in (("a/" + name1, url1), ("b/" + name2, url2)):
        span = '<span class="source">%s</span>' % name
        if span in report:
            report = report.replace(
                span,
                '<span class="source"><a href="%s">%s</a></span>'
                % (html.escape(url, quote=True), name))
    title = "a/%s vs. b/%s - diffoscope" % (name1, name2)
    report = re.sub(r"<title>.*?</title>", "<title>%s</title>" % title,
                    report, count=1, flags=re.DOTALL)
    return Response(report, content_type="text/html; charset=utf-8", headers={
        # Reports are static, self-contained HTML (measured: no scripts,
        # no external resources); sandbox them like /view does for inline
        # HTML so tree-derived content cannot script under this origin.
        "Content-Security-Policy": "sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=300",
    })


@views.route("/diffoscope")
def diffoscope_compare():
    """Rich comparison via diffoscope, as a background job.

    Serves the cached report when it exists, starts a detached job when
    none does, and answers with a self-refreshing waiting page while one
    runs (archive pairs take minutes; see diff_browser.diffoscope)."""
    cfg = _config()
    url1 = request.args.get("url1", "")
    url2 = request.args.get("url2", "")
    if not url1 or not url2:
        return render_template("error.html", title="Diffoscope",
                               message="Missing 'url1' or 'url2' parameter."), 400
    if not cfg.tree_configured:
        return render_template("error.html", title="Diffoscope",
                               message="No results tree configured "
                                       "(set DIFF_BROWSER_TREE_URL)."), 503
    def _fetchable(u):
        # Member URLs are validated through their archive; tree URLs by
        # the tree root.
        return parse_member_url(u) is not None or is_under_tree(u, cfg.tree_url)

    if not (_fetchable(url1) and _fetchable(url2)):
        return render_template("error.html", title="Diffoscope",
                               message="URL is not under the configured "
                                       "results tree."), 400
    if not diffoscope_mod.available(cfg):
        return render_template(
            "error.html", title="Diffoscope",
            message="diffoscope is not available on this server "
                    "(set DIFF_BROWSER_DIFFOSCOPE_PATH or build the image "
                    "with WITH_DIFFOSCOPE=1)."), 503
    store = diffoscope_mod.DiffoscopeStore(cfg)
    state, info = store.status(url1, url2)
    if state == "done":
        return _serve_diffoscope_report(info, url1, url2)
    store.start(url1, url2)
    current_app.logger.info("diffoscope job %s for %s / %s",
                            "running" if state == "running" else "started",
                            url1, url2)
    return render_template("diffoscope_waiting.html", url1=url1, url2=url2), 202


@views.route("/member")
def member_file():
    """Serve one regular-file member of a cached archive (KPQ-3328).

    The archive parameter must point into the configured tree; content is
    read by seeking into the cached plain tar. Symlinks and directories
    are not served (404): browsing lists them, but they have no content
    of their own."""
    cfg = _config()
    archive_url = request.args.get("archive", "")
    member_path = request.args.get("path", "")
    if not archive_url or not member_path:
        return render_template("error.html", title="Member",
                               message="Missing 'archive' or 'path' "
                                       "parameter."), 400
    if not cfg.tree_configured:
        return render_template("error.html", title="Member",
                               message="No results tree configured "
                                       "(set DIFF_BROWSER_TREE_URL)."), 503
    if not archive_source_allowed(archive_url, cfg):
        return render_template("error.html", title="Member",
                               message="Archive URL is not under the "
                                       "configured results tree."), 400
    store = archive_cache_mod.ArchiveStore(cfg)
    try:
        data, _mtime = store.read_member(archive_url, member_path)
    except archive_cache_mod.ArchiveCacheError as e:
        return render_template("error.html", title="Member",
                               message=str(e)), e.status
    name = os.path.basename(member_path.split("?")[0])
    content_type, inline = _decide_content_type(name, data, cfg)
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": '%s; filename="%s"' % (
            "inline" if inline else "attachment", _safe_filename(name)),
    }
    if content_type.startswith("text/html"):
        headers["Content-Security-Policy"] = "sandbox"
    return Response(data, content_type=content_type, headers=headers)


@views.route("/image-compare")
def image_compare():
    cfg = _config()
    base_url = request.args.get("base", "")
    target_url = request.args.get("target", "")
    layout = request.args.get("layout", "horizontal")
    if layout not in ("horizontal", "vertical", "overlay"):
        layout = "horizontal"
    return render_template("image_compare.html", bootstrap={
        "baseUrl": base_url,
        "targetUrl": target_url,
        "layout": layout,
        "opacity": _clamped_int(request.args.get("opacity"), 50, 0, 100),
        "scale": _clamped_int(request.args.get("scale"), 100, 25, 300),
        "tx": _clamped_int(request.args.get("tx"), 0, -100000, 100000),
        "ty": _clamped_int(request.args.get("ty"), 0, -100000, 100000),
        "shortenerEnabled": cfg.shortener_enabled,
    })


@views.route("/shorten")
def shorten():
    cfg = _config()
    if not cfg.shortener_enabled:
        return jsonify({"error": "No URL shortener configured "
                                 "(set DIFF_BROWSER_SHORTENER_URL)"}), 503
    long_url = request.args.get("url", "")
    if not long_url:
        return jsonify({"error": "Missing 'url' parameter"}), 400
    short_url, error = shortener_mod.shorten(long_url, cfg)
    if error:
        current_app.logger.warning("Shortening %s failed: %s", long_url, error)
        return jsonify({"error": error}), 502
    return jsonify({"short_url": short_url, "long_url": long_url})


@views.route("/health")
def health():
    cfg = _config()
    return jsonify({"status": "ok", "tree_configured": cfg.tree_configured,
                    "diffoscope": diffoscope_mod.available(cfg)})


def create_app(config=None):
    """App factory. `config` (a Config) defaults to the environment; tests
    pass a Config built from a dict."""
    app = Flask(__name__)
    app.config["DIFF_BROWSER"] = config if config is not None else Config()
    app.register_blueprint(views)
    # Remove archive-cache builds left incomplete by a crash or restart.
    try:
        archive_cache_mod.ArchiveStore(
            app.config["DIFF_BROWSER"]).cleanup_startup()
    except OSError as e:
        app.logger.warning("Archive cache startup cleanup failed: %s", e)
    return app


# Module-level app for "gunicorn diff_browser.app:app".
app = create_app()
