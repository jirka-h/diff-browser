# Diff Browser

A two-panel web file browser for comparing directory trees over HTTP:
point it at a results tree served by any autoindex-style file server and
browse two runs side by side, filter and sort them, diff any two files,
and compare images with overlays. Built for kernel-performance result
trees, useful for any tree of report/log directories.

## Features

- **Two-panel browsing** of one results tree, with per-panel navigation
  history, sticky or per-directory mc-style filters (wildcards supported),
  and clickable sort columns (name, file size, changed date; directories
  always group on top).
- **UUID mirroring**: paths containing a run UUID can copy the other
  panel's sub-structure ("Apply Structure"), with graceful fallback when a
  subdirectory does not exist on the other side.
- **Built-in text diff** (stdlib difflib, side by side) as the default
  Compare action, with an optional external diff service backend.
- **Rich comparison via diffoscope** (optional): in-depth comparison of
  archives, images and compressed files. Large pairs (two
  `RawData.tar.xz`) run as a background job with a self-refreshing
  waiting page; finished reports are cached. Selecting two archives and
  hitting Compare routes to it automatically.
- **In-archive browsing**: double-click a `RawData.tar.xz` in either
  panel to browse its member tree (listings served from a server-side
  index of the decompressed tar; members fetched by seek). All panel
  features work inside: filters, sorting, reload, `..`, UUID-mirroring,
  Sync. Compare two members across panels (text, images, right-click for
  diffoscope); `.gz` members decompress on double-click. Copy/shortlink
  buttons are disabled inside archives (member URLs rot after cache
  eviction).
- **Image comparison**: side-by-side, vertical, or overlay layout with
  opacity, scale and drag alignment.
- **Content-normalization proxy** (`/view`): logs render as plain text,
  `.gz` artifacts decompress, regardless of the tree server's MIME rules.
- **Optional URL shortener** for shareable rich-text links; buttons hide
  when it is not configured.
- **File metadata** in listings (size, changed date) scraped from the
  directory index, with no extra requests.

## Architecture

The Diff Browser is a stateless orchestration layer, deliberately *not* a
file server. The tree stays the data plane:

- the tree server (Apache mod_autoindex tested) serves directory indexes,
  raw files, images and archives, and remains the owner of permanent,
  shareable URLs;
- the app serves only derived views: JSON listings, text diffs, image
  comparisons, normalized views and (optionally) decompressed payloads.

Everything user-specific lives in the URL (`?base=...&target=...`), so
any view is shareable and the app holds no session state.

## Results tree server

You need an HTTP server exposing your tree with directory listings.
Apache httpd with mod_autoindex is the tested configuration; see
[`contrib/apache-results-tree.conf.example`](contrib/apache-results-tree.conf.example)
for the rules the reference deployment uses (plain-text logs,
`AddEncoding gzip .gz`, `HTMLTable` listings). Other autoindex servers
may work but the listing scraper currently understands the Apache table
format (contributions welcome).

For HTTPS trees behind a private CA, set `REQUESTS_CA_BUNDLE` (honored
natively by the HTTP client).

## Quickstart

```console
$ pip install .            # or: pip install -e . for development
$ export DIFF_BROWSER_TREE_URL=https://example.com/results/
$ python -m diff_browser   # development server on http://127.0.0.1:5000
```

Open http://127.0.0.1:5000/ and browse. For anything beyond a quick look,
run it under gunicorn (see Deployment).

## Configuration

All settings are environment variables, optionally loaded from a `.env`
file in the working directory (see [`.env.example`](.env.example)).

