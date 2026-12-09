# -*- coding: utf-8 -*-
"""Server-side cache of result archives for in-archive browsing (KPQ-3328).

Result trees archive raw data as RawData.tar.xz next to PROCESSED_DATA/.
Browsing into one is virtual and extraction-free: the archive is
downloaded once, decompressed into a plain .tar (a plain tar is seekable)
and indexed (member -> data offset, size, mtime, type). Listings come
from the index; member content is served on demand by seeking into the
cached tar. No member-controlled path is ever written to the filesystem
as a file, which removes the tar path-traversal risk class by
construction; only regular-file members are ever served.

Layout under <cache>/archives/<sha256(archive-url)>/:

    data.tar    decompressed plain tar (renamed into place atomically)
    index.json  member index (atomic)
    lock        builder PID while building (O_EXCL; dead PIDs are stolen)
    atime       touched on every use; eviction is TTL + LRU by this
"""

import bz2
import gzip
import hashlib
import json
import lzma
import os
import shutil
import tarfile
import time

from .fetch import TreeFetchError, fetch_content, parse_member_url


class ArchiveCacheError(Exception):
    """An archive could not be cached or a member served. ``status`` is
    the HTTP status the endpoints should answer with."""

    def __init__(self, message, status=502):
        super(ArchiveCacheError, self).__init__(message)
        self.status = status


# Member types as stored in the index.
TYPE_FILE = "f"
TYPE_LINK = "l"
TYPE_DIR = "d"
TYPE_OTHER = "o"  # devices, fifos: listed, never served

SUPPORTED_SUFFIXES = (".tar.xz", ".txz", ".tar.gz", ".tgz",
                       ".tar.bz2", ".tbz2", ".tar")


def cache_key(archive_url):
    return hashlib.sha256(archive_url.encode("utf-8")).hexdigest()


def is_supported_archive(url):
    """True when the URL (a tree URL or a member URL) points at a
    supported archive: for member URLs the member path decides."""
    member = parse_member_url(url)
    path = (member[1] if member is not None else url).split("?")[0].lower()
    return path.endswith(SUPPORTED_SUFFIXES)


def normalized_member_name(name):
    """Canonical member path: no leading './' or '/', no empty or '.'
    segments, no trailing slash; '' is the archive root."""
    parts = [p for p in (name or "").split("/") if p not in ("", ".")]
    return "/".join(parts)


