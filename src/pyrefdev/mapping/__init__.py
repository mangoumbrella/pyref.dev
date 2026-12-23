"""Symbol lookup, served from a prebuilt SQLite index when one is available.

The per-package modules in this directory are the source of truth. Without an
index, lookups fall back to importing all of them.
"""

import dataclasses
import heapq
import importlib
import os
import random
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path


INDEX_FILENAME = "index.sqlite"

# Bump to invalidate existing indexes when the schema changes. The server
# refuses an index written with a different version.
SCHEMA_VERSION = 2

# FTS5's trigram tokenizer indexes three-character windows, so it cannot match a
# needle shorter than that. Those searches fall back to a scan.
_MIN_TRIGRAM_LENGTH = 3

_LIKE_ESCAPE = "\\"

# FTS5 allocates ~50KB per trigram in the phrase, so a 2000-character term
# costs over 100MB. Only this much of a term goes through the trigram index,
# which narrows the candidates to a handful; LIKE then checks the whole term.
_MAX_FTS_TERM_LENGTH = 16

# SQLite copies every page it reads into a per-connection cache, on top of the
# copy the OS page cache already holds and can drop under pressure. Keep the
# private copy small so the process's own footprint stays flat.
_CACHE_SIZE_KB = 512


@dataclasses.dataclass(frozen=True, kw_only=True)
class PackageInfo:
    version: str
    mapping: dict[str, str]


@dataclasses.dataclass(frozen=True, kw_only=True)
class SearchResult:
    symbol: str
    url: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class SearchResults:
    """The best-ranked matches, and how many symbols matched in total."""

    results: list[SearchResult]
    total: int


def index_path() -> Path:
    if override := os.environ.get("PYREFDEV_INDEX"):
        return Path(override)
    return Path(__file__).parent / INDEX_FILENAME


def _supported_packages() -> dict:
    # Imported on demand: building the ~2000 Package objects costs a few MB
    # that a server answering from the index never needs.
    from pyrefdev import config

    return config.SUPPORTED_PACKAGES


def load_package_mapping(package: str) -> PackageInfo | None:
    """Read one package's mapping from its module, bypassing any index."""
    try:
        module = importlib.import_module(f"pyrefdev.mapping.{package}")
    except ImportError:
        return None
    return PackageInfo(
        version=getattr(module, "VERSION"), mapping=getattr(module, "MAPPING")
    )


def load_mapping(
    verify_duplicates: bool,
) -> tuple[dict[str, str], dict[str, PackageInfo]]:
    """Load every package's mapping into memory. Costs ~420MB; prefer the index."""
    from pyrefdev.config import console

    mapping = {}
    packages = {}
    for package in _supported_packages():
        package_info = load_package_mapping(package)
        if package_info is None:
            console.warning(f"Missing mapping for {package}")
            continue
        if verify_duplicates:
            duplicates = set(mapping) & set(package_info.mapping)
            if duplicates:
                raise RuntimeError(
                    f"Found duplicated entries from {package}: {','.join(duplicates)}"
                )
        mapping.update(package_info.mapping)
        packages[package] = package_info
    return mapping, packages


def _display_symbol(key: str, url: str) -> str:
    """Prefer the URL fragment's spelling, which carries the real symbol casing."""
    fragment = url.partition("#")[2]
    return fragment if fragment.lower() == key.lower() else key


def _like_pattern(term: str) -> str:
    """A LIKE pattern matching `term` anywhere, with its wildcards escaped."""
    for character in (_LIKE_ESCAPE, "%", "_"):
        term = term.replace(character, _LIKE_ESCAPE + character)
    return f"%{term}%"


