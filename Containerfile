# Diff Browser container image.
#
# Build:  podman build -t diff-browser .
# Run:    podman run -p 127.0.0.1:5001:5000 \
#             -e DIFF_BROWSER_TREE_URL=https://example.com/results/ \
#             diff-browser
#
# diffoscope (the optional rich-compare backend) is not baked in by
# default: it pulls a large dependency tree. Build with
#   podman build --build-arg WITH_DIFFOSCOPE=1 -t diff-browser .
# to include it.

FROM python:3.12-slim

ARG WITH_DIFFOSCOPE=0
RUN if [ "$WITH_DIFFOSCOPE" = "1" ]; then \
        apt-get update \
        # None of these are pulled in by the diffoscope package itself
        # (its Recommends do not cover the comparators' tools), and the
        # slim base lacks them: decompressors for archive comparisons
        # (tar.xz is the layout of our result trees), xxd/sng so the hex
        # and PNG comparators do not fall back to worse output,
        # imagemagick for non-PNG image formats, binutils for ELF,
        # poppler-utils for PDF text, bsdtar for zip-style archives,
        # llvm for bitcode and its alternative object-file dumps.
        # Deliberately skipped as heavy and irrelevant for result trees:
        # ffmpeg, radare2.
        && apt-get install -y --no-install-recommends \
               diffoscope xz-utils bzip2 zstd file unzip \
               xxd sng imagemagick binutils poppler-utils libarchive-tools \
               llvm \
        && rm -rf /var/lib/apt/lists/*; \
    fi

# diffoscope (Debian 297 and PyPI 341 alike) crashes in linediff() when
# the character-level Wagner-Fischer diff returns no operations, which
# happens for lines that are identical after common-prefix/suffix
# stripping: zip(*[]) unpacks nothing and the ValueError kills the whole
# comparison (observed on a Schbench RawData.tar.xz pair). Guard the
# empty case: identical lines render without highlights, as they should.
# No-op when diffoscope is not installed (WITH_DIFFOSCOPE=0).
RUN python3 - <<'PATCH'
import os
path = "/usr/lib/python3/dist-packages/diffoscope/diff.py"
if os.path.exists(path):
    src = open(path).read()
    old = "    l1, l2 = zip(*linediff_simplify(linediff_wagnerfischer(s, t)))"
    new = ("    try:\n"
           "        l1, l2 = zip(*linediff_simplify(linediff_wagnerfischer(s, t)))\n"
           "    except ValueError:\n"
           "        l1, l2 = (), ()")
    assert src.count(old) == 1, "linediff patch anchor not found"
    open(path, "w").write(src.replace(old, new))
    print("diff.py patched")
PATCH

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY diff_browser ./diff_browser
RUN pip install --no-cache-dir . gunicorn

# --create-home: gunicorn's control server wants a writable directory
# under the user's home; without it the container logs a noisy (harmless)
# "Control server error: Permission denied" on every boot.
RUN useradd --system --create-home --uid 1001 diffbrowser
USER diffbrowser

ENV DIFF_BROWSER_CACHE_DIR=/tmp/diff-browser-cache
EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/health', timeout=3).status == 200 else 1)"

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "4", "--timeout", "120", "diff_browser.app:app"]
