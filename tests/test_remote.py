from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import bench_crew, bench_server, cues, remote
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]
OWN = "100.64.0.1"
USER = "100.64.0.5"
AGENT = "100.64.0.6"
STRANGER = "100.64.0.9"
STUB = f"""#!/bin/sh
echo "$*" >> "$(dirname "$0")/calls.log"
case "$1" in
  ip) echo {OWN} ;;
  whois)
    case "$3" in
      {USER}) echo '{{"Node": {{"Name": "laptop.example.ts.net.", "Tags": null}}, "UserProfile": {{"LoginName": "user@example.com"}}}}' ;;
      {AGENT}) echo '{{"Node": {{"Name": "agent.example.ts.net.", "Tags": ["tag:agent"]}}, "UserProfile": {{"LoginName": "tagged-devices"}}}}' ;;
      *) echo "no match for $3" >&2; exit 1 ;;
    esac ;;
  *) exit 2 ;;
esac
"""


class _TailnetCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        stub = self.bin / "tailscale"
        stub.write_text(STUB)
        stub.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = WorkbenchConfig(repo_root=Path(tmp.name), projects_root=Path(tmp.name), workbench_home=self.state)

    def server_mode(self) -> None:
        cues.write_declared(cues.crew_dir(self.config) / "dispatcher.json", {"mode": "server"})

    def calls(self) -> list[str]:
        log = self.bin / "calls.log"
        return log.read_text().splitlines() if log.exists() else []


class StoreTests(_TailnetCase):
    def test_remote_first_on_an_empty_state_makes_a_private_crew_store_with_the_cue_tables(self) -> None:
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        remote.audit(self.config, {"decision": "refused", "reason": "not a tailnet peer"})
        conn = remote._open(self.config)
        self.addCleanup(conn.close)
        for name in ("crew.sqlite", "crew.sqlite-wal", "crew.sqlite-shm"):
            self.assertEqual(stat.S_IMODE((self.state / name).stat().st_mode), 0o600, name)
        self.assertEqual(remote.crew_result(self.config, ["*"]), {"available": True, "items": []})
        for path, route in bench_crew.ROUTES.items():
            with self.subTest(path=path):
                self.assertEqual(route(self.config, {})[0], 200)


class BindTests(_TailnetCase):
    def test_local_mode_refuses_any_non_loopback_bind(self) -> None:
        for address in (OWN, "0.0.0.0", "192.168.1.20", "bench.example"):
            with self.assertRaisesRegex(ValueError, "server mode only"):
                remote.gate_for(self.config, address)
        self.assertEqual(self.calls(), [])

    def test_loopback_needs_no_gate(self) -> None:
        self.server_mode()
        for address in ("127.0.0.1", "localhost", "::1"):
            self.assertIsNone(remote.gate_for(self.config, address))

    def test_every_interface_is_refused_even_in_server_mode(self) -> None:
        self.server_mode()
        for address in ("0.0.0.0", "::"):
            with self.assertRaisesRegex(ValueError, "never every interface"):
                remote.gate_for(self.config, address)

    def test_only_the_exact_tailnet_address_binds(self) -> None:
        self.server_mode()
        for address in ("100.64.0.2", "192.168.1.20"):
            with self.assertRaisesRegex(ValueError, "not this node's tailnet address"):
                remote.gate_for(self.config, address)
        with self.assertRaisesRegex(ValueError, "not a name"):
            remote.gate_for(self.config, "bench.example")
        self.assertEqual(remote.gate_for(self.config, OWN).own_ip, ipaddress.ip_address(OWN))

    def test_a_failing_tailscale_refuses_the_bind(self) -> None:
        self.server_mode()
        (self.bin / "tailscale").write_text("#!/bin/sh\necho not logged in >&2\nexit 1\n")
        with self.assertRaisesRegex(ValueError, "not logged in"):
            remote.gate_for(self.config, OWN)

    def test_cli_reports_server_mode_only_in_local_mode(self) -> None:
        env = dict(os.environ, AGENT_WORKBENCH_STATE_DIR=str(self.state))
        result = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "bench", "--bind", OWN, "--port", "0"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("server mode only", result.stdout)