def _ranking_key(term: str) -> Callable[[str], tuple]:
    """Build the sort key that orders symbols matching `term`, best first.

    This runs once per matching symbol, which for a one-letter term is most of
    the index, so it avoids per-component work unless a component can match.
    """
    term_lower = term.lower()
    # Exact-case matches only outrank the rest when the term has an uppercase
    # letter to match on.
    cased = term != term_lower
    # A component never contains a dot, so a dotted term can only match the
    # whole symbol or a span of several components.
    dotted = "." in term_lower

    def key(symbol: str) -> tuple:
        lower = symbol.lower()
        num_components = symbol.count(".") + 1
        if lower == term_lower:
            exact_case = 0 if cased and symbol == term else 1
            return (0, 0, exact_case, num_components, len(symbol), symbol)
        if not dotted:
            lower_components = lower.split(".")
            if term_lower in lower_components:
                # Positions count from the right: the rightmost component is
                # usually the name the user is after.
                last = num_components - 1
                if cased:
                    exact = [
                        last - i
                        for i, component in enumerate(symbol.split("."))
                        if component == term
                    ]
                    if exact:
                        return (1, min(exact), 0, num_components, len(symbol), symbol)
                position = lower_components[::-1].index(term_lower)
                return (1, position, 1, num_components, len(symbol), symbol)
            found = lower.rfind(term_lower)
            if found >= 0:
                # The dots after the last occurrence count the components to
                # its right.
                position = lower.count(".", found)
                return (2, position, 0, num_components, len(symbol), symbol)
        return (3, 0, 0, num_components, len(symbol), symbol)

    return key


def _rank(
    term: str, matches: Iterable[tuple[str, str]], limit: int | None
) -> SearchResults:
    """Keep the `limit` best of `matches`, which are (key, url) pairs.

    The matches are consumed as a stream and only the current best `limit` are
    held, so memory does not grow with the number of matches.
    """
    key = _ranking_key(term)
    total = 0

    def ranked() -> Iterator[tuple[tuple, str]]:
        nonlocal total
        for symbol_key, url in matches:
            total += 1
            yield key(_display_symbol(symbol_key, url)), url

    if limit is None:
        best = sorted(ranked())
    else:
        best = heapq.nsmallest(limit, ranked())
    return SearchResults(
        results=[SearchResult(symbol=rank[-1], url=url) for rank, url in best],
        total=total,
    )