| Variable | Default | Meaning |
|---|---|---|
| `DIFF_BROWSER_TREE_URL` | (required) | Base URL of the results tree |
| `DIFF_BROWSER_DIFF_BACKEND` | `builtin` | `builtin`, `external` or `diffoscope` |
| `DIFF_BROWSER_EXTERNAL_DIFF_URL` | unset | Diff web service handed `?url1=&url2=` (backend `external`) |
| `DIFF_BROWSER_SHORTENER_URL` | unset | Shortener form API; unset hides short-link buttons |
| `DIFF_BROWSER_VIEW_PROXY` | `on` | `off` disables `/view` normalization |
| `DIFF_BROWSER_EXTRA_TEXT_EXTENSIONS` | unset | Deployment-specific extra extensions served as plain text (comma-separated); unknown extensions are content-sniffed (text renders, binaries download), and `.xml` renders natively as `application/xml` |
| `DIFF_BROWSER_FETCH_TIMEOUT` | `10` | Seconds for tree fetches |
| `DIFF_BROWSER_VIEW_MAX_BYTES` | `52428800` | Cap for proxied files |
| `DIFF_BROWSER_DIFF_MAX_BYTES` | `5242880` | Cap per diff input |
| `DIFF_BROWSER_DIFF_MAX_LINES` | `10000` | Line cap for rendered diffs |
| `DIFF_BROWSER_CACHE_DIR` | temp dir | Cache for derived content |
| `DIFF_BROWSER_DIFFOSCOPE_PATH` | `diffoscope` | diffoscope binary |
| `DIFF_BROWSER_DIFFOSCOPE_TIMEOUT` | `1800` | Seconds for one diffoscope job |
| `DIFF_BROWSER_DIFFOSCOPE_MAX_BLOCK_LINES` | `0` | Lines per diff block in reports (0 = diffoscope's default 1024, which elides large blocks) |
| `DIFF_BROWSER_DIFFOSCOPE_ARCHIVE_SAVED_LINES` | `20` | Lines saved per diff block for whole-archive comparisons; keeps wide per-CPU logs from dominating |
| `DIFF_BROWSER_DIFFOSCOPE_EXCLUDE` | unset | Comma-separated member globs to exclude (e.g. huge sysfs snapshot archives embedded in result trees) |
| `DIFF_BROWSER_ARCHIVE_MAX_UNCOMPRESSED` | `2147483648` | Archive-bomb guard: decompressed size cap per archive |
| `DIFF_BROWSER_ARCHIVE_MAX_DOWNLOAD` | `536870912` | Cap on the downloaded (possibly transfer-decoded) archive body |
| `DIFF_BROWSER_ARCHIVE_MAX_MEMBERS` | `100000` | Member-count cap per archive (nested snapshot archives carry ~65k) |
| `DIFF_BROWSER_ARCHIVE_TTL` | `604800` | Seconds since last use before an archive is evicted |
| `DIFF_BROWSER_ARCHIVE_CACHE_MAX` | `10737418240` | Total archive-cache size cap (LRU) |

## Deployment

Three supported paths, all behind your favorite reverse proxy if you want
TLS or a shared hostname:

**systemd + gunicorn (user service)**: `pip install --user .`, then
install [`deploy/diff-browser.service`](deploy/diff-browser.service).

**Podman container**:

```console
$ podman build -t diff-browser .
$ podman run -d --name diff-browser -p 127.0.0.1:5001:5000 \
    -e DIFF_BROWSER_TREE_URL=https://example.com/results/ diff-browser
```

or as a quadlet, [`deploy/diff-browser.container`](deploy/diff-browser.container).
Build with `--build-arg WITH_DIFFOSCOPE=1` to include diffoscope.

**Apache httpd reverse proxy**:
[`deploy/httpd-reverse-proxy.conf`](deploy/httpd-reverse-proxy.conf)
proxies `/diff-browser/` to the app on `127.0.0.1:5001`, with a
`/diff-browser/health` probe.

## Security notes

- Every server-side fetch (`/diff`, `/view`) is constrained to the
  configured tree root: the app never fetches arbitrary URLs and cannot
  be used as an open proxy.
- `/view` and `/member` add `X-Content-Type-Options: nosniff`; unknown
  types are offered as downloads. Tree HTML (including `.gz` pages like
  `gallery.html.gz`) is redirected to its canonical tree URL instead of
  proxied: HTML pages are compound documents driven by their own URL
  (the gallery is an autoindex scraper) and cannot render under the
  app's path. Archive-served HTML carries `Content-Security-Policy:
  sandbox` (member content has no canonical URL).
- Byte and line caps bound proxied and diffed content.
- The app itself implements no authentication; put it behind whatever
  access control protects your tree (it is read-only by design, but it
  does render tree content).

## Development

```console
$ pip install -e .[dev]
$ python -m unittest discover -s tests   # or: pytest
$ ruff check diff_browser tests
```

The parser tests run against sanitized real listing fixtures, including
the `./`-prefixed hrefs Apache produces for names containing `:`.

## License

[MIT](LICENSE)
