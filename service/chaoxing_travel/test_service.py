import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch


with patch.dict(os.environ, {"EMC_CHAOXING_TOKEN": "test-relay", "EMC_INTERNAL_TOKEN": "test-upstream"}):
    from service import TOOL, DeferredLookup, Handler


def ticket_result(query, city):
    return 200, {"businessStatus": "returned", "usableEvidence": True, "summary": query + " " + city}


class DeferredLookupTests(unittest.TestCase):
    def setUp(self):
        self.capacity = threading.BoundedSemaphore(3)

    def assert_pending(self, response):
        status, payload = response
        self.assertEqual(status, 200)
        self.assertEqual(payload["businessStatus"], "pending")
        self.assertIs(payload["usableEvidence"], False)
        self.assertEqual(payload["retryAfterSeconds"], 20)
        self.assertRegex(payload["lookupId"], r"^[A-Za-z0-9_-]{16}$")
        self.assertNotIn("markdown", payload)
        self.assertNotIn("links", payload)
        return payload["lookupId"]

    def wait_for_result(self, relay, query, city):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            response = relay.resolve(query, city)
            if response[1]["businessStatus"] != "pending":
                return response
            threading.Event().wait(0.01)
        self.fail("deferred lookup did not complete")

    def make_blocked_lookup(self, expected_running=1):
        started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        calls = []
        self.addCleanup(release.set)

        def lookup(query, city):
            with lock:
                calls.append((query, city))
                if len(calls) == expected_running:
                    started.set()
            if not release.wait(3):
                raise RuntimeError("synthetic lookup timed out")
            return ticket_result(query, city)

        return lookup, started, release, calls

    def test_cold_request_pending_then_completed_result_is_reused(self):
        lookup, started, release, calls = self.make_blocked_lookup()
        relay = DeferredLookup(lookup, self.capacity, wait_seconds=0.02)
        lookup_id = self.assert_pending(relay.resolve("包头到呼和浩特的高铁", "呼和浩特"))
        self.assertTrue(started.wait(1))
        self.assertEqual(self.assert_pending(relay.resolve("包头到呼和浩特的高铁", "呼和浩特")), lookup_id)
        self.assertEqual(self.assert_pending(relay.resolve(lookup_id=lookup_id)), lookup_id)
        release.set()

        query = "包头到呼和浩特的高铁"
        city = "呼和浩特"
        status, expected = ticket_result(query, city)
        expected["lookupId"] = lookup_id
        self.assertEqual(self.wait_for_result(relay, query, city), (status, expected))
        self.assertEqual(relay.resolve(lookup_id=lookup_id), (status, expected))
        self.assertEqual(relay.resolve(query, city), (status, expected))
        self.assertEqual(calls, [(query, city)])

    def test_two_concurrent_requests_share_normalized_key(self):
        lookup, started, release, calls = self.make_blocked_lookup()
        relay = DeferredLookup(lookup, self.capacity, wait_seconds=0.02)
        barrier = threading.Barrier(2)

        def resolve(query, city):
            barrier.wait(timeout=1)
            return relay.resolve(query, city)

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(resolve, "Train  A", " City ")
            second = workers.submit(resolve, " train a ", "city")
            self.assert_pending(first.result(timeout=2))
            self.assert_pending(second.result(timeout=2))

        self.assertTrue(started.wait(1))
        self.assertEqual(len(calls), 1)
        release.set()
        self.assertEqual(self.wait_for_result(relay, "TRAIN A", "CITY")[0], 200)
        self.assertEqual(len(calls), 1)

    def test_two_background_jobs_leave_one_shared_slot_for_sync(self):
        lookup, started, release, calls = self.make_blocked_lookup(expected_running=2)
        relay = DeferredLookup(lookup, self.capacity, wait_seconds=0.02)
        self.assert_pending(relay.resolve("高铁路线甲", "甲"))
        self.assert_pending(relay.resolve("高铁路线乙", "乙"))
        self.assertTrue(started.wait(1))
        acquired_for_sync = self.capacity.acquire(blocking=False)
        self.assertTrue(acquired_for_sync)
        try:
            self.assertFalse(self.capacity.acquire(blocking=False))
            status, payload = relay.resolve("高铁路线丙", "丙")
            self.assertEqual(status, 429)
            self.assertEqual(payload["businessStatus"], "error")
            self.assertIs(payload["usableEvidence"], False)
            self.assertEqual(len(calls), 2)
        finally:
            self.capacity.release()

        status, _ = relay.resolve("高铁路线丙", "丙")
        self.assertEqual(status, 429)
        release.set()
        self.assertEqual(self.wait_for_result(relay, "高铁路线甲", "甲")[0], 200)
        self.assertEqual(self.wait_for_result(relay, "高铁路线乙", "乙")[0], 200)
        self.assertEqual(self.wait_for_result(relay, "高铁路线丙", "丙")[0], 200)
        self.assertEqual(len(calls), 3)

    def test_exception_is_safe_cached_and_can_retry_after_failure_expiry(self):
        calls = []

        def lookup(query, city):
            calls.append((query, city))
            if len(calls) == 1:
                raise RuntimeError("private test exception detail")
            return ticket_result(query, city)

        relay = DeferredLookup(lookup, self.capacity, failure_ttl=25)
        query, city = "北京到呼和浩特航班", "呼和浩特"
        with patch("service.time") as clock:
            clock.monotonic.return_value = 100
            failure = self.wait_for_result(relay, query, city)
            status, payload = failure
            self.assertEqual(status, 502)
            self.assertEqual(payload["businessStatus"], "error")
            self.assertIs(payload["usableEvidence"], False)
            self.assertNotIn("private test exception detail", str(payload))

            for _ in range(3):
                self.assertTrue(self.capacity.acquire(timeout=1))
            for _ in range(3):
                self.capacity.release()

            clock.monotonic.return_value = 124
            self.assertEqual(relay.resolve(query, city), failure)
            self.assertEqual(len(calls), 1)
            clock.monotonic.return_value = 125
            self.assertEqual(relay.resolve(lookup_id=payload["lookupId"])[0], 404)
            self.assertEqual(len(calls), 1)
            success_status, success = self.wait_for_result(relay, query, city)
            self.assertNotEqual(success.pop("lookupId"), payload["lookupId"])
            self.assertEqual((success_status, success), ticket_result(query, city))
        self.assertEqual(len(calls), 2)

    def test_completed_cache_has_a_size_limit_and_reloads_expired_results(self):
        counts = {}

        def lookup(query, city):
            counts[query] = counts.get(query, 0) + 1
            return ticket_result(query, city)

        capped = DeferredLookup(lookup, self.capacity, max_entries=2)
        status, initial = self.wait_for_result(capped, "高铁甲", "目的地")
        self.assertEqual(status, 200)
        for query in ("高铁乙", "高铁丙"):
            self.assertEqual(self.wait_for_result(capped, query, "目的地")[0], 200)
        self.assertEqual(capped.resolve(lookup_id=initial["lookupId"])[0], 404)
        self.assertEqual(len(capped.lookup_keys), 2)
        self.assertEqual(counts["高铁甲"], 1)
        self.assertEqual(self.wait_for_result(capped, "高铁甲", "目的地")[0], 200)
        self.assertEqual(counts["高铁甲"], 2)

        expiring = DeferredLookup(lookup, self.capacity, result_ttl=90)
        with patch("service.time") as clock:
            clock.monotonic.return_value = 100
            status, initial = self.wait_for_result(expiring, "高铁丁", "目的地")
            self.assertEqual(status, 200)
            clock.monotonic.return_value = 189
            self.assertEqual(expiring.resolve(lookup_id=initial["lookupId"])[0], 200)
            self.assertEqual(counts["高铁丁"], 1)
            clock.monotonic.return_value = 190
            self.assertEqual(expiring.resolve(lookup_id=initial["lookupId"])[0], 404)
            self.assertEqual(counts["高铁丁"], 1)
            status, new_result = self.wait_for_result(expiring, "高铁丁", "目的地")
            self.assertEqual(status, 200)
            self.assertNotEqual(initial["lookupId"], new_result["lookupId"])
        self.assertEqual(counts["高铁丁"], 2)