class _SqliteBackend:
    """Answers queries from the prebuilt index, holding no symbols in memory."""

    name = "sqlite"

    def __init__(self, path: Path):
        self._path = path
        # sqlite3 connections are single-threaded, and the server searches on a
        # worker thread, so each thread gets its own read-only handle.
        self._local = threading.local()

    @property
    def _connection(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(
                f"file:{self._path}?mode=ro", uri=True, check_same_thread=False
            )
            connection.execute(f"PRAGMA cache_size = -{_CACHE_SIZE_KB}")
            self._local.connection = connection
        return connection

    def schema_version(self) -> int | None:
        try:
            row = self._connection.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.Error:
            return None
        return int(row[0]) if row else None

    def lookup(self, symbol: str) -> str | None:
        for candidate in (symbol, symbol.lower()):
            row = self._connection.execute(
                "SELECT url FROM symbol WHERE key = ?", (candidate,)
            ).fetchone()
            if row is not None:
                return row[0]
        return None

    def search(self, term: str, package: str, limit: int | None) -> SearchResults:
        if len(term) >= _MIN_TRIGRAM_LENGTH:
            sql = (
                "SELECT s.key, s.url FROM symbol_fts f "
                "JOIN symbol s ON s.id = f.rowid WHERE f.key MATCH ?"
            )
            # A bare double quote would terminate the FTS string literal early.
            phrase = term[:_MAX_FTS_TERM_LENGTH].replace('"', '""')
            params: list[str] = [f'"{phrase}"']
            if len(term) > _MAX_FTS_TERM_LENGTH:
                sql += f" AND s.key LIKE ? ESCAPE '{_LIKE_ESCAPE}'"
                params.append(_like_pattern(term))
        else:
            sql = (
                "SELECT s.key, s.url FROM symbol s "
                f"WHERE s.key LIKE ? ESCAPE '{_LIKE_ESCAPE}'"
            )
            params = [_like_pattern(term)]
        if package:
            sql += " AND s.pypi = ?"
            params.append(package)
        cursor = self._connection.execute(sql, params)
        try:
            return _rank(term, cursor, limit)
        finally:
            cursor.close()

    def random_url(self) -> str:
        package = self._connection.execute(
            "SELECT pypi FROM package ORDER BY RANDOM() LIMIT 1"
        ).fetchone()[0]
        return self._connection.execute(
            "SELECT url FROM symbol WHERE pypi = ? ORDER BY RANDOM() LIMIT 1",
            (package,),
        ).fetchone()[0]

    def symbol_count(self) -> int:
        return self._connection.execute(
            "SELECT COALESCE(SUM(num_symbols), 0) FROM package"
        ).fetchone()[0]

    def package_names(self) -> list[str]:
        return [
            row[0]
            for row in self._connection.execute(
                "SELECT pypi FROM package ORDER BY rowid"
            )
        ]

    def package_url(self, package: str) -> str | None:
        row = self._connection.execute(
            "SELECT index_url FROM package WHERE pypi = ?", (package,)
        ).fetchone()
        return row[0] if row else None


class _ModuleBackend:
    """Fallback for installs with no prebuilt index. Loads every mapping module."""

    name = "modules"

    def __init__(self):
        self._mapping, self._packages = load_mapping(verify_duplicates=False)

    def lookup(self, symbol: str) -> str | None:
        return self._mapping.get(symbol) or self._mapping.get(symbol.lower())

    def search(self, term: str, package: str, limit: int | None) -> SearchResults:
        if package:
            package_info = self._packages.get(package)
            mapping = package_info.mapping if package_info else {}
        else:
            mapping = self._mapping
        term_lower = term.lower()
        matches = (
            (key, url) for key, url in mapping.items() if term_lower in key.lower()
        )
        return _rank(term, matches, limit)

    def random_url(self) -> str:
        package = random.choice(list(self._packages))
        return random.choice(list(self._packages[package].mapping.values()))

    def symbol_count(self) -> int:
        return len(self._mapping)

    def package_names(self) -> list[str]:
        return list(self._packages)

    def package_url(self, package: str) -> str | None:
        if package not in self._packages:
            return None
        return _supported_packages()[package].index_url


_backend: _SqliteBackend | _ModuleBackend | None = None
_backend_lock = threading.Lock()


def backend() -> _SqliteBackend | _ModuleBackend:
    global _backend
    if _backend is None:
        with _backend_lock:
            if _backend is None:
                _backend = _open_index(index_path()) or _ModuleBackend()
    return _backend


def _open_index(path: Path) -> _SqliteBackend | None:
    """The index at `path`, unless it is missing or from another schema."""
    if not path.exists():
        return None
    candidate = _SqliteBackend(path)
    return candidate if candidate.schema_version() == SCHEMA_VERSION else None


def lookup(symbol: str) -> str | None:
    """The documentation URL for a symbol, trying an exact then a lowercase match."""
    return backend().lookup(symbol)


def search(term: str, package: str = "", limit: int | None = None) -> SearchResults:
    """The symbols containing `term`, case-insensitively, best match first.

    Pass `limit` to keep only that many: an unlimited search for a short term
    returns most of the index.
    """
    return backend().search(term, package, limit)


def random_url() -> str:
    """A random documentation URL, weighting each package equally."""
    return backend().random_url()


def symbol_count() -> int:
    return backend().symbol_count()


def package_names() -> list[str]:
    """The packages that have symbols, in the order they are configured."""
    return backend().package_names()


def package_url(package: str) -> str | None:
    """The documentation root of a package, or None if it is not served."""
    return backend().package_url(package)
