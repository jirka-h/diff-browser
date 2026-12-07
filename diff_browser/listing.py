# -*- coding: utf-8 -*-
"""mod_autoindex listing scraper.

The Diff Browser is a stateless proxy over an HTTP-served results tree:
directory listings are scraped from Apache httpd's mod_autoindex HTML, and
every entry keeps a public URL on that tree (shareable links keep working
independently of this app). This module turns one listing page into the
JSON entries served by /list.

Apache renders each directory as a table whose data rows are

    <icon> | <name link> | Last modified | Size | Description

so file metadata comes from the cells following the entry's link cell and
no extra requests are needed. Parsing is defensive: rows, cells or the
whole table may be absent (other listing formats, IndexOptions variations)
and the metadata fields simply come out null then.
"""
import re
from datetime import datetime

from bs4 import BeautifulSoup

# Link texts that are never directory entries: the table header's sort
# links and the parent-directory link.
ENTRY_NAME_SKIP = {"Parent Directory", "/", "Name", "Last modified", "Size", "Description"}

# Human sizes as emitted by mod_autoindex: '-', '16', '3.0K', '232K', '1.2M'.
_SIZE_RE = re.compile(r'^([0-9.]+)\s*([kKmMgG]?)$')
_SIZE_MULT = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}

# Two mtime formats seen in the wild: '2026-10-19 18:42' and Apache's
# default '19-Oct-2026 12:40'. Month names are matched via an explicit map,
# not strptime's %b, so the app's locale cannot break parsing of Apache's
# fixed English output.
_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_ISO_MTIME_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})(?::(\d{2}))?$')
_APACHE_MTIME_RE = re.compile(r'^(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2})(?::(\d{2}))?$')


def normalize_subpath(path):
    """Normalize a virtual path under the tree root to its canonical form.

    The reports server (Apache httpd mod_autoindex) prefixes hrefs of
    entries whose names contain ':' with './' -- a relative reference whose
    first segment holds a colon could be misread as a URI scheme. Names
    with HH:MM:SS timestamps therefore get this prefix, and concatenating
    hrefs verbatim produces paths like /host/./name/ that grow without
    bound under the frontend's ".." math.

    Canonicalization: collapse '//', drop '.' segments, resolve '..'
    against the virtual root, preserve the trailing slash of directories.
    The virtual root itself normalizes to ''. Mirrored by normalizePath()
    in the picker frontend so pasted paths and shared URLs self-heal on
    load.
    """
    path = (path or "").strip()
    if not path:
        return ""
    trailing = path.endswith("/")
    parts = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    if not parts:
        return ""
    return "/" + "/".join(parts) + ("/" if trailing else "")


def parse_size(text):
    """mod_autoindex human size to bytes ('3.0K' -> 3072), or None when
    absent or unparseable ('-', '', garbage). The raw string is kept for
    display; this is the sort key."""
    if not text:
        return None
    match = _SIZE_RE.match(text.strip())
    if not match:
        return None
    try:
        return int(float(match.group(1)) * _SIZE_MULT[match.group(2).lower()])
    except (ValueError, OverflowError):
        return None


def parse_mtime(text):
    """mod_autoindex modification timestamp to ISO 'YYYY-MM-DDTHH:MM' (or
    with ':SS' when the listing carries seconds), or None when absent or in
    an unknown format. mod_autoindex itself emits minute precision; the
    optional seconds keep the parser honest for other listing sources."""
    if not text:
        return None
    s = text.strip()
    match = _ISO_MTIME_RE.match(s)
    if match:
        year, month, day, hour, minute = (int(g) for g in match.groups()[:5])
    else:
        match = _APACHE_MTIME_RE.match(s)
        if not match:
            return None
        day, mon, year, hour, minute = match.groups()[:5]
        month = _MONTHS.get(mon.lower())
        if month is None:
            return None
        year, day, hour, minute = int(year), int(day), int(hour), int(minute)
    seconds = match.group(6)
    try:
        stamp = datetime(year, month, day, hour, minute,
                         int(seconds) if seconds else 0)
    except ValueError:  # e.g. '2026-13-45 99:99' matches the shape only
        return None
    # Keep the precision the source carried: minute listings stay without
    # ':00'; plain isoformat() would always append seconds.
    return stamp.isoformat(timespec="seconds" if seconds else "minutes")


def _row_metadata(row, link):
    """(mtime_text, size_text) from the table cells following the cell that
    holds the entry's link, per mod_autoindex's fixed column order. Rows
    without cells, or links not inside a cell, yield (None, None)."""
    if row is None:
        return None, None
    cell = link.find_parent("td")
    if cell is None:
        return None, None
    cells = row.find_all("td")
    idx = next((i for i, c in enumerate(cells) if c is cell), None)
    if idx is None:
        return None, None
    mtime_text = cells[idx + 1].get_text(strip=True) if idx + 1 < len(cells) else ""
    size_text = cells[idx + 2].get_text(strip=True) if idx + 2 < len(cells) else ""
    return mtime_text or None, size_text or None


def _entry_anchor(row):
    """The row's entry anchor: the first <a> with link text that is not a
    header/parent-directory label and a usable href. Nameless anchors are
    skipped (Apache 'IndexOptions IconsAreLinks' wraps the row icon in an
    <a> with the entry's href and no text); the entry's named anchor
    follows and carries the same href."""
    for link in row.find_all("a"):
        name = link.get_text().strip()
        if not name or name in ENTRY_NAME_SKIP:
            continue
        href = link.get("href")
        if not href or href == "../":
            continue
        return link
    return None


def _entry_from_link(link, row, fetch_subpath, base_url):
    name = link.get_text().strip()
    href = link.get("href")
    full_path = normalize_subpath(fetch_subpath + href)
    is_dir = href.endswith("/")
    mtime_text, size_text = _row_metadata(row, link)
    return {
        "name": name.rstrip("/"),
        "path": full_path,
        "is_dir": is_dir,
        "full_url": base_url + full_path.lstrip("/"),
        # Metadata: null for directories (mod_autoindex shows '-' there)
        # and for listings that carry no table cells.
        "size_bytes": None if is_dir else parse_size(size_text),
        "size_human": None if is_dir or size_text in (None, "", "-") else size_text,
        "mtime": parse_mtime(mtime_text),
    }


def parse_autoindex(html_text, fetch_subpath, base_url):
    """Parse a mod_autoindex HTML page into the /list JSON entries.
    Row-based when the listing is a table (so mtime/size come along); falls
    back to a plain anchor walk for table-less listings, where metadata is
    absent. See normalize_subpath for the './'-prefix handling of
    ':'-containing entry names."""
    soup = BeautifulSoup(html_text, "html.parser")
    entries = []
    rows = soup.find_all("tr")
    if rows:
        for row in rows:
            link = _entry_anchor(row)
            if link is not None:
                entries.append(_entry_from_link(link, row, fetch_subpath, base_url))
    if not entries:
        # Table-less listing, or a table holding no entry anchors: walk all
        # anchors like the earliest parser did, without metadata.
        for link in soup.find_all("a"):
            name = link.get_text().strip()
            href = link.get("href")
            if not name or name in ENTRY_NAME_SKIP or not href or href == "../":
                continue
            entries.append(_entry_from_link(link, None, fetch_subpath, base_url))
    return entries