class DeferredHandlerTests(unittest.TestCase):
    def test_defer_is_optional_boolean_in_the_mcp_tool_schema(self):
        schema = TOOL["inputSchema"]
        self.assertEqual(schema["properties"]["defer"]["type"], "boolean")
        self.assertNotIn("defer", schema.get("required", []))
        self.assertNotIn("query", schema.get("required", []))
        self.assertEqual(schema["properties"]["lookupId"]["type"], "string")

    def test_mcp_always_defers_legacy_query_formats(self):
        query, city = "11月26日包头到呼和浩特高铁", "呼和浩特"
        result = ticket_result(query, city)
        for flags in ({}, {"defer": False}, {"defer": True}):
            with self.subTest(flags=flags):
                handler = Handler.__new__(Handler)
                handler.headers = {}
                handler.answer = Mock()
                with patch("service.DEFERRED") as deferred, patch("service.lookup_upstream") as synchronous:
                    deferred.resolve.return_value = result
                    handler.handle_rpc({"method": "tools/call", "id": 1,
                                        "params": {"name": TOOL["name"],
                                                   "arguments": {"query": query, "city": city, **flags}}})
                    deferred.resolve.assert_called_once_with(query, city)
                    synchronous.assert_not_called()
                handler.answer.assert_called_once_with(*result)

    def test_rest_stays_synchronous_without_defer(self):
        handler = Handler.__new__(Handler)
        handler.answer = Mock()
        result = ticket_result("高铁", "呼和浩特")
        with patch("service.DEFERRED") as deferred, patch("service.lookup_upstream") as synchronous:
            synchronous.return_value = result
            handler.handle_lookup({"query": " 高铁 ", "city": " 呼和浩特 "})
            synchronous.assert_called_once_with("高铁", "呼和浩特")
            deferred.resolve.assert_not_called()
        handler.answer.assert_called_once_with(*result)

    def test_mcp_only_lookup_id_resumes_with_no_new_parameters(self):
        handler = Handler.__new__(Handler)
        handler.headers = {}
        handler.answer = Mock()
        lookup_id = "mock_lookup_id01"
        result = ticket_result("高铁", "呼和浩特")
        with patch("service.DEFERRED") as deferred, patch("service.lookup_upstream") as synchronous:
            deferred.resolve.return_value = result
            handler.handle_rpc({"method": "tools/call", "id": 1,
                                "params": {"name": TOOL["name"], "arguments": {"lookupId": lookup_id}}})
            deferred.resolve.assert_called_once_with(lookup_id=lookup_id)
            synchronous.assert_not_called()
        handler.answer.assert_called_once_with(*result)

    def test_malformed_and_mixed_lookup_id_are_rejected_before_lookup(self):
        for arguments in ({"lookupId": "short"}, {"lookupId": 123},
                          {"lookupId": "mock_lookup_id01", "query": "高铁"},
                          {"lookupId": "mock_lookup_id01", "city": ""}):
            with self.subTest(arguments=arguments):
                handler = Handler.__new__(Handler)
                handler.answer = Mock()
                with patch("service.DEFERRED") as deferred, patch("service.lookup_upstream") as synchronous:
                    handler.handle_lookup(arguments, always_defer=True)
                    deferred.resolve.assert_not_called()
                    synchronous.assert_not_called()
                status, payload = handler.answer.call_args[0]
                self.assertEqual(status, 400)
                self.assertIs(payload["usableEvidence"], False)

    def test_true_defer_uses_background_lookup_and_preserves_reply_shape(self):
        handler = Handler.__new__(Handler)
        handler.answer = Mock()
        result = ticket_result("飞机", "呼和浩特")
        with patch("service.DEFERRED") as deferred:
            deferred.resolve.return_value = result
            handler.handle_lookup({"query": " 飞机 ", "city": " 呼和浩特 ", "defer": True})
            deferred.resolve.assert_called_once_with(" 飞机 ", " 呼和浩特 ")
        handler.answer.assert_called_once_with(*result)

    def test_non_boolean_defer_is_rejected_before_lookup(self):
        for value in (1, "true", None):
            with self.subTest(value=value):
                handler = Handler.__new__(Handler)
                handler.answer = Mock()
                with patch("service.DEFERRED") as deferred, patch("service.lookup_upstream") as synchronous:
                    handler.handle_lookup({"query": "高铁", "defer": value})
                    deferred.resolve.assert_not_called()
                    synchronous.assert_not_called()
                status, payload = handler.answer.call_args[0]
                self.assertEqual(status, 400)
                self.assertIs(payload["usableEvidence"], False)


if __name__ == "__main__":
    unittest.main()
