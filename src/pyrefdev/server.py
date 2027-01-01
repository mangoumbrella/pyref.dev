"""The pyref.dev web server, as a bare ASGI application.

There is deliberately no web framework here. The service runs for months on a
small host, and its resident memory is dominated by what gets imported: the
handful of routes below do not justify the tens of MB a framework costs.
"""

import asyncio
import functools
import html
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

import pyrefdev
from pyrefdev import mapping


# A short term matches most of the index. Everything past the best-ranked few
# hundred is noise to a reader, and rendering it all would cost hundreds of MB.
MAX_SEARCH_RESULTS = 500

# How many results the search page shows before "Show more" is clicked.
_VISIBLE_RESULTS = 10

# Nothing is disallowed: crawlers have to fetch a search page to see whether it
# is marked noindex.
_ROBOTS_TXT = "User-agent: *\nDisallow:\n"

# Browsers and crawlers request these unprompted. Without their own route they
# are treated as symbols, and each one costs a search of the whole index.
# iOS also asks for sized variants, such as /apple-touch-icon-120x120.png.
_ICON_PATH = re.compile(r"/favicon\.ico|/apple-touch-icon[-\w]*\.png")

_STATIC_DIR = Path("static")
_TEMPLATE_DIR = Path("templates")

# Templates are plain HTML with `{{ name }}` placeholders, filled in by
# `_render`. Loops and conditionals are done in Python below: a template engine
# would be the largest single import in this process.
_PLACEHOLDER = re.compile(r"\{\{ (\w+) \}\}")

# For search pages with nothing to show. They would be read as soft 404s, and
# they echo whatever text a link puts in the URL, which invites spam.
_NOINDEX = '<meta name="robots" content="noindex">'

_RESULT_ITEM = """\
<li class="result-item{hidden}">
    <a href="{url}" class="result-symbol">{symbol}</a>
    <button class="copy-button" onclick="copyToClipboard('pyref.dev/{symbol}')" title="Copy pyref.dev link" aria-label="Copy pyref.dev link">
        <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
            <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
        </svg>
    </button>
</li>
"""

_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}

# Scanning the index for a short term takes seconds. A single worker keeps that
# off the event loop, so redirects stay fast, while bounding searches to one at
# a time: concurrent ones would multiply the memory they hold.
_search_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="search")

# Searches beyond this many in flight are turned away rather than queued, so a
# burst of slow ones cannot pile up without bound.
_MAX_PENDING_SEARCHES = 16
_pending_searches = 0

_TRUTHY = {"1", "true", "on", "yes"}

# Resolve the backend at import so the service log records which one is in
# use before any request arrives.
_backend_name = mapping.backend().name
print(
    f"pyref.dev serving {mapping.symbol_count():,} symbols "
    f"via the {_backend_name} backend",
    flush=True,
)
if _backend_name != "sqlite":
    print(
        f"WARNING: no usable index at {mapping.index_path()}, falling back to "
        "loading every mapping module (~420MB). Run `pyrefdev-indexer build-index`.",
        flush=True,
    )


Response = tuple[int, list[tuple[bytes, bytes]], bytes]


def _html(body: str) -> Response:
    return 200, [(b"content-type", b"text/html; charset=utf-8")], body.encode()


def _text(status: int, body: str) -> Response:
    return status, [(b"content-type", b"text/plain; charset=utf-8")], body.encode()


def _redirect(url: str) -> Response:
    location = quote(url, safe=":/%#?=@[]!$&'()*+,;")
    return 307, [(b"location", location.encode("latin-1"))], b""


def _render(template: str, **values: str) -> Response:
    """Fill a template's placeholders with `values`, which must be escaped."""
    source = (_TEMPLATE_DIR / template).read_text(encoding="utf-8")
    return _html(_PLACEHOLDER.sub(lambda match: values[match.group(1)], source))


def _package_label(package: str) -> str:
    return "Standard Library" if package == "python" else html.escape(package)


@functools.cache
def _package_options() -> str:
    """The package dropdown's options. Cached: it is ~2000 rows on every page."""
    return "\n".join(
        f'<option value="{html.escape(package)}">{_package_label(package)}</option>'
        for package in mapping.package_names()
    )


def _index_page() -> Response:
    return _render(
        "index.html",
        # Strip the git hash.
        version=html.escape(pyrefdev.__version__.split("+")[0]),
        python_version=".".join(str(part) for part in sys.version_info[:3]),
        package_options=_package_options(),
    )


