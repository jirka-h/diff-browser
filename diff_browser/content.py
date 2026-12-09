# -*- coding: utf-8 -*-
"""Shared content sniffing: is a blob of bytes text?"""

SNIFF_BYTES = 8192


def sniff_is_text(data):
    """True when the bytes look like text: no NUL byte and valid UTF-8 in
    the sample. Extensionless sysfs/procfs snapshot members
    ('shmem_enabled', 'cpuinfo', ...) pass; binaries (NULs, invalid UTF-8)
    do not. Deterministic, no subprocess, no libmagic dependency: the only
    decision needed is text-or-download."""
    sample = data[:SNIFF_BYTES]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True

# How much of an identical file's content to embed in the "files are
# identical" pages (native /diff and the diffoscope notice).
EMBED_MAX_BYTES = 1024 * 1024
