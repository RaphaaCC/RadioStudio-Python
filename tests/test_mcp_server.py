import http.client
import json
import unittest

from radiostudio.services.mcp_server import (
    MCPServer, _RPCError, _ToolCallRateLimiter, _validate_arguments,
    tool_definitions, validate_bind_host,
)


class MCPToolContractTests(unittest.TestCase):
    def test_tool_list_tracks_enabled_groups(self):
        tools = tool_definitions({"status", "playback"})
        names = {tool["name"] for tool in tools}
        self.assertEqual(names, {"get_radio_status", "get_broadcast_status",
                                 "get_broadcast_cover", "control_playback"})

    def test_tool_arguments_are_strict_recursively(self):
        schema = next(tool["inputSchema"] for tool in tool_definitions()
                      if tool["name"] == "save_autodj_program")
        _validate_arguments(schema, {"program": {
            "name": "Night", "start": "22:00", "end": "23:00", "days": [0, 1]}})
        with self.assertRaises(_RPCError):
            _validate_arguments(schema, {"program": {
                "name": "Night", "start": "22:00", "end": "23:00", "days": [7]}})
        with self.assertRaises(_RPCError):
            _validate_arguments(schema, {"program": {
                "name": "Night", "start": "22:00", "end": "23:00", "days": [0],
                "unexpected": True}})

    def test_non_finite_numbers_are_rejected(self):
        schema = {"type": "object", "properties": {"value": {"type": "number"}}}
        with self.assertRaises(_RPCError):
            _validate_arguments(schema, {"value": float("nan")})


