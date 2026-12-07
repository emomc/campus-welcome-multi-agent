from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from conversation_storage import ConversationServer, MAX_BODY_BYTES


class ConversationApiTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "test.sqlite3"
        self.token = secrets.token_urlsafe(32)
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        self.server = ConversationServer(0, self.db_path, self.token)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def stop_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, endpoint, data, *, authenticated=True, headers=None, raw=None):
        request_headers = {"Content-Type": "application/json"}
        if authenticated:
            request_headers["Authorization"] = f"Bearer {self.token}"
        request_headers.update(headers or {})
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if raw is None else raw
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request("POST", f"/api/conversations/{endpoint}", body, request_headers)
            response = connection.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def append(self, user="test-a", session="test-session", key="turn-1", content="本地测试 🧪"):
        return self.request("append", {
            "user_id": user, "session_id": session, "request_id": key,
            "messages": [{"role": "user", "content": content}],
        })

    def test_private_endpoints(self):
        for endpoint in ("append", "history", "resume", "unknown"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.request(endpoint, {}, authenticated=False), (401, {"error": "unauthorized"}))
        self.assertEqual(self.request("resume", {}, headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.request("unknown", {})[0], 404)
        with self.assertRaisesRegex(ValueError, "CONVERSATION_TOKEN"):
            ConversationServer(0, self.db_path, "")

    def test_atomic_append_replay_and_conflict(self):
        data = {
            "user_id": "test-a", "session_id": "test-session", "request_id": "turn-1",
            "messages": [
                {"role": "user", "content": "测试提问"},
                {"role": "assistant", "content": "测试回答"},
            ],
        }
        first = {
            "session_id": "test-session", "first_sequence": 1, "last_sequence": 2,
            "replayed": False,
        }
        self.assertEqual(self.request("append", data), (201, first))
        self.assertEqual(self.request("append", data), (200, {**first, "replayed": True}))
        self.assertEqual(self.append(content="内容不同"), (409, {"error": "request_id_conflict"}))
        _, result = self.request("history", {"user_id": "test-a", "session_id": "test-session"})
        self.assertEqual([message["sequence"] for message in result["messages"]], [1, 2])
        self.assertEqual([message["role"] for message in result["messages"]], ["user", "assistant"])
        self.assertEqual(result["messages"][0]["content"], "测试提问")

    def test_user_and_session_isolation(self):
        self.assertEqual(self.append(content="A 会话一")[0], 201)
        self.assertEqual(self.append(session="test-other", content="A 会话二")[0], 201)
        self.assertEqual(self.append(user="test-b", content="B 会话一")[0], 201)
        for user, session, expected in (
            ("test-a", "test-session", ["A 会话一"]),
            ("test-a", "test-other", ["A 会话二"]),
            ("test-b", "test-session", ["B 会话一"]),
            ("test-b", "test-other", []),
        ):
            with self.subTest(user=user, session=session):
                status, result = self.request("history", {"user_id": user, "session_id": session})
                self.assertEqual(status, 200)
                self.assertEqual([message["content"] for message in result["messages"]], expected)
        _, own_latest = self.request("resume", {"user_id": "test-a"})
        self.assertEqual(own_latest["session_id"], "test-other")
        _, absent = self.request("resume", {"user_id": "test-b", "session_id": "test-other"})
        self.assertEqual(absent["messages"], [])
        self.assertEqual(self.request("resume", {"user_id": "test-new"}), (200, {
            "session_id": None, "messages": [], "next_before": None,
        }))

    def test_pagination_and_resume_survive_restart(self):
        self.append(session="test-earlier", content="之前的会话")
        for index in range(1, 6):
            self.assertEqual(self.append(key=f"turn-{index}", content=f"测试 {index}")[0], 201)
        self.assertEqual(self.append(session="test-earlier", content="之前的会话")[0], 200)
        self.stop_server()
        self.start_server()

        status, page = self.request("resume", {"user_id": "test-a", "limit": 2})
        self.assertEqual(status, 200)
        self.assertEqual(page["session_id"], "test-session")
        self.assertEqual([item["sequence"] for item in page["messages"]], [4, 5])
        for expected, next_cursor in (([2, 3], 2), ([1], None)):
            status, page = self.request("history", {
                "user_id": "test-a", "session_id": "test-session", "limit": 2,
                "before": page["next_before"],
            })
            self.assertEqual(status, 200)
            self.assertEqual([item["sequence"] for item in page["messages"]], expected)
            self.assertEqual(page["next_before"], next_cursor)

    def test_two_simultaneous_requests_with_same_key_write_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.append)
            second = pool.submit(self.append)
        outcomes = [first.result(), second.result()]
        self.assertEqual(sorted(status for status, _ in outcomes), [200, 201])
        self.assertTrue(all(payload["last_sequence"] == 1 for _, payload in outcomes))
        _, page = self.request("resume", {"user_id": "test-a"})
        self.assertEqual(len(page["messages"]), 1)

    def test_session_cap_rejects_the_entire_batch(self):
        with patch("conversation_storage.MAX_MESSAGES_PER_SESSION", 2):
            self.assertEqual(self.append()[0], 201)
            result = self.request("append", {
                "user_id": "test-a", "session_id": "test-session", "request_id": "turn-2",
                "messages": [
                    {"role": "user", "content": "测试提问"},
                    {"role": "assistant", "content": "测试回答"},
                ],
            })
            self.assertEqual(result, (409, {"error": "session_full"}))
            _, page = self.request("resume", {"user_id": "test-a"})
            self.assertEqual(len(page["messages"]), 1)
            self.assertEqual(self.append(key="turn-2")[0], 201)
            self.assertEqual(self.append()[0], 200)

    def test_invalid_input_is_rejected_without_writing(self):
        base = {
            "user_id": "test-a", "session_id": "test-session", "request_id": "turn-1",
            "messages": [{"role": "user", "content": "测试"}],
        }
        for change in (
            {"user_id": "has spaces"}, {"session_id": ""}, {"request_id": 5}, {"messages": []},
            {"messages": [{"role": "system", "content": "测试"}]},
            {"messages": [{"role": "user", "content": " "}]},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.request("append", {**base, **change})[0], 400)
        self.assertEqual(self.append(content="测" * 2731), (400, {"error": "content_too_large"}))
        self.assertEqual(self.request("resume", {"user_id": "test-a", "limit": True})[0], 400)
        self.assertEqual(self.request("resume", {"user_id": "test-a", "limit": 51})[0], 400)
        self.assertEqual(self.request("resume", None, raw=b'{"user_id":"a","user_id":"b"}')[0], 400)
        self.assertEqual(self.request("resume", None, raw=b"\xff")[0], 400)
        self.assertEqual(self.request("append", {}, raw=b"", headers={"Content-Length": str(MAX_BODY_BYTES + 1)})[0], 413)
        self.assertEqual(self.request("append", {}, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("resume", {"user_id": "test-a"})[1]["messages"], [])


if __name__ == "__main__":
    unittest.main()