class GateTests(_TailnetCase):
    """A loopback server with a tailnet gate attached; each test picks the peer address the gate sees."""

    def setUp(self) -> None:
        super().setUp()
        self.server_mode()
        self.server = bench_server.make_server(self.config, port=0)
        self.port = self.server.server_address[1]
        self.server.remote = remote.Gate(self.config, ipaddress.ip_address(OWN))
        self.server.allowed_hosts.add(f"{OWN}:{self.port}")
        self.peer = USER

        test = self

        def setup(handler) -> None:
            socketserver.StreamRequestHandler.setup(handler)
            handler.client_address = (test.peer, 40000)

        patcher = mock.patch.object(bench_server._Handler, "setup", setup)
        patcher.start()
        self.addCleanup(patcher.stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        sent = {"Host": f"{OWN}:{self.port}", **(headers or {})}
        if body is not None:
            sent["Content-Length"] = str(len(body))
            sent["Content-Type"] = "application/json"
        for name, value in sent.items():
            conn.putheader(name, value)
        conn.endheaders(body)
        response = conn.getresponse()
        return response, response.read()

    def rpc(self, method: str, params: dict | None = None, **headers: str):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
        response, raw = self.request("POST", "/mcp", body, headers)
        return response.status, (json.loads(raw) if response.headers.get("Content-Type") == "application/json" else raw)

    def call(self, tool: str, arguments: dict | None = None):
        return self.rpc("tools/call", {"name": tool, "arguments": arguments or {}})

    def audit(self) -> list[dict]:
        return remote.audit_rows(self.config, 1000)["items"]

    def allow(self, text: str, mode: int = 0o600) -> None:
        path = self.state / remote.ALLOW_FILE
        path.write_text(text)
        path.chmod(mode)

    def test_forged_identity_header_from_the_node_itself_is_refused(self) -> None:
        self.peer = OWN
        status, body = self.rpc("tools/list", **{"Tailscale-User-Login": "user@example.com"})
        self.assertEqual(status, 403)
        self.assertIn(b"this node itself", body)
        self.assertEqual(self.audit()[0]["decision"], "refused")

    def test_identity_header_from_a_peer_is_refused(self) -> None:
        status, body = self.rpc("tools/list", **{"Tailscale-User-Login": "someone@example.com"})
        self.assertEqual(status, 403)
        self.assertIn(b"identity header", body)

    def test_peer_outside_the_tailnet_is_refused_without_whois(self) -> None:
        for peer in ("127.0.0.1", "192.168.1.5"):
            self.peer = peer
            status, body = self.rpc("tools/list")
            self.assertEqual(status, 403)
            self.assertIn(b"not on the tailnet", body)
        self.assertEqual(self.calls(), [])

    def test_unknown_tailnet_peer_is_refused(self) -> None:
        self.peer = STRANGER
        status, body = self.rpc("tools/list")
        self.assertEqual(status, 403)
        self.assertIn(b"whois", body)

    def test_bad_origin_gets_403(self) -> None:
        status, body = self.rpc("tools/list", Origin="http://evil.example")
        self.assertEqual(status, 403)
        self.assertIn(b"forbidden origin", body)
        status, body = self.rpc("tools/list", Origin=f"http://{OWN}:{self.port}")
        self.assertEqual(status, 200)

    def test_bad_host_gets_403(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        response, raw = self.request("POST", "/mcp", body, {"Host": "evil.example"})
        self.assertEqual(response.status, 403)

    def test_each_request_writes_exactly_one_audit_row(self) -> None:
        requests = [
            lambda: self.rpc("tools/list"),
            lambda: self.call("crew_status"),
            lambda: self.call("brain_remember", {"content": "x"}),
            lambda: self.rpc("tools/list", Origin="http://evil.example"),
            lambda: self.request("GET", "/api/notes?token=wrong"),
            lambda: self.request("GET", "/mcp"),
            lambda: self.request("DELETE", "/mcp"),
            lambda: self.request("POST", "/api/notes", b"{}"),
        ]
        for number, send in enumerate(requests, 1):
            send()
            self.assertEqual(len(self.audit()), number, number)
        rows = self.audit()
        self.assertEqual([row["decision"] for row in reversed(rows)],
                         ["allowed", "allowed", "refused", "refused", "admitted", "refused", "refused", "refused"])
        self.assertTrue(all(row["login"] == "user@example.com" for row in rows))
        self.assertFalse(any("token" in (row["path"] or "") for row in rows))

    def test_audit_keeps_a_hash_of_the_arguments_not_the_text(self) -> None:
        self.allow("user@example.com remote_send\n")
        self.call("remote_send", {"target": "web", "text": "very private words"})
        row = self.audit()[0]
        self.assertEqual(row["tool"], "remote_send")
        self.assertEqual(row["args_sha256"], remote.args_digest({"target": "web", "text": "very private words"}))
        self.assertNotIn("private", json.dumps(row))

    def test_read_only_tools_by_default(self) -> None:
        status, body = self.rpc("tools/list")
        self.assertEqual(status, 200)
        self.assertEqual([tool["name"] for tool in body["result"]["tools"]], ["crew_status", "crew_result"])
        status, body = self.call("remote_send", {"target": "web", "text": "hi"})
        self.assertEqual(status, 403)
        status, body = self.call("crew_status")
        self.assertEqual(status, 200)
        self.assertFalse(body["result"]["isError"])

    def test_grant_applies_to_its_principal_only(self) -> None:
        self.allow("# grants\ntag:agent remote_send web-*\n")
        self.peer = AGENT
        names = [tool["name"] for tool in self.rpc("tools/list")[1]["result"]["tools"]]
        self.assertIn("remote_send", names)
        self.peer = USER
        names = [tool["name"] for tool in self.rpc("tools/list")[1]["result"]["tools"]]
        self.assertNotIn("remote_send", names)

    def test_target_outside_the_glob_is_refused(self) -> None:
        self.allow("tag:agent remote_send web-*\n")
        self.peer = AGENT
        status, body = self.call("remote_send", {"target": "api", "text": "hi"})
        self.assertEqual(status, 403)
        self.assertIn(b"target not allowed", body)
        self.assertEqual(remote.inbox(self.config)["items"], [])

    def test_remote_message_is_held_until_a_human_releases_it(self) -> None:
        self.allow("tag:agent remote_send web-*\n")
        self.peer = AGENT
        status, body = self.call("remote_send", {"target": "web-1", "text": "please rerun the build"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["structuredContent"]["state"], "held")
        [held] = remote.inbox(self.config)["items"]
        self.assertEqual((held["state"], held["target"], held["principal"]), ("held", "web-1", "tag:agent"))
        self.assertEqual(remote.decide(self.config, held["id"], "released")["state"], "released")
        self.assertEqual(remote.inbox(self.config)["items"], [])
        with self.assertRaisesRegex(ValueError, "no held message"):
            remote.decide(self.config, held["id"], "dropped")

    def test_human_only_actions_are_not_reachable_on_mcp(self) -> None:
        self.assertEqual(set(remote.REMOTE_TOOLS), {"crew_status", "crew_result", "remote_send"})
        for tool in ("remote_release", "brain_remember", "cue_resume"):
            status, body = self.call(tool, {"id": 1})
            self.assertEqual(status, 403, tool)
            self.assertIn(b"tool not allowed", body)
        self.allow("tag:agent remote_send,remote_release\n")
        self.peer = AGENT
        status, body = self.rpc("tools/list")
        self.assertEqual(status, 403)
        self.assertIn(b"not a remote tool: remote_release", body)

    def test_allow_file_others_can_read_is_refused(self) -> None:
        self.allow("tag:agent remote_send\n", mode=0o644)
        status, body = self.rpc("tools/list")
        self.assertEqual(status, 403)
        self.assertIn(b"mode 0600", body)

    def test_oversized_body_is_refused(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * remote.MAX_BODY}}).encode()
        response, _ = self.request("POST", "/mcp", body)
        self.assertEqual(response.status, 413)
        self.assertEqual(self.audit()[0]["reason"], f"body over {remote.MAX_BODY} bytes")

    def test_rate_limited_per_principal(self) -> None:
        with mock.patch.object(remote, "RATE_LIMIT", 2):
            self.assertEqual(self.rpc("ping")[0], 200)
            self.assertEqual(self.rpc("ping")[0], 200)
            response_status, _ = self.rpc("ping")
            self.assertEqual(response_status, 429)
            self.peer = AGENT
            self.assertEqual(self.rpc("ping")[0], 200)

    def test_whois_is_cached(self) -> None:
        self.rpc("ping")
        self.rpc("ping")
        self.assertEqual([line for line in self.calls() if line.startswith("whois")], [f"whois --json {USER}"])

    def test_notification_gets_202(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        response, raw = self.request("POST", "/mcp", body)
        self.assertEqual((response.status, raw), (202, b""))

    def test_bench_writes_are_refused_on_the_tailnet(self) -> None:
        headers = {
            "Cookie": f"{self.server.cookie_name}={self.server.session}",
            "Origin": f"http://{OWN}:{self.port}",
            bench_server.CSRF_HEADER: self.server.csrf,
        }
        self.server.allow_writes = True
        with mock.patch("agent_workbench.bench_actions.run") as run:
            response, _ = self.request("POST", "/api/actions/stop", b"{}", headers)
        self.assertEqual(response.status, 405)
        run.assert_not_called()
        self.assertEqual(self.audit()[0]["decision"], "refused")

    def test_bench_pages_still_need_the_token(self) -> None:
        response, _ = self.request("GET", "/api/notes")
        self.assertEqual(response.status, 403)
        response, _ = self.request("GET", f"/?token={self.server.token}")
        self.assertEqual(response.status, 302)

    def test_crew_result_shows_only_targets_the_principal_may_read(self) -> None:
        with cues._open(self.config) as conn:
            for queue_id, target in ((1, "web-1"), (2, "api")):
                conn.execute(
                    "insert into queue(id, cue_id, target, state, created_at) values(?, 7, ?, 'done', 0)", (queue_id, target)
                )
                conn.execute(
                    "insert into runs(queue_id, mode, started_at, status, output_tail) values(?, 'headless', 0, 'ok', ?)",
                    (queue_id, f"done on {target} password='hunter2hunter2'"),
                )
        conn.close()
        self.allow("tag:agent crew_result web-*\n")
        self.peer = AGENT
        items = self.call("crew_result")[1]["result"]["structuredContent"]["items"]
        self.assertEqual([item["target"] for item in items], ["web-1"])
        self.peer = USER
        status, body = self.call("crew_result", {"cue_id": 7})
        self.assertEqual(len(body["result"]["structuredContent"]["items"]), 2)
        self.assertNotIn("hunter2", json.dumps(body))

    def raw(self, data: bytes) -> bytes:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(data)
        return sock.recv(200)

    def test_handler_times_out_slow_clients(self) -> None:
        self.assertEqual(bench_server._Handler.timeout, 30)

    def test_short_body_times_out_with_an_audit_row(self) -> None:
        with mock.patch.object(bench_server._Handler, "timeout", 1):
            reply = self.raw(
                f"POST /mcp HTTP/1.1\r\nHost: {OWN}:{self.port}\r\nContent-Type: application/json\r\n"
                "Content-Length: 100\r\n\r\n{".encode()
            )
        self.assertIn(b" 408 ", reply)
        self.assertEqual([row["reason"] for row in self.audit()], ["body timed out"])

    def test_malformed_bodies_are_answered_and_audited(self) -> None:
        head = f"POST /mcp HTTP/1.1\r\nHost: {OWN}:{self.port}\r\nContent-Type: application/json\r\n".encode()
        self.assertIn(b" 411 ", self.raw(head + b"Content-Length: \xb2\r\n\r\nab"))
        deep = b"[" * 16000
        self.assertIn(b" 400 ", self.raw(head + b"Content-Length: %d\r\n\r\n" % len(deep) + deep))
        self.assertEqual([row["reason"] for row in reversed(self.audit())], ["Content-Length required", "body is not JSON"])

    def test_unexpected_error_is_answered_and_audited(self) -> None:
        with mock.patch.object(remote, "granted", side_effect=KeyError("boom")):
            status, body = self.rpc("tools/list")
        self.assertEqual(status, 400)
        self.assertEqual([row["reason"] for row in self.audit()], ["bad request: KeyError"])

    def test_localhost_is_not_an_allowed_host_or_origin(self) -> None:
        status, body = self.rpc("tools/list", Origin=f"http://localhost:{self.port}")
        self.assertEqual(status, 403)
        self.assertIn(b"forbidden origin", body)
        response, raw = self.request("GET", "/", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(response.status, 403)

    def test_mcp_needs_a_json_content_type(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        head = f"POST /mcp HTTP/1.1\r\nHost: {OWN}:{self.port}\r\nContent-Type: text/plain\r\n".encode()
        self.assertIn(b" 415 ", self.raw(head + b"Content-Length: %d\r\n\r\n" % len(body) + body))

    def test_a_rate_limited_flood_writes_one_row_then_a_summary(self) -> None:
        with mock.patch.object(remote, "RATE_LIMIT", 3), mock.patch.object(remote, "RATE_WINDOW_S", 1):
            for _ in range(10):
                self.request("GET", "/", headers={"Host": "evil.example"})
            reasons = [row["reason"] for row in reversed(self.audit())]
            self.assertEqual(reasons, ["forbidden host"] * 3 + ["rate limited"])
            time.sleep(1.2)
            response, _ = self.request("GET", "/")
        self.assertEqual(response.status, 403)
        reasons = [row["reason"] for row in reversed(self.audit())]
        self.assertEqual(reasons[4:], ["rate_limited: 6 suppressed", None])


class GrantTests(_TailnetCase):
    def test_a_grant_replaces_the_default_glob(self) -> None:
        path = self.state / remote.ALLOW_FILE
        self.state.mkdir()
        path.write_text("tag:agent crew_result web-*\n")
        path.chmod(0o600)
        tools = remote.granted(self.config, {"login": None, "tags": ["tag:agent"]})
        self.assertEqual(tools, {"crew_status": ["*"], "crew_result": ["web-*"]})


if __name__ == "__main__":
    unittest.main()