def _results_section(symbol: str, package: str, found: mapping.SearchResults) -> str:
    if not symbol:
        return ""
    quoted = f"&ldquo;{html.escape(symbol)}&rdquo;"
    shown = len(found.results)
    count = (
        f'<span class="count">{found.total:,}</span> '
        f"result{'' if found.total == 1 else 's'} for {quoted}"
    )
    if package:
        label = _package_label(package)
        if package_url := mapping.package_url(package):
            label = (
                f'<a href="{html.escape(package_url)}" target="_blank" '
                f'rel="noopener noreferrer">{label}</a>'
            )
        count += f" in {label}"
    if found.total > shown:
        count += f", showing the best {shown:,}"
    parts = [f'<div class="results-count">{count}</div>']
    if not found.results:
        parts.append(
            f'<div class="no-results">No symbols found matching {quoted}</div>'
        )
        return "\n".join(parts)

    parts.append('<div class="results-list"><ul class="results-columns">')
    parts.extend(
        _RESULT_ITEM.format(
            hidden=" hidden-result" if position >= _VISIBLE_RESULTS else "",
            url=html.escape(result.url),
            symbol=html.escape(result.symbol),
        )
        for position, result in enumerate(found.results)
    )
    parts.append("</ul>")
    if shown > _VISIBLE_RESULTS:
        parts.append(
            '<div class="show-more-container">'
            '<button class="show-more-button" onclick="showMoreResults()">'
            f"Show {shown - _VISIBLE_RESULTS:,} more results"
            "</button></div>"
        )
    parts.append("</div>")
    return "\n".join(parts)


def _search_page(symbol: str, package: str, found: mapping.SearchResults) -> Response:
    options = _package_options()
    if package:
        value = f'<option value="{html.escape(package)}"'
        options = options.replace(f"{value}>", f"{value} selected>", 1)
    return _render(
        "search.html",
        title=f"Search: {html.escape(symbol)}" if symbol else "Search",
        robots="" if found.results else _NOINDEX,
        symbol=html.escape(symbol),
        package_options=options,
        results=_results_section(symbol, package, found),
    )


async def _search(symbol: str, package: str, lucky: bool) -> Response:
    global _pending_searches
    if not symbol:
        if lucky:
            return _redirect(mapping.random_url())
        return _search_page("", package, mapping.SearchResults(results=[], total=0))

    if _pending_searches >= _MAX_PENDING_SEARCHES:
        return _text(503, "Too many searches in progress, please retry shortly.")
    limit = 1 if lucky else MAX_SEARCH_RESULTS
    _pending_searches += 1
    try:
        found = await asyncio.get_running_loop().run_in_executor(
            _search_executor, mapping.search, symbol, package, limit
        )
    finally:
        _pending_searches -= 1
    if lucky and found.results:
        return _redirect(found.results[0].url)
    return _search_page(symbol, package, found)


def _lookup(symbol: str, lucky: bool) -> Response:
    if url := mapping.lookup(symbol):
        return _redirect(url)
    query = {"symbol": symbol}
    if lucky:
        query["lucky"] = "true"
    return _redirect("/is?" + urlencode(query))


def _static(name: str, headers: dict[bytes, bytes]) -> Response:
    path = _STATIC_DIR / name
    # `name` comes from the URL. Only plain files directly inside the directory
    # are served, so it cannot be used to climb out.
    if "/" in name or "\\" in name or name.startswith(".") or not path.is_file():
        return _text(404, "Not Found")
    stat = path.stat()
    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'.encode()
    modified = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(stat.st_mtime))
    response_headers = [
        (
            b"content-type",
            _CONTENT_TYPES.get(path.suffix, "application/octet-stream").encode(),
        ),
        (b"etag", etag),
        (b"last-modified", modified.encode()),
    ]
    if headers.get(b"if-none-match") == etag:
        return 304, response_headers, b""
    return 200, response_headers, path.read_bytes()


async def _respond(scope) -> Response:
    if scope["method"] not in ("GET", "HEAD"):
        return _text(405, "Method Not Allowed")
    path = scope["path"]
    query = parse_qs(scope["query_string"].decode("latin-1"), keep_blank_values=True)

    def param(name: str) -> str:
        return query.get(name, [""])[-1]

    lucky = param("lucky").lower() in _TRUTHY
    if path == "/":
        return _index_page()
    if path == "/robots.txt":
        return _text(200, _ROBOTS_TXT)
    if path == "/sitemap.xml":
        return _text(404, "Not Found")
    if _ICON_PATH.fullmatch(path):
        return _static("logo128.png", dict(scope["headers"]))
    if path == "/is":
        return await _search(param("symbol"), param("package"), lucky)
    if path.startswith("/static/"):
        return _static(path.removeprefix("/static/"), dict(scope["headers"]))
    symbol = path[1:]
    if "/" in symbol:
        return _text(404, "Not Found")
    return _lookup(symbol, lucky)


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return

    status, headers, body = await _respond(scope)
    headers.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send(
        {
            "type": "http.response.body",
            "body": b"" if scope["method"] == "HEAD" else body,
        }
    )
