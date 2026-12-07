import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3


MAX_BODY_BYTES = 128 * 1024
MAX_CONTENT_BYTES = 8192
MAX_MESSAGES_PER_SESSION = 1000
DEFAULT_READ_LIMIT = 20
MAX_READ_LIMIT = 50
IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}", re.ASCII)

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, session_id, sequence)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS append_requests (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    first_sequence INTEGER NOT NULL,
    last_sequence INTEGER NOT NULL,
    UNIQUE (user_id, session_id, request_id)
);

CREATE INDEX IF NOT EXISTS append_requests_user_latest
    ON append_requests (user_id, id DESC);
"""


class ApiError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def require_fields(value, required, optional=()):
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_fields")
    fields = set(value)
    if not set(required) <= fields <= set(required) | set(optional):
        raise ApiError(400, "invalid_fields")


def require_id(value, field):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ApiError(400, f"invalid_{field}")
    return value


def require_integer(value, field, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ApiError(400, f"invalid_{field}")
    return value


def unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


class ConversationStore:
    def __init__(self, path):
        self.path = path
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    def append(self, user_id, session_id, request_id, messages):
        encoded = json.dumps(messages, sort_keys=True, ensure_ascii=False).encode("utf-8")
        fingerprint = sha256(encoded).hexdigest()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                """SELECT fingerprint, first_sequence, last_sequence FROM append_requests
                   WHERE user_id = ? AND session_id = ? AND request_id = ?""",
                (user_id, session_id, request_id),
            ).fetchone()
            if previous is not None:
                if previous["fingerprint"] != fingerprint:
                    raise ApiError(409, "request_id_conflict")
                return self.append_result(
                    session_id, previous["first_sequence"], previous["last_sequence"], True
                )

            last_sequence = connection.execute(
                """SELECT COALESCE(MAX(sequence), 0) FROM messages
                   WHERE user_id = ? AND session_id = ?""",
                (user_id, session_id),
            ).fetchone()[0]
            first = last_sequence + 1
            last = last_sequence + len(messages)
            if last > MAX_MESSAGES_PER_SESSION:
                raise ApiError(409, "session_full")

            created_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            connection.executemany(
                """INSERT INTO messages (user_id, session_id, sequence, role, content, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    (user_id, session_id, sequence, message["role"], message["content"], created_at)
                    for sequence, message in enumerate(messages, first)
                ),
            )
            connection.execute(
                """INSERT INTO append_requests
                   (user_id, session_id, request_id, fingerprint, first_sequence, last_sequence)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, session_id, request_id, fingerprint, first, last),
            )
            connection.commit()
        return self.append_result(session_id, first, last, False)

    @staticmethod
    def append_result(session_id, first, last, replayed):
        return {
            "session_id": session_id, "first_sequence": first, "last_sequence": last,
            "replayed": replayed,
        }

    def read(self, user_id, session_id, limit, before):
        with self.connect() as connection:
            connection.execute("BEGIN")
            if session_id is None:
                latest = connection.execute(
                    """SELECT session_id FROM append_requests
                       WHERE user_id = ? ORDER BY id DESC LIMIT 1""",
                    (user_id,),
                ).fetchone()
                if latest is not None:
                    session_id = latest["session_id"]
            rows = connection.execute(
                """SELECT sequence, role, content, created_at FROM messages
                   WHERE user_id = ? AND session_id = ? AND sequence < ?
                   ORDER BY sequence DESC LIMIT ?""",
                (user_id, session_id, before, limit + 1),
            ).fetchall()
        messages = [dict(row) for row in reversed(rows[:limit])]
        next_before = messages[0]["sequence"] if len(rows) > limit else None
        return {"session_id": session_id, "messages": messages, "next_before": next_before}


class ConversationHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *_):
        return

    def reply(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status == HTTPStatus.UNAUTHORIZED:
            self.send_header("WWW-Authenticate", 'Bearer realm="conversation-storage"')
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.reply(code, {"error": "invalid_http_request"})

    def authorized(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1:
            return False
        scheme, _, supplied = headers[0].partition(" ")
        return scheme.lower() == "bearer" and compare_digest(
            supplied.encode("latin-1"), self.server.token
        )

    def request_body(self):
        if self.headers.get_all("Transfer-Encoding"):
            raise ApiError(400, "transfer_encoding_not_supported")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            raise ApiError(411, "length_required")
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise ApiError(400, "invalid_content_length")
        length = lengths[0].lstrip("0") or "0"
        if len(length) > len(str(MAX_BODY_BYTES)) or int(length) > MAX_BODY_BYTES:
            raise ApiError(413, "body_too_large")
        size = int(length)
        try:
            body = self.rfile.read(size)
        except TimeoutError as error:
            raise ApiError(408, "body_timeout") from error
        if len(body) != size:
            raise ApiError(400, "incomplete_body")
        return body

    def request_data(self, body):
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or self.headers.get_content_type() != "application/json":
            raise ApiError(415, "json_required")
        try:
            return json.loads(body.decode("utf-8"), object_pairs_hook=unique_json_object)
        except (ValueError, RecursionError) as error:
            raise ApiError(400, "invalid_json") from error

    def append(self, data):
        require_fields(data, ("user_id", "session_id", "request_id", "messages"))
        user_id = require_id(data["user_id"], "user_id")
        session_id = require_id(data["session_id"], "session_id")
        request_id = require_id(data["request_id"], "request_id")
        messages = data["messages"]
        if not isinstance(messages, list) or not 1 <= len(messages) <= 2:
            raise ApiError(400, "invalid_messages")
        for message in messages:
            require_fields(message, ("role", "content"))
            if message["role"] not in ("user", "assistant"):
                raise ApiError(400, "invalid_role")
            content = message["content"]
            if not isinstance(content, str) or not content.strip():
                raise ApiError(400, "invalid_content")
            try:
                content_bytes = content.encode("utf-8")
            except UnicodeError as error:
                raise ApiError(400, "invalid_content") from error
            if len(content_bytes) > MAX_CONTENT_BYTES:
                raise ApiError(400, "content_too_large")
        result = self.server.store.append(user_id, session_id, request_id, messages)
        return (200 if result["replayed"] else 201), result

    def read(self, data, resume):
        if resume:
            require_fields(data, ("user_id",), ("session_id", "limit"))
        else:
            require_fields(data, ("user_id", "session_id"), ("before", "limit"))
        user_id = require_id(data["user_id"], "user_id")
        session_id = require_id(data["session_id"], "session_id") if "session_id" in data else None
        limit = require_integer(data.get("limit", DEFAULT_READ_LIMIT), "limit", MAX_READ_LIMIT)
        end = MAX_MESSAGES_PER_SESSION + 1
        before = require_integer(data.get("before", end), "before", end)
        return 200, self.server.store.read(user_id, session_id, limit, before)

    def do_POST(self):
        try:
            body = self.request_body()
            if not self.authorized():
                raise ApiError(401, "unauthorized")
            if self.path == "/api/conversations/append":
                status, payload = self.append(self.request_data(body))
            elif self.path == "/api/conversations/history":
                status, payload = self.read(self.request_data(body), resume=False)
            elif self.path == "/api/conversations/resume":
                status, payload = self.read(self.request_data(body), resume=True)
            else:
                raise ApiError(404, "not_found")
        except (ConnectionResetError, ConnectionAbortedError):
            return
        except ApiError as error:
            status, payload = error.status, {"error": error.code}
        except sqlite3.Error as error:
            error_code = getattr(error, "sqlite_errorcode", 0) & 0xff
            if error_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                status, payload = 503, {"error": "storage_busy"}
            else:
                status, payload = 500, {"error": "storage_error"}
        try:
            self.reply(status, payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return


class ConversationServer(HTTPServer):
    def __init__(self, port, db_path, token):
        if not TOKEN.fullmatch(token):
            raise ValueError("CONVERSATION_TOKEN must be a 43–128 character URL-safe token")
        self.store = ConversationStore(db_path)
        self.token = token.encode("ascii")
        super().__init__(("127.0.0.1", port), ConversationHandler)


def main():
    parser = argparse.ArgumentParser(description="Private loopback conversation storage service")
    parser.add_argument("--db", required=True, type=Path, help="SQLite file in a persistent directory")
    parser.add_argument("--port", type=int, default=8765, help="loopback HTTP port")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    token = os.environ.get("CONVERSATION_TOKEN", "")
    try:
        server = ConversationServer(args.port, args.db, token)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Startup failed: {error}\n")
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
