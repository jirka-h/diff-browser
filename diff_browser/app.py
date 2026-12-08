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
from urllib.parse import urlparse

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

from . import diffoscope as diffoscope_mod
from . import shortener as shortener_mod
from .config import Config
from .diffing import make_side_by_side
from .fetch import TreeFetchError, fetch_tree_response, fetch_tree_text, is_under_tree
from .listing import normalize_subpath, parse_autoindex

views = Blueprint("views", __name__)

# Extensions served as plain text by /view: the content-type rules the
# reference deployment relies on, made generic (see
# contrib/apache-results-tree.conf.example).
TEXT_EXTENSIONS = {
    ".log", ".txt", ".text", ".list", ".out", ".output", ".csv", ".tsv",
    ".conf", ".cfg", ".ini", ".json", ".xml", ".md", ".markdown", ".diff",
    ".patch", ".report", ".summary", ".yaml", ".yml", ".toml", ".topo",
}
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


@views.route("/list")
def list_files():
    cfg = _config()
    if not cfg.tree_configured:
        return jsonify({"error": "No results tree configured "
                                 "(set DIFF_BROWSER_TREE_URL)"}), 503
    subpath = normalize_subpath(request.args.get("path", ""))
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
        text1 = fetch_tree_text(url1, cfg, cfg.diff_max_bytes)
        text2 = fetch_tree_text(url2, cfg, cfg.diff_max_bytes)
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
                "so no side-by-side table is rendered. Use the links below "
                "to open the raw files." % cfg.diff_max_lines),
            diffoscope_available=rich)
    if text1 == text2:
        return render_template("diff.html", url1=url1, url2=url2, table=None,
                               notice="The two files are identical.",
                               diffoscope_available=rich)
    table = make_side_by_side(text1, text2, _basename(url1), _basename(url2))
    return render_template("diff.html", url1=url1, url2=url2, table=table,
                           notice=None, diffoscope_available=rich)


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
    if not is_under_tree(url, cfg.tree_url):
        # Never become an open proxy: only tree URLs may be fetched.
        return render_template("error.html", title="View",
                               message="URL is not under the configured "
                                       "results tree."), 400
    if not cfg.view_proxy_enabled:
        # Proxy disabled: behave exactly like a plain link to the tree.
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
    # Anything unknown: offer as a download rather than guessing.
    return _passthrough(resp, "application/octet-stream", name, False)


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


def _passthrough(resp, content_type, filename, inline):
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": '%s; filename="%s"' % (
            "inline" if inline else "attachment", _safe_filename(filename)),
    }
    # Active content (HTML, SVG) served inline is sandboxed: the tree is
    # trusted, but this keeps a compromised tree from scripting under this
    # app's origin. Harmless for text and raster images.
    if inline and (content_type.startswith("text/html")
                   or content_type == "image/svg+xml"):
        headers["Content-Security-Policy"] = "sandbox"
    return Response(_stream(resp), content_type=content_type, headers=headers)


def _inner_content_type(inner_name):
    """Content type for the payload inside a .gz, from the inner filename
    (gallery.html.gz -> text/html)."""
    root, ext = os.path.splitext(inner_name)
    ext = ext.lower()
    if ext in TEXT_EXTENSIONS:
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
        content_type = resp.headers.get("Content-Type") or _inner_content_type(inner_name)
        inline = content_type != "application/octet-stream"
        return _passthrough(resp, content_type, inner_name, inline)

    content_type = _inner_content_type(inner_name)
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
    if content_type.startswith("text/html"):
        headers["Content-Security-Policy"] = "sandbox"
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
    name1 = diffoscope_mod._safe_name(url1)
    name2 = diffoscope_mod._safe_name(url2)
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
    if not (is_under_tree(url1, cfg.tree_url) and is_under_tree(url2, cfg.tree_url)):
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
    return app


# Module-level app for "gunicorn diff_browser.app:app".
app = create_app()
