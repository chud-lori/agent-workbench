from __future__ import annotations

import hashlib
import importlib.util
import http.client
import json
import os
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from agent_workbench import bench_actions, bench_crew, bench_server, brain, cues, guards, ledger, unattended
from agent_workbench.config import WorkbenchConfig

from tests.test_bench import ENVELOPE, GH_TOKEN, _ServerCase

STAMP = ledger.STAMP


def _stamp(epoch: float) -> str:
    return time.strftime(STAMP, time.gmtime(epoch))


def _config(root: Path) -> WorkbenchConfig:
    return WorkbenchConfig(workbench_home=root / "state", claude_home=root / "claude")


def _isolate(case: type[unittest.TestCase], root: Path) -> None:
    """Guard telemetry reads its patterns file and settings from the environment; keep both in the temp dir."""
    patcher = mock.patch.dict(os.environ, {
        "AGENT_WORKBENCH_CLAUDE_HOME": str(root / "claude"),
        "AGENT_WORKBENCH_GUARD_PATTERNS": str(root / "patterns.txt"),
    })
    patcher.start()
    case.addClassCleanup(patcher.stop)


def _seed(config: WorkbenchConfig) -> dict[str, int]:
    """Invented crew, ledger and brain rows covering every row the bench reads."""
    now = int(time.time())
    ids: dict[str, int] = {}
    conn = cues._open(config)
    with conn:
        insert_cue = (
            "insert into cues(kind, spec, target, profile, prompt, next_fire_at, created_by, created_by_kind, reason, "
            "source_trust, depth, created_at) values(?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        ids["cue"] = conn.execute(insert_cue, (
            "time", json.dumps({"every": 3600}), "/tmp/project-a", "read-only", f"summarise the build log {GH_TOKEN}",
            now + 600, "agent-a", "agent", "nightly summary", "internal", 0, now,
        )).lastrowid
        ids["external"] = conn.execute(insert_cue, (
            "time", json.dumps({"at": now + 300}), "/tmp/project-b", "read-only", "join the call from the invite",
            now + 300, "agent-b", "agent", "an invite arrived", "external", 1, now,
        )).lastrowid
        ids["deep"] = conn.execute(insert_cue, (
            "time", json.dumps({"cron": "0 9 * * *"}), "/tmp/project-c", "read-only", "follow up the follow up",
            now + 900, "agent-c", "agent", "chained", "internal", 3, now,
        )).lastrowid
        insert_item = "insert into queue(cue_id, fire_at, target, state, wait_reason, created_at, finished_at) values(?,?,?,?,?,?,?)"
        ids["waiting"] = conn.execute(insert_item, (ids["cue"], now - 60, "/tmp/project-a", "waiting", "capacity", now, None)).lastrowid
        ids["failed_item"] = conn.execute(insert_item, (ids["cue"], now - 7200, "/tmp/project-a", "failed", None, now, now)).lastrowid
        ids["proof_item"] = conn.execute(insert_item, (ids["cue"], now - 3600, "/tmp/project-a", "done_unproven", None, now, now)).lastrowid
        insert_run = (
            "insert into runs(queue_id, mode, started_at, ended_at, status, output_tail, proof, proof_errors) "
            "values(?,?,?,?,?,?,?,?)"
        )
        noisy = "\x1b[31mred\x1b[0m\n" + "\n".join(f"line {n}" for n in range(300)) + f"\nAuthorization: Bearer {GH_TOKEN}\n\x1b[1mdone\x1b[0m"
        ids["failed_run"] = conn.execute(insert_run, (ids["failed_item"], "headless", now - 7000, now - 6900, "failed", noisy, "n/a", None)).lastrowid
        ids["proof_run"] = conn.execute(insert_run, (ids["proof_item"], "headless", now - 3500, now - 3400, "ok", "all good", "warning", "no proof check is available yet")).lastrowid
        conn.execute("insert into heartbeat(id, pid, at, mode, summary) values(1, 1, ?, 'local', '{}')", (now - 30,))
    conn.close()

    sessions = ledger._open_sessions(config)
    with sessions:
        sessions.execute(
            "insert into sessions(session_id, repo, branch, started_at, state, state_detail, state_at, started_by, crew) "
            "values(?,?,?,?,?,?,?,?,?)",
            ("sess-prompt-0001", "project-a", "main", _stamp(now - 600), "at_prompt", "permission: Bash", _stamp(now - 60), "cue", "crew-1"),
        )
        sessions.execute(
            "insert into sessions(session_id, repo, branch, started_at, state, state_at) values(?,?,?,?,?,?)",
            ("sess-work-0002", "project-b", "dev", _stamp(now - 300), "working", _stamp(now - 10)),
        )
        sessions.execute(ledger.CLAIMS_SCHEMA)
        sessions.execute("insert into claims(session_id, path, claimed_at) values(?,?,?)", ("sess-work-0002", "project-b/app.py", _stamp(now)))
    sessions.close()
    ids["guard_ask"] = unattended.file_ask(
        f"run rm -rf build with {GH_TOKEN}?", "irreversible delete", "skip", "a" * 64, rule="destructive", run_id="7",
        config=config,
    )
    guards._guard_log().log_event(
        "PreToolUse", "destructive", "deny", {"session_id": "sess-work-0002"}, detail_text="Bash: rm -rf build",
        state=config.workbench_home, ids={"run_id": "7", "cue_id": None, "chain_id": None},
    )
    ids["todo"] = brain.remember("todo: renew the test certificate", kind="todo", due="2020-01-01", config=config)["id"]
    ids["later"] = brain.remember("todo: plan the next sprint", kind="todo", due="2099-01-01", config=config)["id"]
    return ids


