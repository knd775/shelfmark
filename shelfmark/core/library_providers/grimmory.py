"""Read ebook ownership from the libraries visible to the saved Grimmory account."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from shelfmark.core.config import config
from shelfmark.core.library_providers import LibraryEntry, setting
from shelfmark.core.text_match import isbn_variants, tokens
from shelfmark.download.network import get_session
from shelfmark.download.outputs.booklore import booklore_login, build_booklore_config

if TYPE_CHECKING:
    from collections.abc import Mapping


def _entry(book: dict[str, Any]) -> LibraryEntry | None:
    files = [book.get("primaryFile") or {}, *(book.get("alternativeFormats") or [])]
    if not any(f.get("bookType") in {"EPUB", "PDF", "AZW3", "MOBI", "FB2", "CBX"} for f in files):
        return None
    meta = book.get("metadata") or {}
    title = meta.get("title") or book.get("title")
    if not title:
        return None
    authors = meta.get("authors") or []
    series = meta.get("seriesName")
    title_words = frozenset(tokens(title))
    context = frozenset(tokens(" ".join([*authors, series or ""])))
    ids = {
        "hardcoverBookId": "hardcover",
        "googleId": "googlebooks",
        "openlibraryId": "openlibrary",
    }
    return LibraryEntry(
        tokens=title_words | context,
        title_tokens=title_words,
        context_tokens=context,
        isbns=isbn_variants(meta.get("isbn10")) | isbn_variants(meta.get("isbn13")),
        asins=frozenset([meta["asin"]]) if meta.get("asin") else frozenset(),
        external_ids=frozenset(
            (name, str(meta[key])) for key, name in ids.items() if meta.get(key)
        ),
        item_id=str(book["id"]),
        title=title,
        author=authors[0] if authors else None,
        series_name=series,
        series_index=meta.get("seriesNumber") if series else None,
    )


class GrimmoryLibrary:
    name = "grimmory"
    display_name = "Grimmory"
    content_types = frozenset({"ebook"})

    def __init__(self, overrides: Mapping[str, Any] | None = None) -> None:
        self._overrides = overrides

    def is_enabled(self) -> bool:
        return bool(setting(config, "LIBRARY_CHECK_GRIMMORY_ENABLED", False, self._overrides))

    def describe(self) -> str:
        return self.display_name

    def fingerprint(self) -> object:
        return config.get("BOOKLORE_HOST"), config.get("BOOKLORE_USERNAME")

    def fetch_entries(self) -> list[LibraryEntry]:
        # Never send the stored password to a URL supplied by a test-button payload.
        credentials = {
            k: config.get(k) for k in ("BOOKLORE_HOST", "BOOKLORE_USERNAME", "BOOKLORE_PASSWORD")
        }
        client = build_booklore_config({**credentials, "BOOKLORE_DESTINATION": "bookdrop"})
        token = booklore_login(client)
        response = get_session().get(
            f"{client.base_url}/api/v1/books",
            params={"stripForListView": "false", "withDescription": "false"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            verify=client.verify_tls,
        )
        response.raise_for_status()
        books = response.json()
        if not isinstance(books, list):
            msg = "Unexpected Grimmory books response"
            raise TypeError(msg)
        return [entry for book in books if (entry := _entry(book)) is not None]