class MCPRateLimitTests(unittest.TestCase):
    def test_tool_rate_limit_expires_and_bounds_clients(self):
        limiter = _ToolCallRateLimiter(limit=1, window_seconds=10)
        self.assertEqual(limiter.retry_after("client-a", now=100), 0)
        self.assertEqual(limiter.retry_after("client-a", now=101), 9)
        self.assertEqual(limiter.retry_after("client-a", now=111), 0)
        for index in range(limiter.MAX_CLIENTS + 1):
            self.assertEqual(limiter.retry_after(f"client-{index}", now=200), 0)
        self.assertLessEqual(len(limiter._calls), limiter.MAX_CLIENTS)

    def test_bind_address_must_be_private_or_loopback_ipv4(self):
        self.assertEqual(validate_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_bind_host("100.64.0.5"), "100.64.0.5")
        for address in ("0.0.0.0", "8.8.8.8", "::1", "localhost"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                validate_bind_host(address)


class MCPHTTPServerTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.server = MCPServer(lambda operation, arguments: self.calls.append(
            (operation, arguments)) or {"ok": True})
        self.server.start(host="127.0.0.1", port=0, token="t" * 48,
                          enabled_groups={"status", "queue"})
        self.port = self.server.port

    def tearDown(self):
        self.server.stop()

    def request(self, body, *, token="t" * 48, origin=None, extra_headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if origin:
            headers["Origin"] = origin
        headers.update(extra_headers or {})
        connection.request("POST", "/mcp", json.dumps(body), headers)
        response = connection.getresponse()
        data = response.read()
        result = (response.status, json.loads(data) if data else None)
        connection.close()
        return result

    def test_initialization_and_tool_discovery(self):
        status, response = self.request({"jsonrpc": "2.0", "id": 1,
            "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["protocolVersion"], "2025-11-25")
        status, response = self.request({"jsonrpc": "2.0", "id": 2,
                                         "method": "tools/list", "params": {}})
        self.assertEqual(status, 200)
        self.assertEqual({tool["name"] for tool in response["result"]["tools"]},
                         {"get_radio_status", "get_broadcast_status", "get_broadcast_cover", "get_queue",
                          "reorder_queue", "add_tracks_to_queue"})

    def test_current_stateless_protocol_discovery_and_requests(self):
        metadata = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1"},
        }
        headers = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"}
        status, response = self.request({"jsonrpc": "2.0", "id": 10, "method": "server/discover",
                                         "params": {"_meta": metadata}}, extra_headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["supportedVersions"], ["2026-07-28"])
        self.assertEqual(response["result"]["resultType"], "complete")
        self.assertEqual(response["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"],
                         "radiostudio-python")

        headers["Mcp-Method"] = "tools/list"
        status, response = self.request({"jsonrpc": "2.0", "id": 11, "method": "tools/list",
                                         "params": {"_meta": metadata}}, extra_headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["resultType"], "complete")
        self.assertEqual(len(response["result"]["tools"]), 6)

        headers.update({"Mcp-Method": "tools/call", "Mcp-Name": "get_radio_status"})
        status, response = self.request({"jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"_meta": metadata, "name": "get_radio_status", "arguments": {}}},
            extra_headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["resultType"], "complete")
        self.assertFalse(response["result"]["isError"])

    def test_current_protocol_rejects_mismatched_headers_and_reports_versions(self):
        metadata = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {}}
        status, response = self.request({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
            "params": {"_meta": metadata}}, extra_headers={
                "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call"})
        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["code"], -32020)

        metadata["io.modelcontextprotocol/protocolVersion"] = "2027-01-01"
        status, response = self.request({"jsonrpc": "2.0", "id": 2, "method": "server/discover",
            "params": {"_meta": metadata}}, extra_headers={
                "MCP-Protocol-Version": "2027-01-01", "Mcp-Method": "server/discover"})
        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["code"], -32022)
        self.assertIn("2026-07-28", response["error"]["data"]["supported"])

    def test_authenticated_tool_call_is_dispatched(self):
        status, response = self.request({"jsonrpc": "2.0", "id": 3,
            "method": "tools/call", "params": {"name": "get_radio_status", "arguments": {}}})
        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(self.calls, [("mcp:get_radio_status", {})])

    def test_tool_call_errors_are_reported_and_covers_use_image_content(self):
        self.server._dispatch = lambda operation, _arguments: {
            "_mcp_image": True, "data": b"fake-png", "mime_type": "image/png"}
        _status, response = self.request({"jsonrpc": "2.0", "id": 4,
            "method": "tools/call", "params": {"name": "get_broadcast_cover", "arguments": {}}})
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(response["result"]["content"][0]["type"], "image")
        self.assertEqual(response["result"]["content"][0]["mimeType"], "image/png")

        self.server._dispatch = lambda *_args: (_ for _ in ()).throw(ValueError("bad input"))
        _status, response = self.request({"jsonrpc": "2.0", "id": 5,
            "method": "tools/call", "params": {"name": "get_radio_status", "arguments": {}}})
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(response["result"]["content"][0]["text"], "bad input")

    def test_bad_token_and_disabled_tool_are_rejected(self):
        status, _response = self.request({"jsonrpc": "2.0", "id": 1,
            "method": "tools/list", "params": {}}, token="wrong")
        self.assertEqual(status, 401)
        _status, response = self.request({"jsonrpc": "2.0", "id": 2,
            "method": "tools/call", "params": {"name": "control_playback",
                                                     "arguments": {"action": "stop"}}})
        self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(self.calls, [])

    def test_tool_request_without_id_is_rejected_without_dispatch(self):
        status, response = self.request({"jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": "get_radio_status", "arguments": {}}})
        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["code"], -32600)
        self.assertEqual(self.calls, [])

    def test_non_standard_json_numbers_are_rejected_without_dispatch(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request("POST", "/mcp",
            '{"jsonrpc":"2.0","id":1,"method":"tools/call",'
            '"params":{"name":"get_radio_status","arguments":{"value":NaN}}}',
            {"Content-Type": "application/json",
             "Accept": "application/json, text/event-stream",
             "Authorization": "Bearer " + "t" * 48})
        response = connection.getresponse()
        data = response.read()
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(data)["error"]["code"], -32700)
        self.assertEqual(self.calls, [])
        connection.close()

    def test_tool_rate_limit_rejects_excess_calls(self):
        self.server.stop()
        server = MCPServer(lambda operation, arguments: self.calls.append(
            (operation, arguments)) or {"ok": True}, tool_calls_per_minute=1)
        server.start(host="127.0.0.1", port=0, token="u" * 48,
                     enabled_groups={"status"})
        self.addCleanup(server.stop)
        self.server = server
        self.port = server.port
        body = {"jsonrpc": "2.0", "id": 1,
                "method": "tools/call", "params": {"name": "get_radio_status", "arguments": {}}}
        self.assertEqual(self.request(body, token="u" * 48)[0], 200)
        status, response = self.request({**body, "id": 2}, token="u" * 48)
        self.assertEqual(status, 429)
        self.assertEqual(response["error"]["code"], -32100)
        self.assertEqual(len(self.calls), 1)

    def test_library_read_tools_use_the_background_dispatcher(self):
        self.server.stop()
        read_calls = []
        server = MCPServer(
            lambda operation, arguments: self.calls.append((operation, arguments)),
            read_dispatch=lambda operation, arguments: read_calls.append(
                (operation, arguments)) or {"tracks": []})
        server.start(host="127.0.0.1", port=0, token="v" * 48,
                     enabled_groups={"library_read"})
        self.server = server
        self.port = server.port

        status, response = self.request({"jsonrpc": "2.0", "id": 8,
            "method": "tools/call", "params": {
                "name": "search_library", "arguments": {"query": "jazz"}}},
            token="v" * 48)

        self.assertEqual(status, 200)
        self.assertEqual(self.calls, [])
        self.assertEqual(read_calls, [("mcp:search_library", {"query": "jazz"})])
        self.assertIn('"tracks":[]', response["result"]["content"][0]["text"])

    def test_track_mutations_resolve_opaque_ids_before_qt_dispatch(self):
        self.server.stop()
        path = r"C:\Music\song.mp3"
        resolved = {"track_123": path}
        read_calls = []
        dispatched = []
        server = MCPServer(
            lambda operation, arguments: dispatched.append((operation, arguments)) or {"ok": True},
            read_dispatch=lambda operation, arguments: read_calls.append(
                (operation, arguments)) or resolved)
        server.start(host="127.0.0.1", port=0, token="w" * 48,
                     enabled_groups={"library_write"})
        self.server = server
        self.port = server.port

        status, response = self.request({"jsonrpc": "2.0", "id": 9,
            "method": "tools/call", "params": {
                "name": "update_track_metadata",
                "arguments": {"track_id": "track_123", "fields": {"title": "New"}}}},
            token="w" * 48)

        self.assertEqual(status, 200)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(read_calls, [("mcp:resolve_track_ids", {"track_ids": ["track_123"]})])
        self.assertEqual(dispatched[0][0], "mcp:update_track_metadata")
        self.assertEqual(dispatched[0][1]["_resolved_track_paths"], resolved)

    def test_browser_origin_is_bound_to_the_local_listener(self):
        status, _response = self.request({"jsonrpc": "2.0", "id": 1,
            "method": "tools/list", "params": {}}, origin="http://attacker.example")
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
