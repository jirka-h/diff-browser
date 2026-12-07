# -*- coding: utf-8 -*-
"""Optional URL shortener client.

The picker offers short-link buttons when a shortener is configured
(DIFF_BROWSER_SHORTENER_URL). The expected API is a plain web form:
POST the long URL as the form field "url", get back a page/redirect/JSON
containing the short link. An optional "forever" form field asks the
shortener not to expire the link from disuse (links shared in tickets and
mail must not silently go dead).

The short link is extracted best-effort: the exact response shape varies
between shortener deployments, so a few plausible forms are tried: a
redirect landing on the short link, a JSON body, a bare-text body, or the
first short-link-looking URL anywhere in the response. Only URLs on the
shortener's own host are accepted, so a hostile response cannot smuggle
an arbitrary link into the clipboard.
"""
import re

import requests

SHORT_URL_RE = re.compile(
    r'https?://[A-Za-z0-9.-]+/[A-Za-z0-9_-]+')


def _host(url):
    return re.match(r'^https?://([^/]+)/', url)


def extract_short_url(resp, shortener_url):
    """Best-effort extraction of the created short link from the
    shortener's response; None when nothing convincing is found."""
    shorthost = _host(shortener_url)
    if not shorthost:
        return None
    host_pattern = re.compile(
        r'^https?://' + re.escape(shorthost.group(1)) + r'(/[A-Za-z0-9_-]+)?$')

    def is_short(u):
        return bool(u) and bool(host_pattern.match(u.split("?")[0]))

    final_url = (resp.url or "").split("?")[0]
    if is_short(final_url) and final_url != shortener_url:
        return final_url
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        for key in ("short_url", "shorturl", "shortUrl", "short", "url", "result"):
            val = data.get(key)
            if isinstance(val, str) and is_short(val):
                return val
    text = (resp.text or "").strip()
    if is_short(text):
        return text
    for match in SHORT_URL_RE.finditer(resp.text or ""):
        if is_short(match.group(0)) and shortener_url not in match.group(0):
            return match.group(0)
    return None


def shorten(long_url, config):
    """Create a short link for long_url; returns (short_url, None) on
    success or (None, error_message) on failure."""
    # Use the same POST + form-encoded submission a shortener's own web
    # form would send (url=<value>, application/x-www-form-urlencoded)
    # rather than a bare "GET /new?<raw_url>" shorthand: a literal "#" in
    # long_url would be stripped by the HTTP client before the request is
    # even sent (fragments never survive as a URL's own query string), and
    # an already percent-encoded long_url is easy to double-encode. Form
    # encoding sidesteps both -- anchors and existing percent-encoding
    # round-trip exactly.
    try:
        # Without "forever", shorteners commonly prune links that go
        # unclicked for a while; links shared in tickets and mail must not
        # silently die from disuse.
        r = requests.post(config.shortener_url,
                          data={"url": long_url, "forever": "on"},
                          timeout=10)
        r.raise_for_status()
    except requests.RequestException as e:
        return None, "Could not reach the shortener: " + str(e)
    short_url = extract_short_url(r, config.shortener_url)
    if not short_url:
        return None, "Could not find a short URL in the shortener's response"
    return short_url, None
