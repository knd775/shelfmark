"""Personal Grimmory links and deferred delivery for direct library uploads."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import jsonify, redirect, request, session

from shelfmark.core.logger import setup_logger
from shelfmark.core.request_helpers import get_session_db_user_id
from shelfmark.core.user_db import get_users_db_path
from shelfmark.download.network import get_session

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from flask import Flask, Response

    from shelfmark.core.models import DownloadTask

logger = setup_logger(__name__)
# Serialize rotating refresh tokens per account, without holding a DB transaction over HTTP.
_locks = [threading.Lock() for _ in range(32)]
_wake = threading.Event()
_key: bytes


def _cipher(uid: int) -> Fernet:
    context = f"shelfmark/grimmory/{uid}/{origin()}".encode()
    return Fernet(base64.urlsafe_b64encode(hmac.digest(_key, context, "sha256")))


def origin() -> str:
    url = os.getenv("GRIMMORY_PAIR_ORIGIN", "").rstrip("/")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or url != f"https://{parts.netloc}"
    ):
        return ""
    return url


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(get_users_db_path(), timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _api(path: str, token: str = "", body: dict | None = None) -> Any:
    response = get_session().request(
        "GET" if body is None else "POST",
        origin() + path,
        json=body,
        headers={"Authorization": f"Bearer {token}"} if token else {},
        timeout=20,
        allow_redirects=False,
        verify=True,
    )
    if response.status_code not in (200, 201):
        logger.warning("Grimmory %s returned HTTP %d", path, response.status_code)
        raise ValueError("Grimmory request failed")
    return response.json()


def _link(db: sqlite3.Connection, uid: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM grimmory_links WHERE user_id=? AND origin=?", (uid, origin())
    ).fetchone()


def _access(db: sqlite3.Connection, link: sqlite3.Row) -> str:
    tokens = _api(
        "/api/v1/auth/refresh",
        body={"refreshToken": _cipher(link["user_id"]).decrypt(link["refresh"]).decode()},
    )
    updated = db.execute(
        "UPDATE grimmory_links SET refresh=? WHERE user_id=? AND refresh=?",
        (
            _cipher(link["user_id"]).encrypt(tokens["refreshToken"].encode()),
            link["user_id"],
            link["refresh"],
        ),
    )
    if not updated.rowcount:
        raise ValueError("Link changed")
    return tokens["accessToken"]


def _shelves(token: str, owner: int) -> list[dict]:
    return [
        {"id": s["id"], "name": s["name"]}
        for s in _api("/api/v1/shelves", token)
        if s.get("userId") == owner and not s.get("publicShelf")
    ]


def _start(db: sqlite3.Connection, uid: int) -> dict:
    verifier = secrets.token_urlsafe(32)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    state = _api("/api/v1/auth/oidc/state")["state"]
    nonce = secrets.token_urlsafe(32)
    # Bind the return to this Shelfmark login, even if another browser uses the same account.
    binding = secrets.token_urlsafe(32)
    session["grimmory_link"] = binding
    db.execute(
        "INSERT OR REPLACE INTO grimmory_pairing(user_id,origin,state,nonce,verifier,secret,expires) VALUES(?,?,?,?,?,?,?)",
        (
            uid,
            origin(),
            state,
            nonce,
            _cipher(uid).encrypt(verifier.encode()),
            hashlib.sha256(binding.encode()).digest(),
            time.time() + 240,
        ),
    )
    return {
        "url": origin() + "/pair/shelfmark",
        "state": state,
        "nonce": nonce,
        "challenge": challenge,
    }


def _finish(db: sqlite3.Connection, uid: int, ticket: str) -> None:
    pair = db.execute(
        "SELECT * FROM grimmory_pairing WHERE user_id=? AND origin=? AND expires>?",
        (uid, origin(), time.time()),
    ).fetchone()
    binding = session.get("grimmory_link", "")
    if (
        not pair
        or not binding
        or not hmac.compare_digest(pair["secret"], hashlib.sha256(binding.encode()).digest())
    ):
        raise ValueError("Expired sign-in")
    result = _api("/pair/shelfmark/exchange", body={"ticket": ticket, "state": pair["state"]})
    session.pop("grimmory_link", None)
    db.execute("DELETE FROM grimmory_pairing WHERE user_id=?", (uid,))
    tokens = _api(
        "/api/v1/auth/oidc/callback",
        body={
            "state": pair["state"],
            "nonce": pair["nonce"],
            "codeVerifier": _cipher(uid).decrypt(pair["verifier"]).decode(),
            "redirectUri": origin() + "/pair/oauth2-callback",
            "code": result["code"],
        },
    )
    me = _api("/api/v1/users/me", tokens["accessToken"])
    db.execute(
        "INSERT INTO grimmory_links(user_id,origin,owner,username,refresh) VALUES(?,?,?,?,?)",
        (
            uid,
            origin(),
            me["id"],
            me["username"],
            _cipher(uid).encrypt(tokens["refreshToken"].encode()),
        ),
    )


def _settings(db: sqlite3.Connection, uid: int, data: dict) -> dict:
    action = data.get("action")
    link = _link(db, uid)
    if action == "enabled":
        return {}
    if action == "disconnect":
        db.execute("DELETE FROM grimmory_pairing WHERE user_id=?", (uid,))
        db.execute("DELETE FROM grimmory_links WHERE user_id=?", (uid,))
        return {"linked": False}
    if not link:
        if action == "start":
            return _start(db, uid)
        return {"linked": False}
    options = _shelves(_access(db, link), link["owner"])
    selected = json.loads(link["shelves"])
    if action == "save":
        selected = data.get("selected")
        valid = {s["id"] for s in options}
        if not isinstance(selected, list) or any(
            type(i) is not int or i not in valid for i in selected
        ):
            raise ValueError("Invalid selection")
        db.execute(
            "UPDATE grimmory_links SET shelves=? WHERE user_id=?", (json.dumps(selected), uid)
        )
        if not selected:
            db.execute("DELETE FROM grimmory_delivery WHERE user_id=?", (uid,))
    waiting = db.execute(
        "SELECT COUNT(*) FROM grimmory_delivery WHERE user_id=?", (uid,)
    ).fetchone()[0]
    return {
        "linked": True,
        "username": link["username"],
        "options": options,
        "selected": selected,
        "waiting": waiting,
    }


def register(app: Flask, login_required: Callable) -> None:
    global _key
    _key = app.config["SECRET_KEY"]
    if isinstance(_key, str):
        _key = _key.encode()

    @app.post("/api/grimmory/shelves")
    @login_required
    def personal_shelves() -> Response | tuple[Response, int]:
        uid = get_session_db_user_id(session)
        if not uid or not request.is_json or request.headers.get("X-Shelfmark") != "shelves":
            return jsonify(error="Sign in first"), 403
        if not origin():
            return jsonify(enabled=False)
        data = request.get_json()
        if not isinstance(data, dict):
            return jsonify(error="Invalid request"), 400
        try:
            with _locks[uid % len(_locks)], closing(_db()) as db:
                return jsonify(enabled=True, **_settings(db, uid, data))
        except (
            InvalidToken,
            ValueError,
            TypeError,
            KeyError,
            requests.RequestException,
            sqlite3.Error,
        ):
            return jsonify(error="Check your Grimmory connection and try again."), 502

    @app.get("/api/grimmory/oauth2-callback")
    @login_required
    def grimmory_callback() -> Response:
        uid = get_session_db_user_id(session)
        ticket = request.args.get("ticket", "")
        outcome = "cancelled" if request.args.get("error") else "expired"
        if origin() and uid and len(ticket) == 43 and not request.args.get("error"):
            try:
                with _locks[uid % len(_locks)], closing(_db()) as db:
                    _finish(db, uid, ticket)
                outcome = "linked"
            except sqlite3.IntegrityError:
                outcome = "in-use"
            except (
                InvalidToken,
                ValueError,
                TypeError,
                KeyError,
                requests.RequestException,
                sqlite3.Error,
            ) as exc:
                logger.warning("Grimmory sign-in failed (%s)", type(exc).__name__)
                outcome = "failed"
        response = redirect("/#grimmory-" + outcome, code=303)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    if origin():
        threading.Thread(target=_worker, daemon=True, name="grimmory-shelves").start()


def enqueue(task: DownloadTask, library_id: int, path: Path) -> None:
    """Record only successful direct imports. A shelf failure must never repeat the upload."""
    if not origin() or not (task.user_id or task.request_id):
        return
    try:
        with closing(_db()) as db:
            uid = task.user_id
            if task.request_id:
                row = db.execute(
                    "SELECT user_id FROM download_requests WHERE id=?", (task.request_id,)
                ).fetchone()
                if not row:
                    return
                uid = row["user_id"]
            link = _link(db, uid)
            if not link or not json.loads(link["shelves"]):
                return
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            db.execute(
                """INSERT OR IGNORE INTO grimmory_delivery(user_id,library_id,digest,size,created)
                SELECT user_id,?,?,?,? FROM grimmory_links WHERE user_id=? AND owner=? AND origin=?""",
                (
                    library_id,
                    digest,
                    path.stat().st_size,
                    time.time(),
                    uid,
                    link["owner"],
                    origin(),
                ),
            )
            _wake.set()
    except OSError, sqlite3.Error, ValueError:
        logger.warning("Task %s: uploaded but could not queue Grimmory shelves", task.task_id)


def _matches(token: str, path: str, job: sqlite3.Row) -> bool:
    with get_session().get(
        origin() + path,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        verify=True,
        allow_redirects=False,
        stream=True,
    ) as response:
        if response.status_code != 200:
            return False
        digest = hashlib.sha256()
        size = 0
        for chunk in response.iter_content(128 * 1024):
            size += len(chunk)
            if size > job["size"]:
                return False
            digest.update(chunk)
        return size == job["size"] and digest.hexdigest() == job["digest"]


def _find_book(token: str, books: list[dict], job: sqlite3.Row) -> int | None:
    matches = set()
    for book in books:
        if book.get("libraryId") != job["library_id"]:
            continue
        files = [book.get("primaryFile"), *(book.get("alternativeFormats") or [])]
        for index, file in enumerate(files):
            if not file or file.get("fileSizeKb") != job["size"] // 1024:
                continue
            path = f"/api/v1/books/{int(book['id'])}"
            if index:
                path += f"/files/{int(file['id'])}"
            if _matches(token, path + "/download", job):
                matches.add(book["id"])
                break
    return matches.pop() if len(matches) == 1 else None


def _deliver(db: sqlite3.Connection, uid: int) -> None:
    link = _link(db, uid)
    if not link:
        return
    jobs = db.execute(
        "SELECT * FROM grimmory_delivery WHERE user_id=? AND due<=?", (uid, time.time())
    ).fetchall()
    if not jobs:
        return
    db.execute(
        """UPDATE grimmory_delivery SET due=?+min(600,10*(1<<min(attempt,6))), attempt=attempt+1
                  WHERE user_id=? AND due<=?""",
        (time.time(), uid, time.time()),
    )
    token = _access(db, link)
    allowed = {s["id"] for s in _shelves(token, link["owner"])}
    selected = json.loads(link["shelves"])
    if not selected or not allowed.issuperset(selected):
        return
    books = _api("/api/v1/books?stripForListView=false&withDescription=false", token)
    for job in jobs:
        book_id = _find_book(token, books, job)
        if book_id is None:
            continue
        result = _api(
            "/api/v1/books/shelves",
            token,
            {
                "bookIds": [book_id],
                "shelvesToAssign": selected,
                "shelvesToUnassign": [],
            },
        )
        if any(b["id"] == book_id for b in result):
            db.execute("DELETE FROM grimmory_delivery WHERE id=?", (job["id"],))


def _worker() -> None:
    while True:
        _wake.wait(30)
        _wake.clear()
        try:
            with closing(_db()) as db:
                db.execute("DELETE FROM grimmory_pairing WHERE expires<=?", (time.time(),))
                expired = db.execute(
                    "DELETE FROM grimmory_delivery WHERE created<?", (time.time() - 86400,)
                )
                if expired.rowcount:
                    logger.warning(
                        "Expired %d unconfirmed Grimmory shelf assignments", expired.rowcount
                    )
                users = db.execute(
                    """SELECT DISTINCT d.user_id FROM grimmory_delivery d
                    JOIN grimmory_links l ON l.user_id=d.user_id WHERE d.due<=? AND l.origin=?""",
                    (time.time(), origin()),
                ).fetchall()
                for row in users:
                    uid = row["user_id"]
                    try:
                        with _locks[uid % len(_locks)]:
                            _deliver(db, uid)
                    except (
                        InvalidToken,
                        requests.RequestException,
                        ValueError,
                        KeyError,
                        TypeError,
                        sqlite3.Error,
                    ):
                        logger.warning("Grimmory shelf delivery deferred for user %s", uid)
        except sqlite3.Error:
            logger.warning("Cannot read Grimmory shelf queue")