def _fake_asks(rows: list[dict]) -> types.ModuleType:
    """A stand-in with the asks module's API: list_asks(config, tab=None, limit=100), answer(...), AskError."""
    asks = types.ModuleType(bench_crew.ASKS_MODULE)
    where = {
        None: lambda row: True,
        "on_you": lambda row: row["status"] == "open" and row.get("on_kind", "human") == "human",
        "others": lambda row: row["status"] == "open" and row.get("on_kind") == "member",
        "unconfirmed": lambda row: row["status"] == "unconfirmed",
        "resolved": lambda row: row["status"] == "resolved",
    }

    def list_asks(config, tab=None, limit=100):
        kept = sorted((row for row in rows if where[tab](row)), key=lambda row: -row["id"])
        return {"available": True, "items": kept[:limit]}

    class AskError(ValueError):
        pass

    asks.list_asks, asks.AskError = list_asks, AskError
    asks.answer = mock.Mock(return_value={"status": "resolved"})
    return asks


def _snapshot(state: Path) -> dict[str, str]:
    """A digest of every store's rows, plus the list of files that are not SQLite side files."""
    digest = {}
    for path in sorted(state.rglob("*")):
        if path.is_dir() or path.name.endswith(("-wal", "-shm")):
            continue
        if path.suffix == ".sqlite":
            conn = sqlite3.connect(path)
            digest[path.name] = hashlib.sha256("\n".join(conn.iterdump()).encode()).hexdigest()
            conn.close()
        else:
            digest[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


class CrewReadTests(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        _isolate(cls, root)
        cls.config = _config(root)
        cls.ids = _seed(cls.config)
        cls.serve(cls.config)

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    LISTS = ("/api/overview", "/api/cues", "/api/queue", "/api/runs", "/api/reminders", "/api/crew", "/api/guard", "/api/asks")

    def test_every_list_shares_the_envelope(self) -> None:
        for path in self.LISTS:
            data = self.get(path)
            self.assertLessEqual(ENVELOPE, set(data), path)
            self.assertIsInstance(data["source_updated_at"], int, path)

    def test_every_count_is_a_filter_that_returns_its_rows(self) -> None:
        for base in self.LISTS:
            counts = self.get(base)["counts"]
            self.assertTrue(counts, base)
            for name, values in counts.items():
                for value, expected in values.items():
                    data = self.get(f"{base}?{urlencode({name: value})}")
                    self.assertEqual(len(data["items"]), expected, (base, name, value))

    def test_overview_lists_what_needs_a_person(self) -> None:
        data = self.get("/api/overview")
        kinds = {need["kind"] for need in data["items"]}
        self.assertEqual(
            kinds, {"ask", "failed_run", "proof_warning", "chain_limit", "external_cue", "reminder", "session"}
        )
        reminders = [need for need in data["items"] if need["kind"] == "reminder"]
        self.assertEqual([need["href"] for need in reminders], [f"#/brain/note/{self.ids['todo']}"])
        self.assertEqual(data["cards"]["asks_on_you"], 1)
        self.assertEqual(data["cards"]["failed_24h"], 1)
        self.assertEqual(data["cards"]["sessions_waiting"], 1)
        self.assertFalse(data["stop"]["engaged"])
        self.assertEqual(data["stale_after_s"], bench_crew.OVERVIEW_STALE_S)
        self.assertTrue(next(item for item in data["strip"] if item["name"] == "Dispatcher")["ok"])

    def test_needs_with_a_deadline_come_first(self) -> None:
        items = self.get("/api/overview")["items"]
        deadlines = [need["deadline_at"] for need in items if need["deadline_at"] is not None]
        self.assertEqual(deadlines, sorted(deadlines))
        self.assertIsNotNone(items[0]["deadline_at"])

    def test_cues_carry_why_trust_depth_and_last_run(self) -> None:
        cue = next(item for item in self.get("/api/cues")["items"] if item["id"] == self.ids["cue"])
        self.assertEqual((cue["group"], cue["created_by"], cue["reason"], cue["trust"]), ("recurring", "agent-a", "nightly summary", "internal"))
        self.assertEqual(cue["last_run"]["status"], "ok")
        self.assertEqual(self.get("/api/cues?trust=external")["items"][0]["id"], self.ids["external"])

    def test_queue_defaults_to_open_items_and_names_the_wait(self) -> None:
        data = self.get("/api/queue")
        self.assertEqual([(item["id"], item["wait_reason"]) for item in data["items"]], [(self.ids["waiting"], "capacity")])
        self.assertEqual(data["counts"]["stage"], {"open": 1, "finished": 2})
        self.assertEqual(len(self.get("/api/queue?stage=all")["items"]), 3)

    def test_run_output_is_capped_stripped_and_redacted(self) -> None:
        run = next(item for item in self.get("/api/runs?status=failed")["items"])
        tail = run["output_tail"]
        self.assertNotIn("\x1b", tail)
        self.assertLessEqual(len(tail.splitlines()), bench_crew.TAIL_LINES)
        self.assertNotIn(GH_TOKEN, tail)
        self.assertEqual([item["id"] for item in self.get(f"/api/runs?cue={self.ids['cue']}&proof=warning")["items"]], [self.ids["proof_run"]])

    def test_cap_tail_bounds_bytes(self) -> None:
        self.assertLessEqual(len(bench_crew.cap_tail("é" * 20_000).encode()), bench_crew.TAIL_BYTES)
        self.assertEqual(bench_crew.cap_tail("\x1b[1mbold\x1b[0m"), "bold")

    def test_reminders_split_due_from_upcoming(self) -> None:
        self.assertEqual(self.get("/api/reminders")["counts"]["due"], {"due": 1, "upcoming": 1})
        self.assertEqual([item["id"] for item in self.get("/api/reminders?due=due")["items"]], [self.ids["todo"]])

    def test_crew_shows_state_claims_and_epoch_times(self) -> None:
        rows = {row["session_id"]: row for row in self.get("/api/crew")["items"]}
        self.assertEqual(rows["sess-prompt-0001"]["state"], "at_prompt")
        self.assertEqual(rows["sess-prompt-0001"]["started"], "self")
        self.assertEqual(rows["sess-work-0002"]["claims"], ["project-b/app.py"])
        self.assertIsInstance(rows["sess-work-0002"]["state_at"], int)

    def test_guard_tab_counts_per_rule(self) -> None:
        data = self.get("/api/guard")
        rule = next(item for item in data["items"] if item["rule"] == "destructive")
        self.assertEqual((rule["deny_24h"], rule["deny_7d"]), (1, 1))
        self.assertIsInstance(rule["last_fired_at"], int)
        self.assertEqual([item["rule"] for item in self.get("/api/guard?decision=deny")["items"]], ["destructive"])

    def test_guard_asks_show_from_the_asks_store(self) -> None:
        ask = self.get("/api/asks")["items"][0]
        self.assertEqual(
            (ask["store"], ask["guard"], ask["tab"], ask["default_action"], ask["why_human"]),
            ("asks", True, "on_you", "do_not_run", "irreversible delete"),
        )

    def test_no_read_returns_a_secret(self) -> None:
        for path in (*self.LISTS, "/api/runs?status=all", "/api/queue?stage=all"):
            body = self.request(path)[1].decode()
            self.assertNotIn(GH_TOKEN, body, path)

    def test_reads_write_nothing(self) -> None:
        state = self.config.workbench_home
        before = _snapshot(state)
        opened: list[str] = []
        real = sqlite3.connect

        def connect(database, *args, **kwargs):
            opened.append(str(database))
            return real(database, *args, **kwargs)

        with mock.patch("sqlite3.connect", connect):
            for path in (*self.LISTS, "/api/watches", "/"):
                self.assertEqual(self.request(path)[0].status, 200, path)
        self.assertTrue(opened)
        self.assertEqual([name for name in opened if not name.endswith("?mode=ro")], [])
        self.assertEqual(_snapshot(state), before)

    def test_page_shell_has_a_section_and_script_per_page(self) -> None:
        response, body = self.request("/")
        html = body.decode()
        for page in ("overview", "cues", "crew", "asks", "watches", "brain", "health", "graph"):
            self.assertIn(f'id="page-{page}"', html)
        for name in ("overview", "cues", "crew", "asks", "watches"):
            self.assertEqual(self.request(f"/bench/{name}.js")[0].status, 200, name)
        self.assertIn(f'<meta name="bench-csrf" content="{self.server.csrf}">', html)
        self.assertIn('<meta name="bench-writes" content="off">', html)
        self.assertIn('id="b-stop"', html)
        self.assertNotIn("not built yet", html.lower())


class AdapterTests(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        _isolate(cls, root)
        cls.config = _config(root)
        cls.serve(cls.config)

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    def test_missing_stores_and_modules_are_empty_states(self) -> None:
        for path in ("/api/cues", "/api/queue", "/api/runs", "/api/reminders", "/api/crew", "/api/guard", "/api/asks", "/api/watches"):
            data = self.get(path)
            self.assertIs(data["available"], False, path)
            self.assertTrue(data["reason"], path)
        for path, module in (("/api/watches", "watches"), ("/api/asks", "asks")):
            if importlib.util.find_spec(f"agent_workbench.{module}") is None:
                self.assertIn("not installed", self.get(path)["reason"])
        overview = self.get("/api/overview")
        self.assertEqual(overview["items"], [])
        self.assertIsNone(overview["cards"]["asks_on_you"])

    def test_installed_asks_module_fills_the_tabs(self) -> None:
        asks = _fake_asks([
            {"id": 1, "question": "ship it?", "default_action": "hold", "status": "open", "on_kind": "human", "deadline_at": 1},
            {"id": 2, "question": "which host?", "default_action": "hold", "status": "open", "on_kind": "member", "on_whom": "m1"},
            {"id": 3, "question": "merge?", "default_action": "do_not_run", "status": "unconfirmed"},
        ])
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: asks}):
            data = self.get("/api/asks?tab=all")
            on_you = self.get("/api/asks")
        self.assertEqual(data["counts"]["tab"], {"on_you": 1, "others": 1, "unconfirmed": 1})
        self.assertIsNone(data["note"])
        self.assertEqual([item["id"] for item in on_you["items"]], [1])

    def test_an_open_ask_is_not_crowded_out_by_resolved_ones(self) -> None:
        resolved = [{"id": n, "question": f"old {n}", "default_action": "hold", "status": "resolved"} for n in range(2, 160)]
        asks = _fake_asks([{"id": 1, "question": "still open?", "default_action": "hold", "status": "open"}, *resolved])
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: asks}):
            on_you = self.get("/api/asks")
            overview = self.get("/api/overview")
        self.assertEqual([item["id"] for item in on_you["items"]], [1])
        self.assertEqual(overview["cards"]["asks_on_you"], 1)
        self.assertEqual([need["title"] for need in overview["items"]], ["still open?"])

    def test_guard_asks_from_the_asks_store_are_marked_and_their_action_is_masked(self) -> None:
        secret = "s3cr3tvalue123"
        asks = _fake_asks([{
            "id": 7, "question": "Run the deploy tool?", "default_action": "do_not_run", "status": "open",
            "approval_hash": "ab" * 32, "dedupe_key": "guard\x007\x00purge\x00" + "ab" * 32, "action_json": json.dumps({"argv": ["mytool", "--token", secret, "--password=hunter2x"],
                                                                   "env": {"API_KEY": "plainvalue99"}}),
        }])
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: asks}):
            response, body = self.request("/api/asks")
        text = body.decode()
        for leaked in (secret, "hunter2x", "plainvalue99", "ab" * 32):
            self.assertNotIn(leaked, text)
        item = json.loads(body)["items"][0]
        self.assertTrue(item["guard"])
        self.assertNotIn("action_json", item)
        self.assertNotIn("approval_hash", item)
        self.assertIn("mytool --token [redacted]", item["action_summary"])

    def test_redact_structure_masks_secret_keys_and_flags(self) -> None:
        masked = bench_crew.redact_structure({"argv": ["tool", "-p", "x", "--api-key", "abc"], "Cookie": "a=b", "n": 1})
        self.assertEqual(masked, {"argv": ["tool", "-p", "x", "--api-key", "[redacted]"], "Cookie": "[redacted]", "n": 1})

    def test_installed_watches_module_is_listed_with_metrics(self) -> None:
        watches = types.ModuleType(bench_crew.WATCHES_MODULE)
        now = int(time.time())
        watches.list_watches = lambda config: {"available": True, "items": [
            {"id": 4, "source": "git", "item_key": "main", "status": "active", "last_change_at": now},
            {"id": 5, "source": "file", "item_key": "notes.txt", "status": "unreadable", "last_change_at": None,
             "params_json": json.dumps({"path": "notes.txt", "password": "watchpass99"})},
        ]}
        watches.watch_metrics = lambda config: {"cued_share": 0.8, "wake_precision": 0.9}
        with mock.patch.dict(sys.modules, {bench_crew.WATCHES_MODULE: watches}):
            data = self.get("/api/watches")
            unreadable = self.get("/api/watches?status=unreadable")
        self.assertEqual(data["metrics"], {"cued_share": 0.8, "wake_precision": 0.9})
        self.assertEqual(data["counts"]["changed_24h"], {"yes": 1, "no": 1})
        self.assertEqual([item["id"] for item in unreadable["items"]], [5])
        self.assertEqual(unreadable["items"][0]["params_summary"], "path=notes.txt, password=[redacted]")


