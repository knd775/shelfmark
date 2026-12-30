"""Personal shelf pairing, ownership and deferred delivery."""

from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask

from shelfmark.core import grimmory_shelves as gs
from shelfmark.core.models import DownloadTask
from shelfmark.core.user_db import UserDB, get_users_db_path


@pytest.fixture
def accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GRIMMORY_PAIR_ORIGIN", "https://books.example")
    db = UserDB(get_users_db_path())
    db.initialize()
    db.create_user("reader")
    db.create_user("admin", role="admin")
    app = Flask(__name__)
    app.secret_key = b"test-only"
    with patch.object(gs.threading, "Thread"):
        gs.register(app, lambda f: f)
    with closing(gs._db()) as conn:
        yield app.test_client(), conn


SHELVES = [
    {"id": 1, "userId": 7, "name": "Requested", "publicShelf": False},
    {"id": 2, "userId": 7, "name": "Move", "publicShelf": False},
    {"id": 3, "userId": 7, "name": "Public", "publicShelf": True},
    {"id": 4, "userId": 8, "name": "Move", "publicShelf": False},
]


def test_session_pairing_and_private_selection(accounts) -> None:
    client, db = accounts
    url = "/api/grimmory/shelves"
    headers = {"X-Shelfmark": "shelves"}
    assert client.post(url, json={}, headers=headers).status_code == 403
    with client.session_transaction() as session:
        session["db_user_id"] = 1
    assert client.post(url, json={}).status_code == 403
    tokens = {"accessToken": "short", "refreshToken": "sensitive"}
    with patch.object(
        gs,
        "_api",
        side_effect=[
            {"state": "state"},
            {"code": "authorization"},
            tokens,
            {"id": 7, "username": "reader"},
        ],
    ) as api:
        start = client.post(url, json={"action": "start"}, headers=headers)
        assert start.json["url"] == "https://books.example/pair/shelfmark"
        assert set(start.json) == {"enabled", "url", "challenge", "state", "nonce"}
        callback = "/api/grimmory/oauth2-callback?ticket=" + "a" * 43
        other = client.application.test_client()
        with other.session_transaction() as session:
            session["db_user_id"] = 1
        assert other.get(callback).location == "/#grimmory-failed"
        with client.session_transaction() as session:
            session["db_user_id"] = 2
        assert client.get(callback).location == "/#grimmory-failed"
        with client.session_transaction() as session:
            session["db_user_id"] = 1
        assert client.get(callback).location == "/#grimmory-linked"
        assert client.get(callback).location == "/#grimmory-failed"
        assert api.call_args_list[1].kwargs["body"] == {"ticket": "a" * 43, "state": "state"}
        assert (
            api.call_args_list[2].kwargs["body"]["redirectUri"]
            == "https://books.example/pair/oauth2-callback"
        )
    assert b"sensitive" not in gs._link(db, 1)["refresh"]
    assert gs._link(db, 2) is None
    with patch.object(gs, "_api", side_effect=[tokens, SHELVES] * 3):
        for invalid in (3, 4):
            assert (
                client.post(
                    url, json={"action": "save", "selected": [invalid]}, headers=headers
                ).status_code
                == 502
            )
        saved = client.post(
            url, json={"action": "save", "selected": [1, 2], "user_id": 2}, headers=headers
        )
        assert saved.json["selected"] == [1, 2]
        assert [s["id"] for s in saved.json["options"]] == [1, 2]
        assert "sensitive" not in saved.text


def test_fulfilled_by_admin_and_delayed_scan(accounts, tmp_path: Path) -> None:
    _, db = accounts
    db.execute("""INSERT INTO download_requests(id,user_id,content_type,request_level,policy_mode,book_data)
        VALUES(9,1,'ebook','book','manual','{}')""")
    db.execute(
        "INSERT INTO grimmory_links VALUES(1,?,7,'reader',?,'[1,2]')",
        (gs.origin(), gs._cipher(1).encrypt(b"original")),
    )
    path = tmp_path / "book.epub"
    path.write_bytes(b"abcdef")
    task = DownloadTask(task_id="a", source="prowlarr", title="book", user_id=2, request_id=9)
    gs.enqueue(task, 4, path)
    gs.enqueue(task, 4, path)
    jobs = db.execute("SELECT * FROM grimmory_delivery").fetchall()
    assert len(jobs) == 1 and jobs[0]["user_id"] == 1
    tokens = {"accessToken": "reader-access", "refreshToken": "rotated"}
    with patch.object(gs, "_api", side_effect=[tokens, SHELVES, []]) as api:
        gs._deliver(db, 1)
        assert api.call_args_list[0].kwargs["body"] == {"refreshToken": "original"}
    assert db.execute("SELECT attempt FROM grimmory_delivery").fetchone()[0] == 1
    db.execute("UPDATE grimmory_delivery SET due=0")
    books = [
        {"id": i, "libraryId": lib, "primaryFile": {"fileSizeKb": 0}}
        for i, lib in [(4, 5), (5, 4), (6, 4)]
    ]
    with (
        patch.object(gs, "_api", side_effect=[tokens, SHELVES, books, [{"id": 6}]]) as api,
        patch.object(gs, "get_session") as network,
    ):
        file = network.return_value.get.return_value.__enter__.return_value
        file.status_code = 200
        file.iter_content.side_effect = [[b"abcdef"], [b"abcdef"], [b"abcdeg"], [b"abc", b"def"]]
        assert gs._find_book("reader-access", books, jobs[0]) is None
        gs._deliver(db, 1)
        assert api.call_args_list[0].kwargs["body"] == {"refreshToken": "rotated"}
        api.assert_called_with(
            "/api/v1/books/shelves",
            "reader-access",
            {"bookIds": [6], "shelvesToAssign": [1, 2], "shelvesToUnassign": []},
        )
    assert not db.execute("SELECT * FROM grimmory_delivery").fetchall()
    gs.enqueue(task, 4, path)
    gs._settings(db, 1, {"action": "disconnect"})
    assert not db.execute("SELECT * FROM grimmory_delivery").fetchall()
    assert not gs._link(db, 1)
