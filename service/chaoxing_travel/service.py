import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

PATH = "/api/agents/chaoxing-travel"
UPSTREAM = "http://127.0.0.1:3220/api/agents/travel"
AUTH = "Bearer " + os.environ["EMC_CHAOXING_TOKEN"]
UPSTREAM_AUTH = "Bearer " + os.environ["EMC_INTERNAL_TOKEN"]
TICKET = re.compile(r"高铁|动车|列车|铁路|火车|航班|机票|飞机|坐飞机|航司|航空|车次|软卧|硬卧|车票|flight|train", re.I)
LOOKUP_ID = re.compile(r"[A-Za-z0-9_-]{16}")
CAPACITY = threading.BoundedSemaphore(3)
RESULT_FIELDS = ("businessStatus", "usableEvidence", "markdown", "summary", "links", "queriedAt",
                 "businessReason", "cached", "priceEvidenceStatus", "groupInventoryConfirmed", "providerAsOf")
MAX_REQUEST = 4096
MAX_REPLY = 524288


VERSIONS = {"2025-03-26", "2025-06-18"}
ORIGINS = {"https://robot.chaoxing.com", "https://n2026ai.openai.chaoxing.com"}
TOOL = {
    "name": "query_travel_tickets",
    "title": "EMC 真实票务查询",
    "description": "查询指定日期和路线的铁路车次或国内航班。首次传 query，可附 city。"
                   "收到 pending 后，约20秒后只传返回的 lookupId 续查。"
                   "仅在 businessStatus=returned 且 usableEvidence=true 时引用结果。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 200,
                      "description": "首次查询使用，包含出发地、目的地、完整日期和铁路或航班。"},
            "city": {"type": "string", "maxLength": 40,
                     "description": "首次查询可选填的目的城市。"},
            "lookupId": {"type": "string", "minLength": 16, "maxLength": 16,
                         "description": "续查时仅传之前票务工具返回的编号。"},
            "defer": {"type": "boolean", "description": "兼容旧调用的可选参数，MCP 查询始终在后台运行。"},
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def error_payload(message):
    return {"businessStatus": "error", "usableEvidence": False, "summary": message}