class _WriteCase(_ServerCase):
    allow_writes = False

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        _isolate(cls, root)
        cls.config = _config(root)
        cls.ids = _seed(cls.config)
        cls.serve(cls.config, allow_writes=cls.allow_writes)

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls.tmp.cleanup()

    def post(self, path: str, body: object = None, headers: dict[str, str] | None = None, cookie: bool = True):
        data = body if isinstance(body, bytes) else json.dumps(body if body is not None else {}).encode()
        sent = {
            "Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
            "Content-Type": "application/json", bench_server.CSRF_HEADER: self.server.csrf,
            "Content-Length": str(len(data)), **({"Cookie": self.cookie} if cookie else {}), **(headers or {}),
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", path, skip_host=True)
        for name, value in sent.items():
            conn.putheader(name, value)
        conn.endheaders()
        conn.send(data)
        response = conn.getresponse()
        return response, json.loads(response.read() or b"{}")

    def audit_rows(self) -> list[tuple[str, str, str]]:
        conn = sqlite3.connect(ledger.ledger_path(self.config))
        self.addCleanup(conn.close)
        return conn.execute(
            "select rule, decision, detail from guard_events where hook='bench' order by id"
        ).fetchall()

    def bench_rows(self) -> list[tuple]:
        path = self.config.workbench_home / bench_actions.AUDIT_FILE
        if not path.exists():
            return []
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute(
                "select actor, action, target, payload_redacted, result, remote, at, finished_at from bench_audit order by id"
            ).fetchall()

    def assertOneAudit(self, act, rule: str, decision: str):
        """One bench_audit row, finished, and one guard event per write attempt."""
        before, before_events = len(self.bench_rows()), len(self.audit_rows())
        result = act()
        rows, events = self.bench_rows(), self.audit_rows()
        self.assertEqual(len(rows), before + 1)
        self.assertEqual(len(events), before_events + 1)
        self.assertEqual(events[-1][:2], (rule, decision))
        actor, action, _target, _payload, outcome, remote, _at, finished = rows[-1]
        self.assertEqual((actor, action, remote), ("bench", rule.split(":", 1)[1], "127.0.0.1"))
        self.assertIsNotNone(finished)
        self.assertTrue(outcome.startswith({"deny": "refused", "log": ("done", "failed")}[decision]), outcome)
        return result


class WriteProtectionTests(_WriteCase):
    def test_a_post_without_csrf_is_403(self) -> None:
        for token in ("", "wrong"):
            response, _ = self.post("/api/actions/stop", headers={bench_server.CSRF_HEADER: token})
            self.assertEqual(response.status, 403)
        self.assertFalse(bench_crew.stop_state(self.config)["engaged"])

    def test_a_wrong_or_missing_origin_is_403(self) -> None:
        for origin in ("http://evil.example", f"http://127.0.0.1:{self.port + 1}", ""):
            response, data = self.post("/api/actions/stop", headers={"Origin": origin})
            self.assertEqual(response.status, 403, origin)
            self.assertIn("Origin", data["error"])

    def test_a_form_body_is_415(self) -> None:
        response, _ = self.post("/api/actions/stop", headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(response.status, 415)

    def test_no_session_cookie_is_403(self) -> None:
        self.assertEqual(self.post("/api/actions/stop", cookie=False)[0].status, 403)

    def test_refused_requests_are_not_audited_and_change_nothing(self) -> None:
        before = self.audit_rows()
        self.post("/api/actions/stop", headers={bench_server.CSRF_HEADER: "wrong"})
        self.assertEqual(self.audit_rows(), before)

    def test_reads_stay_get_only(self) -> None:
        self.assertEqual(self.request("/api/cues", method="POST")[0].status, 405)

    def test_resume_and_other_writes_need_allow_writes(self) -> None:
        for path, body in (
            ("/api/actions/resume", {"confirm": "resume"}),
            ("/api/actions/pause", {}),
            ("/api/actions/cancel", {"item_id": self.ids["waiting"]}),
            ("/api/actions/answer", {"id": self.ids["guard_ask"], "store": "guard", "approve": True}),
        ):
            name = path.rsplit("/", 1)[1]
            response, data = self.assertOneAudit(lambda: self.post(path, body), f"bench:{name}", "deny")
            self.assertEqual(response.status, 403, path)
            self.assertIn("--allow-writes", data["error"])
        self.assertEqual(unattended.get_ask(self.ids["guard_ask"], self.config)["status"], "open")

    def test_stop_works_without_allow_writes(self) -> None:
        response, data = self.assertOneAudit(lambda: self.post("/api/actions/stop"), "bench:stop", "log")
        self.assertEqual(response.status, 200, data)
        self.assertTrue(data["audited"])
        self.assertTrue(bench_crew.stop_state(self.config)["engaged"])
        self.assertTrue(self.get("/api/overview")["stop"]["engaged"])
        cues.resume(self.config)


class AllowedWriteTests(_WriteCase):
    allow_writes = True

    def test_shell_says_writes_are_on(self) -> None:
        self.assertIn('<meta name="bench-writes" content="on">', self.request("/")[1].decode())

    def test_resume_needs_the_typed_confirmation(self) -> None:
        self.post("/api/actions/stop")
        response, data = self.assertOneAudit(lambda: self.post("/api/actions/resume", {}), "bench:resume", "deny")
        self.assertEqual(response.status, 400)
        self.assertIn('type "resume"', data["error"])
        self.assertTrue(bench_crew.stop_state(self.config)["engaged"])
        response, _ = self.assertOneAudit(lambda: self.post("/api/actions/resume", {"confirm": "resume"}), "bench:resume", "log")
        self.assertEqual(response.status, 200)
        self.assertFalse(bench_crew.stop_state(self.config)["engaged"])

    def test_cancel_a_queue_item(self) -> None:
        response, data = self.assertOneAudit(
            lambda: self.post("/api/actions/cancel", {"item_id": self.ids["waiting"]}), "bench:cancel", "log"
        )
        self.assertEqual(response.status, 200, data)
        self.assertEqual(data["result"]["cancelled_items"], 1)
        states = {item["id"]: item["state"] for item in self.get("/api/queue?stage=all")["items"]}
        self.assertEqual(states[self.ids["waiting"]], "cancelled")

    def test_cancel_an_unknown_item_is_409(self) -> None:
        response, data = self.assertOneAudit(lambda: self.post("/api/actions/cancel", {"item_id": 9999}), "bench:cancel", "deny")
        self.assertEqual(response.status, 409)
        self.assertIn("no queue item", data["error"])

    def test_bad_bodies_are_400(self) -> None:
        for body in ({"item_id": "1"}, {"item_id": 1, "cue_id": 2}, [], {"member": "a", "chain": "b"}):
            path = "/api/actions/pause" if isinstance(body, dict) and "member" in body else "/api/actions/cancel"
            self.assertEqual(self.post(path, body)[0].status, 400, body)

    def test_member_pause_is_server_mode_only(self) -> None:
        response, data = self.post("/api/actions/pause", {"member": "sess-prompt-0001"})
        self.assertEqual(response.status, 409)
        self.assertIn("server mode only", data["error"])

    def test_answer_a_guard_ask(self) -> None:
        response, data = self.assertOneAudit(
            lambda: self.post("/api/actions/answer", {"id": self.ids["guard_ask"], "store": "asks", "approve": False}),
            "bench:answer", "log",
        )
        self.assertEqual(response.status, 200, data)
        ask = unattended.get_ask(self.ids["guard_ask"], self.config)
        self.assertEqual((ask["status"], ask["approved"], ask["answered_via"]), ("resolved", 0, "bench"))
        again, _ = self.post("/api/actions/answer", {"id": self.ids["guard_ask"], "store": "asks", "approve": True})
        self.assertEqual(again.status, 409)

    def test_answer_without_the_asks_module_is_501(self) -> None:
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: None}):
            response, data = self.post("/api/actions/answer", {"id": 1, "store": "asks", "answer": "yes"})
        self.assertEqual(response.status, 501)
        self.assertIn("not installed", data["error"])

    def test_answer_goes_through_the_asks_module(self) -> None:
        asks = _fake_asks([])
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: asks}):
            response, data = self.assertOneAudit(
                lambda: self.post("/api/actions/answer", {"id": 3, "store": "asks", "answer": "yes, ship it"}), "bench:answer", "log"
            )
        self.assertEqual(response.status, 200, data)
        asks.answer.assert_called_once_with(
            3, "yes, ship it", by="bench", via="bench", approve=None, config=self.config, bench_secret=self.server.ask_secret
        )

    def test_a_guard_ask_in_the_asks_store_is_approved_or_rejected(self) -> None:
        asks = _fake_asks([])
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: asks}):
            response, data = self.post("/api/actions/answer", {"id": 7, "store": "asks", "approve": True})
            self.assertEqual(response.status, 200, data)
            asks.answer.assert_called_once_with(
                7, None, by="bench", via="bench", approve=True, config=self.config, bench_secret=self.server.ask_secret
            )
            asks.answer.side_effect = asks.AskError("ask 7 is already resolved")
            response, data = self.assertOneAudit(
                lambda: self.post("/api/actions/answer", {"id": 7, "store": "asks", "approve": False}), "bench:answer", "deny"
            )
        self.assertEqual((response.status, data["error"]), (409, "ask 7 is already resolved"))

    def test_interim_guard_store_is_refused_once_the_asks_module_exists(self) -> None:
        ask_id = unattended.file_ask("run the purge?", "irreversible", "skip", "c" * 64, rule="purge", run_id="8", config=self.config)
        with mock.patch.dict(sys.modules, {bench_crew.ASKS_MODULE: _fake_asks([])}):
            response, data = self.post("/api/actions/answer", {"id": ask_id, "store": "guard", "approve": True})
        self.assertEqual(response.status, 409)
        self.assertEqual(unattended.get_ask(ask_id, self.config)["status"], "open")

    def test_an_id_past_64_bits_is_400_and_audited(self) -> None:
        response, data = self.assertOneAudit(lambda: self.post("/api/actions/cancel", {"item_id": 10**20}), "bench:cancel", "deny")
        self.assertEqual(response.status, 400, data)

    def test_an_unexpected_failure_is_500_and_audited(self) -> None:
        with mock.patch.object(cues, "kill", side_effect=RuntimeError("disk on fire")):
            response, data = self.assertOneAudit(
                lambda: self.post("/api/actions/cancel", {"item_id": self.ids["waiting"]}), "bench:cancel", "log"
            )
        self.assertEqual(response.status, 500)
        self.assertIn("disk on fire", self.bench_rows()[-1][4])

    def test_deeply_nested_json_is_400(self) -> None:
        response, _ = self.post("/api/actions/stop", b"[" * 5000 + b"]" * 5000)
        self.assertEqual(response.status, 400)

    def test_the_attempt_is_recorded_before_the_action_runs(self) -> None:
        seen = []

        def kill(config, item_id=None, cue_id=None):
            seen.append(self.bench_rows()[-1])
            return {"killed_runs": [], "cancelled_items": 1}

        with mock.patch.object(cues, "kill", side_effect=kill):
            self.assertEqual(self.post("/api/actions/cancel", {"item_id": 5})[0].status, 200)
        actor, action, _target, payload, outcome, _remote, _at, finished = seen[0]
        self.assertEqual((action, outcome, finished), ("cancel", "attempted", None))
        self.assertEqual(json.loads(payload), {"item_id": 5})
        self.assertEqual(self.bench_rows()[-1][4], "done")

    def test_bench_audit_is_owner_only_and_redacts_the_payload(self) -> None:
        self.post("/api/actions/pause", {"chain": "c1", "token": "plainvalue99", "note": f"Bearer {GH_TOKEN}"})
        path = self.config.workbench_home / bench_actions.AUDIT_FILE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        payload = json.loads(self.bench_rows()[-1][3])
        self.assertEqual(payload["token"], "[redacted]")
        self.assertNotIn(GH_TOKEN, payload["note"])
        cues.resume(self.config, chain="c1")

    def test_a_stalled_body_is_408_and_audited(self) -> None:
        self.addCleanup(setattr, bench_server._Handler, "timeout", bench_server._Handler.timeout)
        bench_server._Handler.timeout = 0.5
        before = len(self.bench_rows())
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall((
            f"POST /api/actions/stop HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nCookie: {self.cookie}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n{bench_server.CSRF_HEADER}: {self.server.csrf}\r\n"
            "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n"
        ).encode())
        self.assertIn(b" 408 ", sock.recv(200))
        rows = self.bench_rows()
        self.assertEqual(len(rows), before + 1)
        self.assertEqual(rows[-1][4], "refused: timed out reading the body")
        self.assertFalse(bench_crew.stop_state(self.config)["engaged"])

    def test_audit_detail_is_redacted(self) -> None:
        self.post("/api/actions/pause", {"chain": f"chain-{GH_TOKEN}"})
        self.assertNotIn(GH_TOKEN, self.audit_rows()[-1][2])
        cues.resume(self.config, chain=f"chain-{GH_TOKEN}")

    def test_oversized_body_is_413(self) -> None:
        response, _ = self.post("/api/actions/pause", {"chain": "x" * (bench_server.MAX_BODY_BYTES + 1)})
        self.assertEqual(response.status, 413)


if __name__ == "__main__":
    unittest.main()
