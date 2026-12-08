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
        # The decompressors are not Recommends of the diffoscope package
        # but are required for archive comparisons (tar.xz is the layout
        # of our result trees).
        && apt-get install -y --no-install-recommends \
               diffoscope xz-utils bzip2 zstd file unzip \
        && rm -rf /var/lib/apt/lists/*; \
    fi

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