def lookup_upstream(query, city):
    payload = {"query": query}
    if city:
        payload["city"] = city
    req = urllib.request.Request(
        UPSTREAM, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": UPSTREAM_AUTH}, method="POST")
    try:
        with OPENER.open(req, timeout=52) as response:
            data = response.read(MAX_REPLY + 1)
        if len(data) > MAX_REPLY:
            return 502, error_payload("上游结果过长。")
        obj = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return 502, error_payload("暂未取得 EMC 票务结果。")
    if not isinstance(obj, dict):
        return 502, error_payload("EMC 票务返回格式异常。")
    result = {key: obj[key] for key in RESULT_FIELDS if key in obj}
    usable = obj.get("businessStatus") == "returned" and obj.get("usableEvidence") is True
    result["usableEvidence"] = usable
    if not usable:
        result.pop("markdown", None)
        result.pop("links", None)
        result["summary"] = "暂未取得可核实的票务结果。"
    return 200, result


class DeferredEntry:
    def __init__(self, lookup_id, future):
        self.lookup_id = lookup_id
        self.future = future
        self.expires_at = None


class DeferredLookup:
    def __init__(self, lookup, capacity, *, wait_seconds=0.75, result_ttl=90,
                 failure_ttl=25, max_entries=32):
        self.lookup = lookup
        self.capacity = capacity
        self.background = threading.BoundedSemaphore(2)
        self.lock = threading.Lock()
        self.entries = OrderedDict()
        self.lookup_keys = {}
        self.wait_seconds = wait_seconds
        self.result_ttl = result_ttl
        self.failure_ttl = failure_ttl
        self.max_entries = max_entries

    def resolve(self, query="", city="", *, lookup_id=None):
        query, city = " ".join(query.split()), " ".join(city.split())
        with self.lock:
            now = time.monotonic()
            for expired, entry in list(self.entries.items()):
                if entry.expires_at is not None and entry.expires_at <= now:
                    self._remove_locked(expired)
            if lookup_id is not None:
                key = self.lookup_keys.get(lookup_id)
                if key is None:
                    return 404, error_payload("查询已过期或不存在，请重新填写路线和日期。")
            else:
                key = (query.lower(), city.lower())
            entry = self.entries.get(key)
            if entry is None:
                try:
                    entry = self._start_locked(key, query, city)
                except Exception:
                    return 502, error_payload("暂未取得 EMC 票务结果。")
                if entry is None:
                    return 429, error_payload("票务查询暂忙，请稍后重试。")
        try:
            status, payload = entry.future.result(timeout=self.wait_seconds)
            return status, {**payload, "lookupId": entry.lookup_id}
        except FutureTimeout:
            return 200, {"businessStatus": "pending", "usableEvidence": False, "lookupId": entry.lookup_id,
                         "summary": "正在查询，约20秒后发送「重查」。续查只传此次 lookupId。", "retryAfterSeconds": 20}

    def _remove_locked(self, key):
        entry = self.entries.pop(key)
        del self.lookup_keys[entry.lookup_id]

    def _start_locked(self, key, query, city):
        evict = None
        if len(self.entries) >= self.max_entries:
            evict = next((old for old, entry in self.entries.items() if entry.expires_at is not None), None)
            if evict is None:
                return None
        if not self.background.acquire(False):
            return None
        if not self.capacity.acquire(False):
            self.background.release()
            return None
        started = False
        entry = None
        try:
            lookup_id = secrets.token_urlsafe(12)
            while lookup_id in self.lookup_keys:
                lookup_id = secrets.token_urlsafe(12)
            entry = DeferredEntry(lookup_id, Future())
            self.entries[key] = entry
            self.lookup_keys[lookup_id] = key
            worker = threading.Thread(target=self._run, args=(entry, query, city), daemon=True)
            worker.start()
            started = True
            if evict is not None:
                self._remove_locked(evict)
            return entry
        finally:
            if not started:
                if entry is not None:
                    self._remove_locked(key)
                self.capacity.release()
                self.background.release()

    def _run(self, entry, query, city):
        result = (502, error_payload("暂未取得 EMC 票务结果。"))
        ttl = self.failure_ttl
        try:
            code, payload = self.lookup(query, city)
            if code == 200 and payload.get("businessStatus") == "returned" and payload.get("usableEvidence") is True:
                ttl = self.result_ttl
            result = code, payload
        except Exception:
            pass
        finally:
            with self.lock:
                entry.expires_at = time.monotonic() + ttl
                self.capacity.release()
                self.background.release()
                entry.future.set_result(result)


DEFERRED = DeferredLookup(lookup_upstream, CAPACITY)


class Handler(BaseHTTPRequestHandler):
    server_version = "EMC-Travel"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def answer(self, code, payload):
        if getattr(self, "rpc_id", None) is not None:
            detail = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            payload = {"jsonrpc": "2.0", "id": self.rpc_id, "result": {
                "content": [{"type": "text", "text": detail}],
                "isError": code >= 400}}
            code = 200
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def fail(self, status, message):
        self.answer(status, error_payload(message))

    def origin_is_allowed(self):
        source = self.headers.get("Origin")
        return not source or source in ORIGINS

    def do_GET(self):
        if not self.origin_is_allowed():
            return self.fail(403, "来源不允许。")
        self.fail(405, "请使用 POST 查询。")

    def rpc_result(self, identifier, result):
        self.answer(200, {"jsonrpc": "2.0", "id": identifier, "result": result})

    def rpc_error(self, identifier, code, reason):
        self.answer(200, {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": reason}})

    def handle_rpc(self, message):
        method = message.get("method")
        identifier = message.get("id")
        version = self.headers.get("MCP-Protocol-Version")
        if version and version not in VERSIONS:
            return self.fail(400, "不支持该 MCP 协议版本。")
        if identifier is None and (isinstance(method, str) and method.startswith("notifications/") or method is None):
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if isinstance(identifier, bool) or not isinstance(identifier, (int, str)):
            return self.rpc_error(None, -32600, "Invalid Request")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return self.rpc_error(identifier, -32602, "Invalid params")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if isinstance(requested, str) and requested in VERSIONS else "2025-06-18"
            return self.rpc_result(identifier, {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "emc-chaoxing-travel", "version": "1.1.0"}})
        if method == "ping":
            return self.rpc_result(identifier, {})
        if method == "tools/list":
            return self.rpc_result(identifier, {"tools": [TOOL]})
        if method != "tools/call":
            return self.rpc_error(identifier, -32601, "Method not found")
        if params.get("name") != TOOL["name"]:
            return self.rpc_error(identifier, -32602, "Unknown tool")
        self.rpc_id = identifier
        return self.handle_lookup(params.get("arguments", {}), always_defer=True)

    def do_POST(self):
        if not self.origin_is_allowed():
            return self.fail(403, "来源不允许。")
        if self.path != PATH:
            return self.fail(404, "接口不存在。")
        header = self.headers.get("Authorization", "").strip()
        if not hmac.compare_digest(header.encode("utf-8"), AUTH.encode("utf-8")):
            return self.fail(401, "票务查询鉴权失败。")
        if self.headers.get_content_type() != "application/json":
            return self.fail(415, "请求正文应为 JSON。")
        if not self.headers.get("Content-Length", "").isdigit():
            return self.fail(411, "缺少请求长度。")
        size = int(self.headers["Content-Length"])
        if not 1 <= size <= MAX_REQUEST:
            return self.fail(413, "请求正文过长。")
        try:
            request = json.loads(self.rfile.read(size).decode("utf-8"))
        except (ValueError, UnicodeError):
            return self.fail(400, "请求正文不是有效 JSON。")
        if isinstance(request, dict) and request.get("jsonrpc") == "2.0":
            return self.handle_rpc(request)
        return self.handle_lookup(request)

    def handle_lookup(self, request, *, always_defer=False):
        if not isinstance(request, dict) or not set(request) <= {"query", "city", "defer", "lookupId"}:
            return self.fail(400, "票务查询的参数有误。")
        defer = request.get("defer", False)
        if not isinstance(defer, bool):
            return self.fail(400, "defer 应为布尔值。")
        if "lookupId" in request:
            if "query" in request or "city" in request:
                return self.fail(400, "续查只需传 lookupId，请省略路线和城市参数。")
            lookup_id = request["lookupId"]
            if not isinstance(lookup_id, str) or not LOOKUP_ID.fullmatch(lookup_id):
                return self.fail(400, "续查编号无效，请使用上一次查询返回的 lookupId。")
            return self.answer(*DEFERRED.resolve(lookup_id=lookup_id))
        query = request.get("query")
        city = request.get("city", "")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
            return self.fail(400, "query 需要 1–200 个字符。")
        if not isinstance(city, str) or len(city.strip()) > 40:
            return self.fail(400, "city 最多 40 个字符。")
        if not TICKET.search(query):
            return self.fail(400, "此入口仅查询铁路班次和航班。")
        if always_defer or defer:
            return self.answer(*DEFERRED.resolve(query, city))
        if not CAPACITY.acquire(False):
            return self.fail(429, "票务查询暂忙，请稍后重试。")
        try:
            self.answer(*lookup_upstream(query.strip(), city.strip()))
        finally:
            CAPACITY.release()


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    Server(("127.0.0.1", 3230), Handler).serve_forever()
