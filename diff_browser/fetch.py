# -*- coding: utf-8 -*-
"""Tree-constrained fetching for endpoints that need file content.

The built-in diff and the /view proxy fetch files from the configured
results tree server-side. Both must only ever fetch from that tree: the
URLs come from the client, so an unconstrained fetch would turn the app
into an open proxy (SSRF). Every fetch therefore goes through
fetch_tree_response(), which requires the URL to live under the configured
tree root.
"""
from urllib.parse import urlparse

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