class ArchiveStore(object):
    """Filesystem cache of decompressed archives, shared across gunicorn
    workers through O_EXCL locks carrying the builder PID (a container
    restart kills builders, so dead-PID locks are stealable)."""

    def __init__(self, config):
        self.config = config
        self.root = os.path.join(config.cache_dir, "archives")
        # How long a losing worker waits for the lock holder before 503.
        self.lock_timeout = 120

    # -- paths --------------------------------------------------------------
    def _dir(self, key):
        return os.path.join(self.root, key)

    def _tar_path(self, key):
        return os.path.join(self._dir(key), "data.tar")

    def _index_path(self, key):
        return os.path.join(self._dir(key), "index.json")

    def _lock_path(self, key):
        return os.path.join(self._dir(key), "lock")

    def _atime_path(self, key):
        return os.path.join(self._dir(key), "atime")

    # -- public API ----------------------------------------------------------
    def ensure_cached(self, archive_url):
        """(tar_path, index) for the archive, building it on first use.
        The index is {'url', 'built', 'members': {path: {offset, size,
        mtime, type, linkname}}}."""
        key = cache_key(archive_url)
        os.makedirs(self.root, exist_ok=True)
        if self._is_ready(key):
            self._touch(key)
        else:
            self._build(archive_url, key)
            self._touch(key)
            self._evict(keep=key)
        return self._tar_path(key), self._load_index(key)

    def list_dir(self, archive_url, member_dir):
        """Child entries of one directory inside the archive, sorted by
        name: dicts {name, type, size, mtime, linkname}."""
        self.ensure_cached(archive_url)
        index = self._load_index(cache_key(archive_url))
        prefix = normalized_member_name(member_dir)
        children = {}
        for name, info in index["members"].items():
            if prefix:
                if not name.startswith(prefix + "/"):
                    continue
                rest = name[len(prefix) + 1:]
            else:
                rest = name
            if not rest:
                continue
            first, _, remainder = rest.partition("/")
            if remainder:
                # A member below this level: 'first' is a directory
                # (implicit or explicit).
                existing = children.get(first)
                if existing is None or existing["type"] != TYPE_DIR:
                    children[first] = {"name": first, "type": TYPE_DIR,
                                       "size": None, "mtime": None,
                                       "linkname": None}
            else:
                children[first] = {"name": first, "type": info["type"],
                                   "size": info["size"],
                                   "mtime": info["mtime"],
                                   "linkname": info["linkname"]}
        self._touch(cache_key(archive_url))
        return sorted(children.values(), key=lambda e: e["name"])

    def read_member(self, archive_url, member_path):
        """(bytes, mtime) of a regular-file member; ArchiveCacheError 404
        for missing members and non-regular types (symlinks snapshot sysfs
        wiring whose targets were never captured: dead links)."""
        tar_path, index = self.ensure_cached(archive_url)
        name = normalized_member_name(member_path)
        info = index["members"].get(name)
        if info is None:
            raise ArchiveCacheError("No such archive member: %s" % name, 404)
        if info["type"] != TYPE_FILE:
            raise ArchiveCacheError(
                "Not a regular file (browsing serves regular files only): %s"
                % name, 404)
        with open(tar_path, "rb") as f:
            f.seek(info["offset"])
            data = f.read(info["size"])
        self._touch(cache_key(archive_url))
        return data, info["mtime"]

    def cleanup_startup(self):
        """Remove incomplete builds whose builder is gone (crash, restart)
        and stray partial files. Called at app startup."""
        if not os.path.isdir(self.root):
            return
        for key in os.listdir(self.root):
            d = self._dir(key)
            if not os.path.isdir(d):
                continue
            pid = self._read_lock_pid(key)
            builder_alive = pid is not None and os.path.exists("/proc/%d" % pid)
            if not self._is_ready(key) and not builder_alive:
                shutil.rmtree(d, ignore_errors=True)
                continue
            if builder_alive:
                continue
            for part in (self._tar_path(key) + ".part",
                         self._index_path(key) + ".part"):
                try:
                    os.unlink(part)
                except OSError:
                    pass

    # -- building ------------------------------------------------------------
    def _is_ready(self, key):
        return (os.path.exists(self._tar_path(key))
                and os.path.exists(self._index_path(key)))

    def _build(self, archive_url, key):
        d = self._dir(key)
        os.makedirs(d, exist_ok=True)
        self._acquire_lock(key)
        try:
            if self._is_ready(key):
                return  # lost the race to another worker: it built it
            self._remove_parts(key)
            src = self._download(archive_url, key)
            try:
                self._decompress(key, archive_url, src)
                self._write_index(key, archive_url)
            finally:
                try:
                    os.unlink(src)
                except OSError:
                    pass
        except BaseException:
            # A failed build (caps, fetch error, corrupt tar) must not
            # leave an un-indexed multi-gigabyte data.tar behind.
            shutil.rmtree(d, ignore_errors=True)
            raise
        finally:
            self._release_lock(key)

    def _download(self, archive_url, key):
        """Fetch the archive into the cache dir; returns its path. The
        source may be a tree URL or, for nested archives, a member URL
        served from an outer archive's cache. The downloaded body is
        capped at archive_max_download: it is the possibly transfer-decoded
        payload, which for 'AddEncoding gzip' servers is already the full
        plain tar. Fetch failures surface as ArchiveCacheError so every
        consumer (/list, /member, compare) answers with a clean error
        instead of a 500."""
        dest = os.path.join(self._dir(key), "archive.src")
        try:
            data = fetch_content(archive_url, self.config,
                                 self.config.archive_max_download)
        except TreeFetchError as e:
            raise ArchiveCacheError(str(e), e.status)
        with open(dest + ".part", "wb") as f:
            f.write(data)
        os.replace(dest + ".part", dest)
        return dest

    def _decompress(self, key, archive_url, src):
        """Produce the plain data.tar from the downloaded file, enforcing
        the uncompressed-size cap (archive-bomb guard).

        The compression is chosen by SNIFFING the bytes, not the URL
        suffix: a server with 'AddEncoding gzip .gz' delivers a .tar.gz
        already transfer-decoded, so the downloaded file IS the plain tar
        (observed: web.tar.gz, 153 MB decoded body for a 29 MB file).
        Anything that is not gzip/xz/bzip2 is taken as a plain tar and
        validated during indexing (a non-tar raises there with a clean
        400)."""
        with open(src, "rb") as f:
            magic = f.read(6)
        if magic[:2] == b"\x1f\x8b":
            opener = gzip.open
        elif magic == b"\xfd7zXZ\x00":
            opener = lzma.open
        elif magic[:3] == b"BZh":
            opener = bz2.open
        else:
            opener = None  # already a plain tar
        tar_part = self._tar_path(key) + ".part"
        if opener is None:
            size = os.path.getsize(src)
            if size > self.config.archive_max_uncompressed:
                raise ArchiveCacheError(
                    "Archive exceeds the %d byte uncompressed cap"
                    % self.config.archive_max_uncompressed, 413)
            shutil.copyfile(src, tar_part)
        else:
            with opener(src, "rb") as inp, open(tar_part, "wb") as out:
                total = 0
                while True:
                    chunk = inp.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.config.archive_max_uncompressed:
                        raise ArchiveCacheError(
                            "Archive decompresses beyond the %d byte cap"
                            % self.config.archive_max_uncompressed, 413)
                    out.write(chunk)
        os.replace(tar_part, self._tar_path(key))

    def _write_index(self, key, archive_url):
        """Index the plain tar: member -> (data offset, size, mtime, type).
        Streaming mode gives offset_data for every member."""
        members = {}
        count = 0
        try:
            tar = tarfile.open(self._tar_path(key), mode="r|")
        except tarfile.TarError as e:
            raise ArchiveCacheError("Not a valid tar archive: %s" % e, 400)
        with tar:
            for m in tar:
                name = normalized_member_name(m.name)
                if not name:
                    continue
                count += 1
                if count > self.config.archive_max_members:
                    raise ArchiveCacheError(
                        "Archive exceeds the member-count cap (%d members)"
                        % self.config.archive_max_members, 413)
                if m.isdir():
                    mtype = TYPE_DIR
                elif m.issym():
                    mtype = TYPE_LINK
                elif m.isreg():
                    mtype = TYPE_FILE
                else:
                    mtype = TYPE_OTHER
                members[name] = {
                    "offset": m.offset_data,
                    "size": m.size,
                    "mtime": int(m.mtime),
                    "type": mtype,
                    "linkname": (normalized_member_name(m.linkname)
                                 if m.issym() else None),
                }
        index = {"url": archive_url, "built": time.time(), "members": members}
        part = self._index_path(key) + ".part"
        with open(part, "w", encoding="utf-8") as f:
            json.dump(index, f)
        os.replace(part, self._index_path(key))

    def _load_index(self, key):
        with open(self._index_path(key), encoding="utf-8") as f:
            return json.load(f)

    # -- locking ---------------------------------------------------------------
    def _acquire_lock(self, key):
        lock = self._lock_path(key)
        deadline = time.time() + self.lock_timeout
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                return
            except FileExistsError:
                pass
            pid = self._read_lock_pid(key)
            if pid is not None and not os.path.exists("/proc/%d" % pid):
                # Dead builder (crash, container restart): steal the lock.
                try:
                    os.unlink(lock)
                except OSError:
                    pass
                continue
            if time.time() > deadline:
                raise ArchiveCacheError(
                    "Timed out waiting for another worker to cache the "
                    "archive", 503)
            time.sleep(0.5)

    def _release_lock(self, key):
        try:
            os.unlink(self._lock_path(key))
        except OSError:
            pass

    def _read_lock_pid(self, key):
        try:
            with open(self._lock_path(key)) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    # -- bookkeeping ------------------------------------------------------------
    def _touch(self, key):
        try:
            with open(self._atime_path(key), "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass

    def _read_atime(self, key):
        try:
            with open(self._atime_path(key)) as f:
                return float(f.read().strip())
        except (OSError, ValueError):
            try:
                return os.path.getmtime(self._dir(key))
            except OSError:
                return 0.0

    def _remove_parts(self, key):
        for part in (self._tar_path(key) + ".part",
                     self._index_path(key) + ".part",
                     os.path.join(self._dir(key), "archive.src"),
                     os.path.join(self._dir(key), "archive.src.part")):
            try:
                os.unlink(part)
            except OSError:
                pass

    def _evict(self, keep=None):
        """Bound the cache: drop archives past the TTL, then oldest-access
        first until under the total-size cap. Whole per-archive dirs go.
        ``keep`` is never evicted (the archive that triggered this run)."""
        now = time.time()
        entries = []
        for key in os.listdir(self.root):
            if key == keep:
                continue
            d = self._dir(key)
            tar = self._tar_path(key)
            if not os.path.isdir(d) or not os.path.exists(tar):
                continue
            at = self._read_atime(key)
            if now - at > self.config.archive_ttl:
                shutil.rmtree(d, ignore_errors=True)
                continue
            entries.append((at, key, os.path.getsize(tar)))
        total = sum(size for _, _, size in entries)
        if total <= self.config.archive_cache_max:
            return
        for at, key, size in sorted(entries):
            if total <= self.config.archive_cache_max:
                break
            shutil.rmtree(self._dir(key), ignore_errors=True)
            total -= size
