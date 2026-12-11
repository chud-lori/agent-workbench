from __future__ import annotations

import http.client
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from agent_workbench import bench_server, brain, knowledge, ledger, rules
from agent_workbench.config import WorkbenchConfig
from agent_workbench.scanners import redact, scan_secrets

REPO = Path(__file__).resolve().parents[1]
ENVELOPE = {"generated_at", "source_updated_at", "stale_after_s", "counts", "items", "next_cursor"}
# Assembled at runtime so no token shape sits in the source for the commit gate to flag.
GH_TOKEN = "gh" + "p_" + "A1b2C3d4" * 5
JWT = "ey" + "JhbGciOiJIUzI1NiJ9.ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"


def _start(server) -> None:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


class RedactTests(unittest.TestCase):
    def assertMasked(self, text: str, kept: str = "") -> str:
        masked = redact(text)
        self.assertIn("[redacted]", masked, text)
        if kept:
            self.assertIn(kept, masked)
        return masked

    def test_bearer_header(self) -> None:
        masked = self.assertMasked("Authorization: Bearer abcDEF0123456789xyz.more", kept="Authorization: Bearer ")
        self.assertNotIn("abcDEF0123456789", masked)
        self.assertEqual(redact("we pass bearer tokens around"), "we pass bearer tokens around")

    def test_url_userinfo(self) -> None:
        masked = self.assertMasked("clone https://deploy:s3cretpass@git.example.com/repo.git", kept="@git.example.com/repo.git")
        self.assertNotIn("s3cretpass", masked)
        self.assertEqual(redact("ssh://git@git.example.com/repo"), "ssh://git@git.example.com/repo")

    def test_mongodb_uri_keeps_scheme_and_host(self) -> None:
        self.assertEqual(redact("mongodb+srv://app:pw1234@db.example.com/x"), "mongodb+srv://[redacted]@db.example.com/x")

    def test_github_tokens(self) -> None:
        self.assertNotIn(GH_TOKEN, self.assertMasked(f"token {GH_TOKEN} leaked"))
        fine_grained = "github" + "_pat_" + "11ABCDEFG0" * 3
        self.assertNotIn(fine_grained, self.assertMasked(fine_grained))

    def test_sk_keys(self) -> None:
        key = "sk-" + "proj-" + "Zx9" * 10
        self.assertNotIn(key, self.assertMasked(f"OPENAI {key}"))
        self.assertEqual(redact("a task-list item"), "a task-list item")

    def test_jwt(self) -> None:
        self.assertNotIn("dozjgNryP4J3", self.assertMasked(f"cookie={JWT}"))

    def test_env_lines(self) -> None:
        for line in ("DB_PASSWORD=hunter22", "API_KEY=abcd1234", "CLIENT_SECRET=xyzzy-42", "SLACK_TOKEN=plainvalue"):
            key = line.split("=")[0]
            self.assertEqual(redact(line), f"{key}=[redacted]", line)
        self.assertEqual(redact("MAX_TOKENS=4096"), "MAX_TOKENS=4096")
        self.assertEqual(redact("path=/usr/local"), "path=/usr/local")

    def test_quoted_assignment(self) -> None:
        self.assertEqual(redact('password: "correcthorsebattery"'), 'password: "[redacted]"')

    def test_private_key_block_is_masked_whole(self) -> None:
        header = "-----BEGIN " + "RSA PRIVATE KEY-----"
        footer = "-----END " + "RSA PRIVATE KEY-----"
        masked = redact(f"before\n{header}\nMIIBOgIBAAJBAKj34\n{footer}\nafter")
        self.assertEqual(masked, "before\n[redacted]\nafter")
        self.assertNotIn("MIIBOg", redact(f"{header}\nMIIBOgIBAAJBAKj34 truncated paste"))

    def test_aws_and_slack(self) -> None:
        self.assertEqual(redact("AKIA" + "ABCDEFGHIJKLMNOP"), "[redacted]")
        self.assertEqual(redact("xox" + "b-1234567890-abcdefghijklmnop"), "[redacted]")

    def test_env_example_placeholder_is_masked_but_not_a_doctor_finding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env.example").write_text("API_KEY=xyz\nDB_PASSWORD=changeme\n")
            config = WorkbenchConfig(
                repo_root=root, projects_root=root, codex_home=root / "codex", claude_home=root / "claude",
                work_mcp_root=root / "work-mcp", workbench_home=root / "state",
            )
            self.assertEqual([finding.title for finding in scan_secrets(config)], [])
        self.assertEqual(redact("API_KEY=xyz"), "API_KEY=[redacted]")

    def test_dict_keys_are_masked_too(self) -> None:
        masked = bench_server.redact_strings({"counts": {GH_TOKEN: 1}})
        self.assertEqual(masked, {"counts": {"[redacted]": 1}})

    def test_masking_is_idempotent(self) -> None:
        text = f"Bearer {GH_TOKEN} and API_KEY={GH_TOKEN}"
        self.assertEqual(redact(redact(text)), redact(text))


class TokenTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"

    def test_token_persists_in_an_owner_only_file(self) -> None:
        first = bench_server.load_token(self.state)
        path = self.state / bench_server.TOKEN_FILE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(bench_server.load_token(self.state), first)

    def test_rotate_replaces_the_token(self) -> None:
        first = bench_server.load_token(self.state)
        second = bench_server.load_token(self.state, rotate=True)
        self.assertNotEqual(first, second)
        self.assertEqual(bench_server.load_token(self.state), second)

    def test_loose_permissions_are_tightened(self) -> None:
        bench_server.load_token(self.state)
        path = self.state / bench_server.TOKEN_FILE
        path.chmod(0o644)
        bench_server.load_token(self.state)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class BindTests(unittest.TestCase):
    def test_loopback_is_accepted(self) -> None:
        for address, bound in (("127.0.0.1", "127.0.0.1"), ("localhost", "127.0.0.1"), ("127.0.0.2", "127.0.0.2"), ("::1", "::1")):
            self.assertEqual(bench_server.check_bind(address), bound)

    def test_anything_else_is_refused(self) -> None:
        for address in ("0.0.0.0", "::", "192.168.1.20", "100.64.0.1", "bench.example", ""):
            with self.assertRaisesRegex(ValueError, r"server mode only \(see #64\)"):
                bench_server.check_bind(address)

    def test_cli_refuses_a_public_bind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_WORKBENCH_STATE_DIR=tmp)
            result = subprocess.run(
                [sys.executable, str(REPO / "run_cli.py"), "bench", "--bind", "0.0.0.0", "--port", "0"],
                capture_output=True, text=True, env=env, timeout=60,
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("server mode only (see #64)", result.stdout)


class _ServerCase(unittest.TestCase):
    server = None

    @classmethod
    def serve(cls, config: WorkbenchConfig, **kwargs) -> None:
        cls.server = bench_server.make_server(config, **kwargs)
        cls.port = cls.server.server_address[1]
        cls.cookie = f"{cls.server.cookie_name}={cls.server.session}"
        _start(cls.server)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, path: str, headers: dict[str, str] | None = None, cookie: bool = True, method: str = "GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest(method, path, skip_host=True)
        sent = {"Host": f"127.0.0.1:{self.port}", **({"Cookie": self.cookie} if cookie else {}), **(headers or {})}
        for name, value in sent.items():
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        return response, response.read()

    def get(self, path: str) -> dict:
        response, body = self.request(path)
        self.assertEqual(response.status, 200, (path, body[:200]))
        return json.loads(body)


class BenchTests(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.config = WorkbenchConfig(workbench_home=Path(cls.tmp.name))
        remember = lambda content, **kw: brain.remember(content, config=cls.config, **kw)["id"]
        cls.base = remember("queue workers retry three times", kind="fact", project="api", tags=["queue"])
        cls.old = remember("deploys go to the blue cluster", kind="decision", project="api")
        cls.new = remember("deploys go to the green cluster", kind="decision", project="api", supersedes=[cls.old])
        cls.newest = remember("deploys go to the teal cluster", kind="decision", project="api", supersedes=[cls.new])
        cls.citer = remember(f"retries stampede, per fact#{cls.base} and brain#9999", kind="gotcha", tags=["queue", "ops"])
        cls.secret = remember(f"the retry worker logged Authorization: Bearer {GH_TOKEN} and {JWT}", kind="note", project="web")
        cls.done = remember("todo: rotate the staging key", kind="todo", project="web")
        brain.resolve(cls.done, config=cls.config)
        brain.recall("stampede", config=cls.config)
        rules.remember_rule("Run the slow suite before merging", scope="repo:api", config=cls.config)
        rules.remember_rule("Write plain status updates", scope="audience:qa", config=cls.config)
        cls.serve(cls.config, allowed_hosts=("bench.test",))

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    def test_token_link_sets_a_strict_cookie_and_drops_the_token(self) -> None:
        response, _ = self.request(f"/?{urlencode({'token': self.server.token, 'keep': 'me'})}", cookie=False)
        self.assertEqual(response.status, 302)
        self.assertEqual(response.getheader("Location"), "/?keep=me")
        cookie = response.getheader("Set-Cookie")
        self.assertTrue(cookie.startswith(f"{self.server.cookie_name}={self.server.session};"))
        for attribute in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(attribute, cookie)
        self.assertEqual(self.request("/", headers={"Cookie": cookie.split(";")[0]}, cookie=False)[0].status, 200)

    def test_the_cookie_never_carries_the_persistent_token(self) -> None:
        saved = (self.config.workbench_home / bench_server.TOKEN_FILE).read_text().strip()
        response, _ = self.request(f"/?token={saved}", cookie=False)
        value = response.getheader("Set-Cookie").split(";")[0].split("=", 1)[1]
        self.assertNotEqual(value, saved)
        self.assertNotIn(saved, response.getheader("Set-Cookie"))
        as_cookie = {"Cookie": f"{self.server.cookie_name}={saved}"}
        self.assertEqual(self.request("/api/notes", headers=as_cookie, cookie=False)[0].status, 403)

    def test_redirect_cannot_point_off_site(self) -> None:
        response, _ = self.request(f"//evil.example/x?token={self.server.token}", cookie=False)
        self.assertEqual(response.getheader("Location"), "/evil.example/x")

    def test_a_backslash_path_is_refused_not_redirected(self) -> None:
        for path in ("/\\evil.example/", "/\\/evil.example/", "/a\\b"):
            response, _ = self.request(f"{path}?token={self.server.token}", cookie=False)
            self.assertEqual(response.status, 400, path)
            self.assertIsNone(response.getheader("Location"), path)
            self.assertIsNone(response.getheader("Set-Cookie"), path)

    def test_wrong_token_link_is_refused_without_a_cookie(self) -> None:
        response, _ = self.request("/?token=wrong", cookie=False)
        self.assertEqual(response.status, 403)
        self.assertIsNone(response.getheader("Set-Cookie"))

    def test_allowed_host_extends_the_host_check(self) -> None:
        self.assertEqual(self.request("/api/notes", headers={"Host": f"bench.test:{self.port}"})[0].status, 200)
        self.assertEqual(self.request("/api/notes", headers={"Host": f"other.test:{self.port}"})[0].status, 403)

    def test_writes_are_refused(self) -> None:
        for method in ("POST", "PUT", "DELETE"):
            self.assertEqual(self.request("/api/notes", method=method)[0].status, 405)

    def test_list_endpoints_share_one_envelope(self) -> None:
        for path in ("/api/notes", "/api/notes?q=deploys", "/api/rules"):
            data = self.get(path)
            self.assertLessEqual(ENVELOPE, set(data), path)
            self.assertIsInstance(data["generated_at"], int)
            self.assertIsInstance(data["source_updated_at"], int)

    def test_every_count_is_a_filter_that_returns_its_rows(self) -> None:
        for base in ("/api/notes?status=all&limit=200", "/api/notes?limit=200", "/api/notes?q=deploys&limit=200", "/api/rules?status=all"):
            counts = self.get(base)["counts"]
            self.assertTrue(counts, base)
            for name, values in counts.items():
                for value, expected in values.items():
                    data = self.get(f"{base}&{urlencode({name: value})}")
                    self.assertEqual(data["total"], expected, (base, name, value))
                    self.assertEqual(len(data["items"]), expected, (base, name, value))

    def test_status_defaults_hide_resolved_and_superseded(self) -> None:
        ids = {item["id"] for item in self.get("/api/notes")["items"]}
        self.assertNotIn(self.done, ids)
        self.assertNotIn(self.old, ids)
        self.assertIn(self.newest, ids)
        self.assertEqual(self.get("/api/notes?status=all")["counts"]["status"], {"open": 4, "superseded": 2, "resolved": 1})
        self.assertEqual(self.get("/api/notes")["counts"]["status"], {"open": 4, "superseded": 2, "resolved": 1})

    def test_search_returns_readable_rows(self) -> None:
        item = self.get("/api/notes?q=stampede")["items"][0]
        self.assertEqual(item["id"], self.citer)
        for key in ("kind", "project", "title", "created_at", "recall_count", "snippet"):
            self.assertIn(key, item)
        self.assertEqual(item["recall_count"], 1)
        self.assertIn(["stampede", True], item["snippet"])

    def test_paging_with_a_cursor(self) -> None:
        first = self.get("/api/notes?status=all&limit=3")
        self.assertEqual(first["next_cursor"], "3")
        rest = self.get("/api/notes?status=all&limit=3&cursor=3")
        self.assertFalse({item["id"] for item in first["items"]} & {item["id"] for item in rest["items"]})
        self.assertIsNone(self.get("/api/notes?status=all&limit=200")["next_cursor"])

    def test_bad_parameters_are_400(self) -> None:
        for path in ("/api/notes?limit=0", "/api/notes?limit=x", "/api/notes?status=gone", "/api/graph?hops=9", "/api/rules?status=x"):
            self.assertEqual(self.request(path)[0].status, 400, path)

    def test_no_endpoint_returns_a_secret(self) -> None:
        for path in (
            "/api/notes?status=all&limit=200", "/api/notes?q=retry", f"/api/notes/{self.secret}",
            "/api/graph?all=1", f"/api/graph?focus={self.secret}",
        ):
            body = self.request(path)[1].decode()
            self.assertNotIn(GH_TOKEN, body, path)
            self.assertNotIn("dozjgNryP4J3", body, path)
            self.assertIn("[redacted]", body, path)

    def test_polling_health_writes_nothing(self) -> None:
        for _ in range(3):
            self.assertIn("items", self.get("/api/health/checks"))
        path = ledger.ledger_path(self.config)
        if path.exists():
            conn = sqlite3.connect(path)
            self.addCleanup(conn.close)
            table = conn.execute("select 1 from sqlite_master where name='brain_health_runs'").fetchall()
            self.assertEqual(conn.execute("select count(*) from brain_health_runs").fetchone()[0] if table else 0, 0)

    def test_etag_revalidates_to_304(self) -> None:
        response, _ = self.request("/api/notes")
        etag = response.getheader("ETag")
        again, body = self.request("/api/notes", headers={"If-None-Match": etag})
        self.assertEqual((again.status, body), (304, b""))
        static, _ = self.request("/bench/main.js", headers={"If-None-Match": self.request("/bench/main.js")[0].getheader("ETag")})
        self.assertEqual(static.status, 304)
        self.assertEqual(self.request("/api/notes", headers={"If-None-Match": '"stale"'})[0].status, 200)

    def test_note_page_links_both_ways_and_follows_the_supersedes_chain(self) -> None:
        note = self.get(f"/api/notes/{self.base}")
        self.assertEqual([item["id"] for item in note["cited_by"]], [self.citer])
        citer = self.get(f"/api/notes/{self.citer}")
        self.assertEqual([item["id"] for item in citer["cites"]], [self.base])
        self.assertEqual(citer["missing_refs"], [9999])
        middle = self.get(f"/api/notes/{self.new}")
        self.assertEqual([item["id"] for item in middle["replaces"]], [self.old])
        self.assertEqual([item["id"] for item in middle["replaced_by"]], [self.newest])
        oldest = self.get(f"/api/notes/{self.old}")
        self.assertEqual([item["id"] for item in oldest["replaced_by"]], [self.new, self.newest])
        self.assertEqual([item["id"] for item in self.get(f"/api/notes/{self.newest}")["replaces"]], [self.old, self.new])

    def test_rules_carry_their_counts(self) -> None:
        data = self.get("/api/rules")
        self.assertEqual(data["total"], 2)
        for key in ("statement", "scope", "surfaced_count", "corrected_count"):
            self.assertIn(key, data["items"][0])
        self.assertEqual(self.get("/api/rules?scope=repo:api")["items"][0]["statement"], "Run the slow suite before merging")

    def test_graph_opens_on_the_most_cited_note(self) -> None:
        data = self.get("/api/graph")
        self.assertEqual(data["focus"], self.base)
        self.assertEqual({node["id"] for node in data["nodes"]}, {self.base, self.citer})
        self.assertFalse(data["whole"])
        self.assertTrue(self.get("/api/graph?all=1")["whole"])

    def test_health_passes_on_a_warning_and_reports_an_error(self) -> None:
        empty_brain = {"generated_at": 1_700_000_000, "checks": [], "warning": "brain is empty"}
        with mock.patch.object(knowledge, "brain_health", create=True, return_value=empty_brain), \
                mock.patch.object(knowledge, "stores", create=True, return_value=[]):
            data = self.get("/api/health/checks")
        self.assertEqual((data["items"], data["warning"]), ([], "brain is empty"))
        with mock.patch.object(knowledge, "brain_health", create=True, return_value={"error": "unknown check: x"}), \
                mock.patch.object(knowledge, "stores", create=True, return_value=[]):
            self.assertEqual(self.get("/api/health/checks"), {"available": False, "reason": "unknown check: x"})

    def test_health_uses_the_installed_checks(self) -> None:
        checks = {
            "generated_at": 1_700_000_000,
            "checks": [
                {"check": "orphans", "count": 2, "sample_ids": [1, 2], "severity": "low", "cost_ms": 3, "suppressed": False, "reason": None},
                {"check": "dangling", "count": 1, "sample_ids": [5], "severity": "high", "cost_ms": 1, "suppressed": False, "reason": None},
            ],
        }
        store = {"store": "brain", "group": "memory", "answers": "what is true", "writers": ["agents"], "readers": ["recall"],
                 "when": "always", "path": f"key at https://u:pw12345@host.example", "size_bytes": 10, "items": 7}
        with mock.patch.object(knowledge, "brain_health", create=True, return_value=checks) as health, \
                mock.patch.object(knowledge, "stores", create=True, return_value=[store]):
            data = self.get("/api/health/checks")
            stores = self.get("/api/health/stores")
            high = self.get("/api/health/checks?severity=high")
        health.assert_called_with(state_dir=self.config.workbench_home, record=False)
        self.assertLessEqual(ENVELOPE, set(data))
        self.assertEqual(data["counts"], {"severity": {"high": 1, "low": 1}})
        self.assertEqual([row["check"] for row in high["items"]], ["dangling"])
        self.assertEqual(stores["items"][0]["path"], "key at https://[redacted]@host.example")


class SecretFacetTests(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.config = WorkbenchConfig(workbench_home=Path(cls.tmp.name))
        brain.remember("a note filed under a pasted token", project=f"web-{GH_TOKEN}", tags=[GH_TOKEN, "ops"], config=cls.config)
        brain.remember("a plain note", project="web", tags=["ops"], config=cls.config)
        rules.remember_rule("Keep tokens out of scopes", scope=f"repo:{GH_TOKEN}", config=cls.config)
        cls.serve(cls.config)

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    def test_facet_counts_mask_secrets_and_still_filter(self) -> None:
        for base in ("/api/notes?status=all", "/api/rules?status=all"):
            body = self.request(base)[1].decode()
            self.assertNotIn(GH_TOKEN.lower(), body.lower(), base)
            counts = json.loads(body)["counts"]
            self.assertTrue(any("[redacted]" in value for values in counts.values() for value in values), base)
            for name, values in counts.items():
                for value, expected in values.items():
                    data = self.get(f"{base}&{urlencode({name: value})}")
                    self.assertEqual(data["total"], expected, (base, name, value))


class FocusCutTests(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.config = WorkbenchConfig(workbench_home=Path(cls.tmp.name))
        cls.hub = brain.remember("the hub " + "é" * 200, config=cls.config)["id"]
        for n in range(160):
            title = f"citer {n} " + "ü" * 140
            brain.remember(f"{title}\nsee brain#{cls.hub}", project="a-long-project-name", tags=["t1", "t2", "t3"], config=cls.config)
        cls.serve(cls.config)

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    def test_focused_graph_stays_under_50_kb(self) -> None:
        response, body = self.request(f"/api/graph?focus={self.hub}&hops=3")
        self.assertEqual(response.status, 200)
        self.assertLess(len(body), 50_000)
        data = json.loads(body)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["nodes"][0]["id"], self.hub)
        self.assertGreater(len(self.request("/api/graph?all=1")[1]), 50_000)


class MissingBrainTests(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.serve(WorkbenchConfig(workbench_home=Path(cls.tmp.name)))

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    def test_missing_store_is_reported_not_an_error(self) -> None:
        self.assertEqual(self.request("/")[0].status, 200)
        for path in ("/api/notes", "/api/rules", "/api/graph", "/api/notes/1"):
            data = self.get(path)
            self.assertIs(data["available"], False, path)
            self.assertTrue(data["reason"], path)


if __name__ == "__main__":
    unittest.main()
