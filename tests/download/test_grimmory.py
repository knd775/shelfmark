"""Grimmory library matching and post-extraction review policy."""

from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from shelfmark.core.library_index import book_matches_entries
from shelfmark.core.library_providers.grimmory import GrimmoryLibrary, _entry
from shelfmark.core.models import DownloadTask
from shelfmark.download.outputs import booklore
from shelfmark.metadata_providers import BookMetadata


def test_ownership_by_author_title_and_isbn() -> None:
    item = {
        "id": 1,
        "primaryFile": {"bookType": "EPUB"},
        "metadata": {
            "title": "The Left Hand of Darkness",
            "authors": ["Ursula K. Le Guin"],
            "isbn13": "9781101665398",
        },
    }
    entry = _entry(item)
    assert entry
    assert book_matches_entries(
        BookMetadata("hardcover", "123", entry.title, authors=["Ursula K. Le Guin"]), [entry]
    )
    assert book_matches_entries(
        BookMetadata("hardcover", "456", "Other edition", isbn_13="9781101665398"), [entry]
    )
    assert not book_matches_entries(
        BookMetadata("hardcover", "456", "Other novel", authors=["Ursula Le Guin"]), [entry]
    )
    assert not _entry({**item, "primaryFile": {"bookType": "AUDIOBOOK"}})
    assert not _entry({**item, "primaryFile": None, "isPhysical": True})
    assert _entry(
        {
            **item,
            "primaryFile": {"bookType": "AUDIOBOOK"},
            "alternativeFormats": [{"bookType": "PDF"}],
        }
    )


def test_library_reads_only_saved_server() -> None:
    settings = {
        "BOOKLORE_HOST": "http://local",
        "BOOKLORE_USERNAME": "reader",
        "BOOKLORE_PASSWORD": "test",
    }
    module = "shelfmark.core.library_providers.grimmory"
    with (
        patch(module + ".config", settings),
        patch(module + ".booklore_login", return_value="token"),
        patch(module + ".get_session") as session,
    ):
        session.return_value.get.return_value.json.return_value = []
        assert GrimmoryLibrary({"BOOKLORE_HOST": "http://other"}).fetch_entries() == []
        assert session.return_value.get.call_args.args[0] == "http://local/api/v1/books"


@pytest.mark.parametrize(
    ("policy", "names", "marked", "review"),
    [
        ("never", ["one.epub", "two.epub"], True, False),
        ("packs", ["one.epub"], False, False),
        ("packs", ["one.epub"], True, True),
        ("packs", ["one.epub", "two.epub"], False, True),
        ("packs", ["one.epub", "one.pdf"], False, False),
        ("multiple", ["one.epub", "one.pdf"], False, True),
        ("multiple", ["one.epub"], False, False),
    ],
)
def test_destination(
    tmp_path: Path, policy: str, names: list[str], marked: bool, review: bool
) -> None:
    for name in names:
        (tmp_path / name).write_bytes(b"test")
    task = DownloadTask(task_id="pack", source="prowlarr", title="Pack", multi_book=marked)
    cfg = booklore.BookloreConfig("http://local", "reader", "test", 1, 1, refresh_after_upload=True)
    with (
        patch(
            "shelfmark.download.postprocess.scan.get_supported_formats",
            return_value=["epub", "pdf"],
        ),
        patch.object(booklore, "build_booklore_config", return_value=cfg),
        patch.object(
            booklore.core_config.config,
            "get",
            side_effect=lambda key, default=None: (
                policy if key == "BOOKLORE_PACK_POLICY" else default
            ),
        ),
        patch.object(booklore, "booklore_login", return_value="token"),
        patch.object(booklore, "booklore_upload_file") as upload,
        patch("shelfmark.core.grimmory_shelves.enqueue") as enqueue,
        patch.object(booklore, "booklore_refresh_library") as refresh,
    ):
        result = booklore.process_booklore_output(tmp_path, task, Event(), lambda *_: None)
    assert result
    assert upload.call_count == len(names)
    assert enqueue.call_count == (0 if review else len(names))
    assert all(call.args[0].upload_to_bookdrop == review for call in upload.call_args_list)
    assert refresh.called != review
