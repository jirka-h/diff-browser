# -*- coding: utf-8 -*-
"""Tree-constrained fetching for endpoints that need file content.

The built-in diff and the /view proxy fetch files from the configured
results tree server-side. Both must only ever fetch from that tree: the
URLs come from the client, so an unconstrained fetch would turn the app
into an open proxy (SSRF). Every fetch therefore goes through
fetch_tree_response(), which requires the URL to live under the configured
tree root.
"""
from urllib.parse import parse_qs, urlparse

import requests


class TreeFetchError(Exception):
    """A URL could not be fetched from the results tree.

    ``status`` is the HTTP status the /endpoint should answer with
    (400 for URLs outside the tree, 502 for unreachable/oversized files).
    """

    def __init__(self, message, status=502):
        super(TreeFetchError, self).__init__(message)
        self.status = status


def is_under_tree(url, tree_url):
    """True when url points into the configured results tree.

    Compares scheme, host and path prefix; query strings and fragments are
    ignored (listing entries never carry them).
    """
    try:
        u = urlparse(url)
        t = urlparse(tree_url)
    except ValueError:
        return False
    if not u.scheme or not u.netloc:
        return False
    if (u.scheme, u.netloc) != (t.scheme, t.netloc):
        return False
    tree_path = t.path if t.path.endswith("/") else t.path + "/"
    return (u.path or "/").startswith(tree_path)


def fetch_tree_response(url, config, max_bytes=None):
    """Fetch url (must be under config.tree_url) as a streamed response.

    Raises TreeFetchError with a 400 status for URLs outside the tree and
    502 for connection errors or files larger than max_bytes (when given).
    The caller is responsible for closing the response.
    """
    if not config.tree_configured:
        raise TreeFetchError("No results tree configured (set DIFF_BROWSER_TREE_URL)", 503)
    if not is_under_tree(url, config.tree_url):
        raise TreeFetchError("URL is not under the configured results tree: " + url, 400)
    try:
        resp = requests.get(url, timeout=config.fetch_timeout, stream=True)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise TreeFetchError("Could not fetch " + url + ": " + str(e), 502)
    if max_bytes is not None:
        length = resp.headers.get("Content-Length")
        try:
            if length is not None and int(length) > max_bytes:
                resp.close()
                raise TreeFetchError(
                    "File is larger than %d bytes: %s" % (max_bytes, url), 413)
        except ValueError:
            pass
    return resp


def fetch_tree_text(url, config, max_bytes):
    """Fetch url as text (utf-8, unparseable bytes replaced), enforcing
    max_bytes on the body actually read. Returns the decoded text."""
    resp = fetch_tree_response(url, config, max_bytes=max_bytes)
    try:
        # Content-Length above the cap already raised; read up to the cap
        # plus one byte to catch lies and chunked encodings.
        chunks = []
        read = 0
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            chunks.append(chunk)
            read += len(chunk)
            if read > max_bytes:
                raise TreeFetchError(
                    "File exceeds the %d byte limit: %s" % (max_bytes, url), 413)
        return b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        resp.close()


def fetch_tree_bytes(url, config, max_bytes):
    """Fetch url as raw bytes, enforcing max_bytes on the body actually
    read. Unlike fetch_tree_text nothing is decoded: binary-exact."""
    resp = fetch_tree_response(url, config, max_bytes=max_bytes)
    try:
        chunks = []
        read = 0
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            chunks.append(chunk)
            read += len(chunk)
            if read > max_bytes:
                raise TreeFetchError(
                    "File exceeds the %d byte limit: %s" % (max_bytes, url), 413)
        return b"".join(chunks)
    finally:
        resp.close()


def parse_member_url(url):
    """(archive_url, member_path) if url is one of the app's member URLs
    ('.../member?archive=<quoted tree url>&path=<member>'), else None.
    The archive URL is validated against the tree root by the caller (and
    again, at download time, by fetch_tree_response)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    path = parsed.path.rstrip("/")
    # Absolute-path (/app-base/member) and relative (member?...) forms
    # both appear: the frontend prefixes the app base, nested archive
    # source URLs may be built relative.
    if path != "member" and not path.endswith("/member"):
        return None
    params = parse_qs(parsed.query)
    if "archive" not in params or "path" not in params:
        return None
    return params["archive"][0], params["path"][0]


def archive_chain_base(url, max_depth=5):
    """The base (tree) URL of a possibly-nested member URL chain: member
    URLs whose archive is itself a member URL resolve recursively. None
    when the chain is deeper than max_depth."""
    for _ in range(max_depth):
        member = parse_member_url(url)
        if member is None:
            return url
        url = member[0]
    return None


def archive_source_allowed(url, config):
    """True when a (possibly nested) archive source URL resolves to an
    archive under the configured tree root."""
    base = archive_chain_base(url)
    return (base is not None and config.tree_configured
            and is_under_tree(base, config.tree_url))


def _read_member(url, config, max_bytes):
    """Exact bytes of one archive member, from the archive cache. The
    member URL's archive (possibly itself a nested member URL) must
    resolve to an archive under the configured tree root."""
    # Late import: archive_cache imports this module.
    from . import archive_cache
    archive_url, member_path = parse_member_url(url)
    if not archive_source_allowed(archive_url, config):
        raise TreeFetchError(
            "Member URL's archive is not under the configured results "
            "tree: " + archive_url, 400)
    try:
        data, _mtime = archive_cache.ArchiveStore(config).read_member(
            archive_url, member_path)
    except archive_cache.ArchiveCacheError as e:
        # Missing members, non-regular types and cache failures surface as
        # TreeFetchError so every endpoint's error handling applies.
        raise TreeFetchError(str(e), e.status)
    if len(data) > max_bytes:
        raise TreeFetchError(
            "Member exceeds the %d byte limit: %s" % (max_bytes, url), 413)
    return data


def fetch_content(url, config, max_bytes):
    """Binary-exact bytes of a tree URL or an app member URL (an archive
    member served from the archive cache)."""
    if parse_member_url(url) is not None:
        return _read_member(url, config, max_bytes)
    return fetch_tree_bytes(url, config, max_bytes)


def fetch_content_text(url, config, max_bytes):
    """Text (utf-8, unparseable bytes replaced) of a tree URL or an app
    member URL."""
    if parse_member_url(url) is not None:
        return _read_member(url, config, max_bytes).decode(
            "utf-8", errors="replace")
    return fetch_tree_text(url, config, max_bytes)
