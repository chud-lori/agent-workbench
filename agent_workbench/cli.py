from __future__ import annotations

import argparse
import time
from pathlib import Path

from .activity import recent_activity
from . import asks, bench_server, cues, remote, watches
from .brain import amend, export, forget, promote, recall, remember, resolve, snooze
from .code_index import code_search, codebase_overview, index_status, rebuild_index, refresh_index
from .config import WorkbenchConfig, default_config
from .graph_server import export_html as export_graph
from .guards import guard_report
from .knowledge import WEEKLY_CHECKS, brain_health, brief_task, context_for_path, find_service_context, search_knowledge, stores
from .ledger import claim_path, limit_until, record_usage, register_session, session_event, session_states
from .mcp_server import serve
from .model_guidance import agent_file_model, guidance_status, hook_brief, source_check, subagent_guidance
from .prompt_recall import pop_spawn_prompt, prompt_hits, record_rules_shown, rules_shown, session_models, stash_spawn_prompt
from .reminders import notify_due, reminder_brief
from .repo_state import repo_state
from .rules import context_view, forget_rule, record_surfaced, remember_rule, repair_rules, rule_feedback, rules_in_force
from .scanners import doctor_report, format_report, mcp_health, report_json
from .unattended import approve_project_config, guard_ready, preflight, probe_hooks, self_update
from .util import dump_json
from .work_sources import work_sources_status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-workbench")
    parser.add_argument("--repo-root", default=str(default_config().repo_root))
    parser.add_argument("--projects-root", default=str(default_config().projects_root))
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="Run local setup diagnostics")
    doctor.add_argument("--all", action="store_true", help="Kept for readability; doctor scans all MVP rules by default")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument(
        "--probe-hooks", action="store_true",
        help="Start a short headless claude session to check the guard hooks load and reload (spends two turns)",
    )

    mcp = sub.add_parser("mcp-check", help="Check MCP config health")
    mcp.add_argument("--json", action="store_true")

    context = sub.add_parser("context", help="Summarize project/repo context")
    context.add_argument("path")
    context.add_argument("--json", action="store_true")

    search = sub.add_parser("search", help="Search local agent knowledge")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=None)
    search.add_argument("--json", action="store_true")

    brief = sub.add_parser("brief", help="Build a deterministic task brief")
    brief.add_argument("query")
    brief.add_argument("--json", action="store_true")
    brief.add_argument("--session", default=None, help="This session's id; its own file claims are not reported")

    service = sub.add_parser("service", help="Find service/repo context")
    service.add_argument("name")
    service.add_argument("--json", action="store_true")

    index = sub.add_parser("index", help="Rebuild local code/product index")
    index.add_argument("roots", nargs="*", help="Optional roots to index; defaults to the configured index roots")
    index.add_argument("--json", action="store_true")

    refresh = sub.add_parser("refresh-index", help="Incrementally refresh local code/product index")
    refresh.add_argument("roots", nargs="*", help="Optional roots to refresh; defaults to the configured index roots")
    refresh.add_argument("--json", action="store_true")

    status = sub.add_parser("index-status", help="Show code index freshness")
    status.add_argument("--json", action="store_true")

    code = sub.add_parser("code-search", help="Search indexed code/product context")
    code.add_argument("query")
    code.add_argument("--limit", type=int, default=20)
    code.add_argument("--json", action="store_true")

    overview = sub.add_parser("overview", help="Show indexed codebase overview")
    overview.add_argument("target", nargs="?")
    overview.add_argument("--json", action="store_true")

    sources = sub.add_parser("work-sources", help="Show configured Jira/Slack/Google work MCP sources")
    sources.add_argument("--json", action="store_true")

    remember_cmd = sub.add_parser("remember", help="Store a durable brain note")
    remember_cmd.add_argument("content")
    remember_cmd.add_argument(
        "--kind", default="note", choices=["decision", "fact", "gotcha", "preference", "todo", "note", "reference"]
    )
    remember_cmd.add_argument("--project", default=None)
    remember_cmd.add_argument("--tags", nargs="*", default=None)
    remember_cmd.add_argument("--supersedes", nargs="*", type=int, default=None, help="Note ids this note replaces")
    remember_cmd.add_argument(
        "--due", default=None, help="kind=todo only: ISO datetime (local unless it has an offset) or a date (09:00 local)"
    )

    amend_cmd = sub.add_parser("amend", help="Amend an existing brain note in place")
    amend_cmd.add_argument("id", type=int)
    amend_cmd.add_argument("content")
    amend_cmd.add_argument("--replace", action="store_true", help="Rewrite the body instead of appending an addendum")

    promote_cmd = sub.add_parser("promote", help="Promote a note into a shared markdown reference file")
    promote_cmd.add_argument("id", type=int)
    promote_cmd.add_argument("target", help="Markdown file to append the note to (team playbook/references)")

    recall_cmd = sub.add_parser("recall", help="Search brain notes; omit query for recent notes")
    recall_cmd.add_argument("query", nargs="?", default=None)
    recall_cmd.add_argument("--project", default=None)
    recall_cmd.add_argument("--kind", default=None)
    recall_cmd.add_argument("--limit", type=int, default=20)
    recall_cmd.add_argument("--all", action="store_true", help="Include resolved notes")
    recall_cmd.add_argument("--superseded", action="store_true", help="Include superseded notes")
    recall_cmd.add_argument("--thread", default=None, help="Digest all notes on a tag/key/keyword chronologically")
    recall_cmd.add_argument("--since", default=None, help="Only notes stored at/after: YYYY-MM-DD, 'yesterday', '7d'")
    recall_cmd.add_argument("--until", default=None, help="Only notes stored at/before (a bare date covers that whole day)")

    rule_cmd = sub.add_parser("rule", help="Store a contextual rule learned from a correction")
    rule_cmd.add_argument("statement")
    rule_cmd.add_argument("--scope", action="append", default=None, help="Context key type:value (repeatable); omit for global")
    rule_cmd.add_argument("--why", default=None)
    rule_cmd.add_argument("--example", default=None)
    rule_cmd.add_argument("--trigger", action="append", default=None, help="Word signalling the context (repeatable)")
    rule_cmd.add_argument("--source", default=None)

    rules_cmd = sub.add_parser("rules", help="Rules governing a context, most specific first")
    rules_cmd.add_argument("--context", action="append", default=None, help="Active context key type:value (repeatable)")
    rules_cmd.add_argument("--prompt", default=None, help="Current request, matched against rule triggers")
    rules_cmd.add_argument("--project", default=None, help="Repo dir name; adds repo:<name>")
    rules_cmd.add_argument("--limit", type=int, default=10)

    rule_feedback_cmd = sub.add_parser("rule-feedback", help="Record that a rule failed, or retire it")
    rule_feedback_cmd.add_argument("id", type=int)
    rule_feedback_cmd.add_argument("outcome", choices=["corrected", "retire"])

    rule_forget_cmd = sub.add_parser("rule-forget", help="Delete a rule by id (rule ids are separate from note ids)")
    rule_forget_cmd.add_argument("id", type=int)

    rule_context_cmd = sub.add_parser("rule-context", help="Rules and health flags for one context key")
    rule_context_cmd.add_argument("key")

    rules_brief_cmd = sub.add_parser(
        "rules-brief", help="Compact lines for the rules whose scope matches this repo (used by the UserPromptSubmit hook)"
    )
    rules_brief_cmd.add_argument("--session", default=None, help="Hook session_id; a rule is not repeated within it")
    rules_brief_cmd.add_argument(
        "--fresh", action="store_true", help="Forget the rules this session was shown first (after compact or clear)"
    )

    rules_repair_cmd = sub.add_parser(
        "rules-repair", help="Split why/example swallowed into a rule statement back out; a dry run unless --apply"
    )
    rules_repair_cmd.add_argument("--apply", action="store_true", help="Write the repairs (run export first)")

    recall_brief_cmd = sub.add_parser(
        "recall-brief", help="Compact top-hit note lines for a prompt (used by the UserPromptSubmit hook)"
    )
    recall_brief_cmd.add_argument("prompt")
    recall_brief_cmd.add_argument("--session", default=None, help="Hook session_id; a note is not repeated within it")

    session_cmd = sub.add_parser(
        "session-register", help="Record a session's repo and branch in the ledger (used by the SessionStart hook)"
    )
    session_cmd.add_argument("session_id")
    session_cmd.add_argument("--cwd", default=".", help="Directory whose repo and branch to record")
    session_cmd.add_argument("--pid", type=int, default=None, help="The hook's parent process, whose death ends the session")
    session_cmd.add_argument("--stdin", action="store_true", help="Read the SessionStart hook payload (model, transcript) on stdin")
    sub.add_parser(
        "session-event", help="Apply a hook payload on stdin to its session's state in the ledger (used by the crew hooks)"
    )
    sub.add_parser(
        "usage-record", help="Record the rate_limits in a status line payload on stdin (used by the status line wrapper)"
    )
    crew_cmd = sub.add_parser("crew", help="The session registry: who is running, in what state")
    crew_sub = crew_cmd.add_subparsers(dest="crew_command", required=True)
    crew_status_cmd = crew_sub.add_parser("status", help="List sessions with their state, and any usage limit being held")
    crew_status_cmd.add_argument("--all", action="store_true", help="Include ended sessions (kept for a week)")
    crew_status_cmd.add_argument("--json", action="store_true")
    crew_sub.add_parser("ensure", help="Start a crew member if it is absent (server mode only)").add_argument("member")
    crew_wake = crew_sub.add_parser("wake", help="Give a member text now if idle, else hold it in its inbox (server mode only)")
    crew_wake.add_argument("member")
    crew_wake.add_argument("--text", required=True)
    crew_deliver = crew_sub.add_parser(
        "deliver", help="Read a hook payload on stdin; print and mark delivered that session's crew inbox (used by the Stop and prompt hooks)"
    )
    crew_deliver.add_argument("--via", default="hook")
    crew_stop = crew_sub.add_parser("stop", help="Stop a running cue run: SIGTERM, then SIGKILL after the grace period")
    crew_stop.add_argument("run_id")
    crew_stop.add_argument("--grace", type=float, default=30)
    cue_cmd = sub.add_parser("cue", help="Cues: stored triggers that start headless runs, their queue, runs and kill switch")
    cue_sub = cue_cmd.add_subparsers(dest="cue_command", required=True)
    cue_sub.add_parser("tick", help="One dispatcher pass (local mode: what the OS timer runs)")
    cue_sub.add_parser("run", help="The dispatcher loop, a pass at least every 15 s (server mode only)")
    cue_list = cue_sub.add_parser("list", help="Cues, with their next fire time")
    cue_list.add_argument("--json", action="store_true")
    cue_add = cue_sub.add_parser("add", help="Add a time cue that starts a headless run")
    when = cue_add.add_mutually_exclusive_group(required=True)
    when.add_argument("--at", help="ISO datetime (local unless it has an offset)")
    when.add_argument("--cron", help="Five-field cron expression")
    when.add_argument("--every", type=int, help="Seconds between fires, at least 60")
    cue_add.add_argument("--target", required=True, help="Folder the run works in; one run per target at a time")
    cue_add.add_argument("--profile", required=True, help="A profile name: .state/profiles/<name>.json or harness/profiles/<name>.json")
    cue_add.add_argument("--prompt", required=True)
    cue_add.add_argument("--catchup", choices=cues.CATCHUP, default="skip", help="After a missed fire: run it once, or skip (default)")
    cue_add.add_argument("--max-late", type=int, default=None, help="Seconds past due a fire may still start (default 300 with skip, unlimited with run_once)")
    cue_add.add_argument("--tz", default=None, help="IANA zone for --cron (default: local)")
    cue_add.add_argument("--priority", type=int, default=0)
    cue_add.add_argument("--budget-usd", type=float, default=None, help="Daily spend cap for this cue (API-billed accounts only)")
    cue_add.add_argument("--require-proof", action="store_true")
    for name, help_text in (("pause", "Stop new starts; running work is left alone unless --hard"), ("resume", "Undo a pause for the same scope")):
        scoped = cue_sub.add_parser(name, help=help_text)
        scope = scoped.add_mutually_exclusive_group()
        scope.add_argument("--all", action="store_true", help="Everything (the default)")
        scope.add_argument("--member", default=None, help="One crew member (server mode only)")
        scope.add_argument("--chain", default=None, help="One chain of cues")
        if name == "pause":
            scoped.add_argument("--hard", action="store_true", help="Also SIGTERM the running process groups in scope")
    cue_kill = cue_sub.add_parser("kill", help="Cancel a queue item, or disable a cue; running ones are stopped")
    target = cue_kill.add_mutually_exclusive_group(required=True)
    target.add_argument("--item", type=int)
    target.add_argument("--cue", type=int)
    cue_queue = cue_sub.add_parser("queue", help="Queue items waiting or running, and why each waits")
    cue_queue.add_argument("--all", action="store_true", help="Include finished items")
    cue_queue.add_argument("--json", action="store_true")
    cue_runs = cue_sub.add_parser("runs", help="Run history, newest first")
    cue_runs.add_argument("--cue", type=int, default=None)
    cue_runs.add_argument("--limit", type=int, default=50)
    cue_runs.add_argument("--json", action="store_true")
    cue_dead = cue_sub.add_parser("deadman", help="Alert when the dispatcher loop stopped ticking (server mode only)")
    cue_dead.add_argument("--restart", action="store_true", help="Kill the stalled loop so its supervisor restarts it")
    cue_diff = cue_sub.add_parser("os-diff", help="Compare crontab, LaunchAgents and systemd user units with os-entries.json")
    cue_diff.add_argument("--apply", action="store_true", help="Restore the declared jobs; without it nothing is written")
    cue_set = cue_sub.add_parser("set", help="An agent's own cue, under the agent caps (same as the cue_set MCP tool)")
    set_when = cue_set.add_mutually_exclusive_group(required=True)
    set_when.add_argument("--at", help="ISO datetime (local unless it has an offset)")
    set_when.add_argument("--cron", help="Five-field cron expression, at most every 15 minutes")
    set_when.add_argument("--every", type=int, help="Seconds between fires, at least 900")
    set_when.add_argument("--when", help='JSON: {"after": id}, {"ask": id} or {"watch": id}')
    cue_queue_add = cue_sub.add_parser("queue-add", help="An agent's one-shot queue item (same as the queue_add MCP tool)")
    cue_queue_add.add_argument("--depends-on", type=int, action="append", default=[], help="A queue item that must be done first")
    cue_queue_add.add_argument("--not-before", default=None, help="ISO datetime")
    for parser_ in (cue_set, cue_queue_add):
        parser_.add_argument("--target", required=True, help="Folder the run works in")
        parser_.add_argument("--prompt", required=True)
        parser_.add_argument("--profile", default=None, help="Profile to run under; a cue run may only use its own")
        parser_.add_argument("--priority", type=int, default=0)
        parser_.add_argument("--ref", action="append", default=[], help="A reference such as cal:<id>; repeatable")
        parser_.add_argument("--reason", default=None)
        parser_.add_argument("--source-ref", default=None)
        parser_.add_argument(
            "--source-trust", choices=("internal", "allowlisted", "external"), default=None,
            help="Default: internal from an interactive session, external from a cue run; never above the run's own",
        )
    cue_set.add_argument("--tz", default=None, help="IANA zone for --cron (default: local)")
    cue_set.add_argument("--budget-usd", type=float, default=None)
    cue_set.add_argument("--expires-at", default=None, help="ISO datetime after which it never fires")
    cue_start = cue_sub.add_parser("start", help="Start a headless run now through the dispatcher")
    cue_start.add_argument("--cwd", required=True)
    start_prompt = cue_start.add_mutually_exclusive_group(required=True)
    start_prompt.add_argument("--prompt")
    start_prompt.add_argument("--prompt-path")
    cue_start.add_argument("--profile", default=None)
    cue_start.add_argument("--started-by", default=None)
    cue_start.add_argument("--priority", type=int, default=0)
    for name, help_text in (("cancel", "Cancel a cue this agent set, or one in its chain"), ("queue-cancel", "Cancel a queue item this agent created, or one in its chain")):
        cue_sub.add_parser(name, help=help_text).add_argument("id", type=int)
    cue_sub.add_parser("report", help="A queue item's state, its latest run, and the proof verdict").add_argument("id", type=int)
    cue_exec = cue_sub.add_parser("exec", help="Internal: the process-group leader the dispatcher starts for a run")
    cue_exec.add_argument("base")
    cue_exec.add_argument("argv", nargs=argparse.REMAINDER)
    cue_watch = cue_sub.add_parser("watch", help="Watches: wake an owner only when a followed source really changed")
    watch_sub = cue_watch.add_subparsers(dest="watch_command", required=True)
    watch_add = watch_sub.add_parser("add", help="Follow one item; local mode allows file, git and push")
    watch_add.add_argument("adapter", choices=watches.ADAPTERS)
    watch_add.add_argument("--path", help="file: the file")
    watch_add.add_argument("--repo", help="git: a local repository folder")
    watch_add.add_argument("--url", help="git: a remote URL, read with ls-remote")
    watch_add.add_argument("--ref", help="git: the ref to follow (default HEAD)")
    watch_add.add_argument("--endpoint", help="gh: a gh api path, such as repos/OWNER/REPO/pulls/1")
    watch_add.add_argument("--argv-json", help="command: the argv as a JSON list (server mode only)")
    watch_add.add_argument("--name", help="command: the item the command follows")
    watch_add.add_argument("--source", help="push: the source name change-emit will use")
    watch_add.add_argument("--key", help="push: the item key change-emit will use")
    watch_add.add_argument("--target", required=True, help="Folder the owner's run works in")
    watch_add.add_argument("--profile", required=True, help="A profile name: .state/profiles/<name>.json or harness/profiles/<name>.json")
    watch_add.add_argument("--owner", default=None, help="Who is woken (default: profile@target); one wake per owner")
    watch_add.add_argument("--interval", type=int, default=watches.DEFAULT_INTERVAL_S, help="Seconds between polls, at least 60")
    watch_add.add_argument("--ignore-actor", action="append", default=[], help="An actor whose changes never wake (repeatable)")
    watch_add.add_argument("--shadow", action="store_true", help="Record changes but wake nobody")
    watch_list = watch_sub.add_parser("list", help="Watches, their state, and which need you")
    watch_list.add_argument("--json", action="store_true")
    watch_rm = watch_sub.add_parser("rm", help="Stop a watch; its undelivered changes are dropped")
    watch_rm.add_argument("id", type=int)
    watch_sub.add_parser("metrics", help="wake_precision and change counts over the last 7 days")
    cue_changes = cue_sub.add_parser("changes", help="Changes watches observed, newest first")
    cue_changes.add_argument("--cue", type=int, default=None)
    cue_changes.add_argument("--watch", type=int, default=None)
    cue_changes.add_argument("--limit", type=int, default=100)
    emit = cue_sub.add_parser("change-emit", help="Push a change you saw to every push watch on that item")
    for name in ("source", "key", "version", "hash", "summary"):
        emit.add_argument(f"--{name}", required=True)
    emit.add_argument("--url", default=None)
    emit.add_argument("--actor", default=None)
    emit.add_argument("--run-id", default=None, help="The run that made the change (default: this run's own)")
    ack = cue_sub.add_parser("change-ack", help="Say what a wake led to")
    ack_target = ack.add_mutually_exclusive_group(required=True)
    ack_target.add_argument("--cue", type=int)
    ack_target.add_argument("--ids", type=int, nargs="+")
    ack.add_argument("--outcome", choices=("acted", "noop"), required=True)
    cue_sub.add_parser("record-write", help="Internal: record a cue run's write from a PostToolUse payload on stdin")
    ask_cmd = sub.add_parser("ask", help="Asks: questions waiting on a human, each with a safe default and a deadline")
    ask_sub = ask_cmd.add_subparsers(dest="ask_command", required=True)
    ask_file = ask_sub.add_parser("file", help="File an ask")
    ask_file.add_argument("question")
    ask_file.add_argument("--why-human", required=True, help="What the asker cannot decide itself: authority, a missing fact, taste, or something irreversible")
    ask_file.add_argument("--default", required=True, choices=asks.DEFAULT_ACTIONS, help="What happens if nobody answers by the deadline")
    ask_file.add_argument("--deadline", required=True, help="ISO datetime (local unless it has an offset) or a date (09:00 local)")
    ask_file.add_argument("--context", default=None)
    ask_file.add_argument("--ref", action="append", default=None, help="A source to cite: ticket key, file path, doc (repeatable)")
    ask_file.add_argument("--on", default="human", help="human (default) or a crew member's name")
    ask_file.add_argument("--repo", default=None)
    ask_file.add_argument("--outward", action=argparse.BooleanOptionalAction, default=None, help="The action reaches other people; --default proceed needs --no-outward")
    ask_file.add_argument("--external", action=argparse.BooleanOptionalAction, default=None, help="The action was prompted by outside content; --default proceed needs --no-external")
    ask_file.add_argument("--durable", action="store_true", help="Store the answer as a decision note")
    ask_file.add_argument("--ask-anyway", action="store_true", help="File even when a prior decision may answer it")
    ask_list = ask_sub.add_parser("list", help="Asks, newest first")
    ask_list.add_argument("--tab", choices=asks.TABS, default=None)
    ask_list.add_argument("--json", action="store_true")
    ask_show = ask_sub.add_parser("show", help="One ask in full")
    ask_show.add_argument("id", type=int)
    ask_answer = ask_sub.add_parser("answer", help="Answer an ask as a human (the guard denies this inside agent sessions)")
    ask_answer.add_argument("id", type=int)
    ask_answer.add_argument("text", nargs="?", default=None)
    verdict = ask_answer.add_mutually_exclusive_group()
    verdict.add_argument("--approve", action="store_true", help="Approve the exact action a guard ask holds, once")
    verdict.add_argument("--reject", action="store_true")
    ask_withdraw = ask_sub.add_parser("withdraw", help="Withdraw an open ask you filed")
    ask_withdraw.add_argument("id", type=int)
    ask_withdraw.add_argument("--by", required=True, help="The asker named when it was filed")
    ask_brief = ask_sub.add_parser("brief", help="Settled asks a session filed, each shown once (used by the prompt hook)")
    ask_brief.add_argument("--session", required=True)
    claim_cmd = sub.add_parser(
        "claim-edit", help="Claim the file in a PostToolUse edit payload on stdin for a session (used by the claim hook)"
    )
    claim_cmd.add_argument("session_id")
    sub.add_parser(
        "subagent-brief", help="Read a PreToolUse(Agent) or SubagentStart hook payload on stdin (used by the subagent hook)"
    )

    sub.add_parser(
        "guidance-brief", help="Read a SessionStart or PostModelSwitch hook payload on stdin; print that model's guidance"
    )
    sub.add_parser("guidance-status", help="Guidance files fetched over 30 days ago, and recent models with no file (offline)")
    source_cmd = sub.add_parser(
        "guidance-source-check", help="Compare a fetched source page with a model's guidance file: hash and anchors"
    )
    source_cmd.add_argument("model")
    source_cmd.add_argument("page", help="The fetched page, saved as a file")

    repo_state_cmd = sub.add_parser("repo-state", help="Show a repo's branch/divergence vs origin/main")
    repo_state_cmd.add_argument("repo")

    activity_cmd = sub.add_parser("activity", help="Commits you made in a window, across every local repo")
    activity_cmd.add_argument("--since", default="yesterday", help="YYYY-MM-DD, ISO, 'today', 'yesterday', or 'Nd'/'Nh'/'Nw' (default: yesterday)")
    activity_cmd.add_argument("--until", default=None, help="Inclusive end; a bare date covers that whole day")
    activity_cmd.add_argument("--author", default=None, help="Author name/email (default: each repo's git config user.email)")
    activity_cmd.add_argument("--root", action="append", dest="roots", default=None, help="Override scanned dirs (repeatable)")
    activity_cmd.add_argument("--json", action="store_true")

    forget_cmd = sub.add_parser("forget", help="Delete a brain note by id (not a rule; see rule-forget)")
    forget_cmd.add_argument("id", type=int)

    resolve_cmd = sub.add_parser("resolve", help="Mark a brain note resolved by id")
    resolve_cmd.add_argument("id", type=int)

    snooze_cmd = sub.add_parser("snooze", help="Move a todo's due time")
    snooze_cmd.add_argument("id", type=int)
    snooze_cmd.add_argument("until", help="ISO datetime (local unless it has an offset) or a date (09:00 local)")

    reminders_brief_cmd = sub.add_parser("reminders-brief", help="Lines for reminders that are due (used by the prompt and session hooks)")
    reminders_brief_cmd.add_argument("--session-start", action="store_true", help="Only the first few, cut short")
    sub.add_parser("notify-due", help="Desktop notification for each reminder that fell due since the last run")

    export_cmd = sub.add_parser("export", help="Export all brain notes as markdown")
    export_cmd.add_argument("--out", default=None, help="Optional file path; prints markdown to stdout when omitted")

    health_cmd = sub.add_parser("brain-health", help="Read-only brain hygiene checks; the daily tier unless --check or --weekly")
    health_cmd.add_argument("--check", action="append", default=None, choices=WEEKLY_CHECKS, help="Run only this check (repeatable)")
    health_cmd.add_argument("--weekly", action="store_true", help="Add the weekly checks: injected hook blocks and doc paths")
    health_cmd.add_argument("--json", action="store_true")

    sub.add_parser(
        "self-update", help="Fast-forward the workbench unless an unattended run is live (used by the SessionStart hook)"
    )
    preflight_cmd = sub.add_parser(
        "unattended-preflight", help="Can an unattended run start in DIR: guard hooks ready, project settings reviewed"
    )
    preflight_cmd.add_argument("dir")
    preflight_cmd.add_argument("--approve", action="store_true", help="Record DIR's project settings as reviewed")

    guard_cmd = sub.add_parser("guard-report", help="Guard decisions per rule for 24 h and 7 d, and sessions running stale or unguarded hooks")
    guard_cmd.add_argument("--json", action="store_true")

    stores_cmd = sub.add_parser("stores", help="Where the workbench keeps knowledge, who writes and reads each store, and its size")
    stores_cmd.add_argument("--json", action="store_true")

    bench_cmd = sub.add_parser("bench", help="Serve the bench, an operator console over the brain, cues, crew and asks, on loopback")
    bench_cmd.add_argument("--port", type=int, default=bench_server.DEFAULT_PORT, help="Port (default: %(default)s)")
    bench_cmd.add_argument(
        "--bind", default="127.0.0.1",
        help="Loopback address, or in server mode this node's tailnet address, which adds /mcp (default: 127.0.0.1)",
    )
    bench_cmd.add_argument(
        "--allowed-host", action="append", default=[], metavar="HOST",
        help="Also accept this Host header, e.g. a local alias for this machine; repeatable",
    )
    bench_cmd.add_argument("--open", action="store_true", help="Open the bench in the default browser")
    bench_cmd.add_argument("--rotate-token", action="store_true", help="Replace the saved token; earlier links stop working")
    bench_cmd.add_argument(
        "--allow-writes", action="store_true",
        help="Allow resume, pause, cancel and answering asks from the page; the stop switch works without it",
    )
    graph_cmd = sub.add_parser("graph", help="Open the bench's graph page on 127.0.0.1, or export the graph")
    graph_cmd.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (default: any free port)")
    graph_cmd.add_argument("--no-open", action="store_true", help="Print the URL without opening a browser")
    graph_cmd.add_argument("--export", default=None, metavar="FILE", help="Write one self-contained HTML file instead of serving")
    graph_cmd.add_argument("--no-redact", action="store_true", help="With --export, keep secrets the redactor would mask")

    sub.add_parser("mcp-server", help="Run stdio MCP server")

    remote_cmd = sub.add_parser("remote", help="Messages held from tailnet peers, and the audit log of their requests")
    remote_sub = remote_cmd.add_subparsers(dest="remote_command", required=True)
    remote_inbox = remote_sub.add_parser("inbox", help="Messages sent over /mcp, held until released or dropped here")
    remote_inbox.add_argument("--all", action="store_true", help="Include released and dropped messages")
    for verb in ("release", "drop"):
        remote_sub.add_parser(verb, help=f"{verb.capitalize()} a held message").add_argument("id", type=int)
    remote_audit = remote_sub.add_parser("audit", help="The newest audit rows, one per request to the tailnet bench")
    remote_audit.add_argument("--limit", type=int, default=50)

    args = parser.parse_args(argv)
    config = WorkbenchConfig(repo_root=Path(args.repo_root).expanduser(), projects_root=Path(args.projects_root).expanduser())

    if args.command == "doctor":
        if args.probe_hooks:
            probe_hooks(config)
        report = doctor_report(config)
        print(report_json(report) if args.json else format_report(report))
    elif args.command == "mcp-check":
        report = mcp_health(config)
        print(dump_json(report) if args.json else format_report({"summary": {}, "findings": report["findings"]}))
    elif args.command == "context":
        report = context_for_path(args.path, config)
        print(dump_json(report) if args.json else _format_context(report))
    elif args.command == "search":
        report = search_knowledge(args.query, config, args.limit)
        print(dump_json(report) if args.json else _format_search(report))
    elif args.command == "brief":
        report = brief_task(args.query, config, args.session)
        print(dump_json(report) if args.json else _format_brief(report))
    elif args.command == "service":
        report = find_service_context(args.name, config)
        print(dump_json(report) if args.json else dump_json(report))
    elif args.command == "index":
        report = rebuild_index(config, args.roots or None)
        print(dump_json(report) if args.json else dump_json(report))
    elif args.command == "refresh-index":
        report = refresh_index(config, args.roots or None)
        print(dump_json(report) if args.json else dump_json(report))
    elif args.command == "index-status":
        report = index_status(config)
        print(dump_json(report))
    elif args.command == "code-search":
        report = code_search(args.query, config, args.limit)
        print(dump_json(report) if args.json else dump_json(report))
    elif args.command == "overview":
        report = codebase_overview(args.target, config)
        print(dump_json(report) if args.json else dump_json(report))
    elif args.command == "work-sources":
        report = work_sources_status(config)
        print(dump_json(report) if args.json else dump_json(report))
    elif args.command == "remember":
        print(
            dump_json(
                remember(args.content, args.kind, args.project, args.tags, config, supersedes=args.supersedes, due=args.due)
            )
        )
    elif args.command == "amend":
        print(dump_json(amend(args.id, args.content, "replace" if args.replace else "append", config)))
    elif args.command == "promote":
        print(dump_json(promote(args.id, args.target, config)))
    elif args.command == "recall":
        print(
            dump_json(
                recall(
                    args.query,
                    args.project,
                    args.kind,
                    args.limit,
                    args.all,
                    config,
                    thread=args.thread,
                    include_superseded=args.superseded,
                    since=args.since,
                    until=args.until,
                )
            )
        )
    elif args.command == "recall-brief":
        brief_text = _recall_brief(args.prompt, config, args.session)
        if brief_text:
            print(brief_text)
    elif args.command == "subagent-brief":
        import sys

        output = _subagent_brief(sys.stdin.read(), config)
        if output:
            print(output)
    elif args.command == "guidance-brief":
        import os
        import sys

        from .model_guidance import UNATTENDED_ENV

        # A crew member is unattended but interactive, and its launch appends no guidance, so the hook gives it.
        unattended = os.environ.get(UNATTENDED_ENV) == "1" and not os.environ.get("AGENT_WORKBENCH_MEMBER")
        output = hook_brief(sys.stdin.read(), config, unattended=unattended)
        if output:
            print(output)
    elif args.command == "guidance-status":
        print(dump_json(guidance_status(config)))
    elif args.command == "guidance-source-check":
        report = source_check(args.model, Path(args.page).read_text(encoding="utf-8"))
        print(dump_json(report))
        return 1 if report.get("error") else 0
    elif args.command == "rule":
        print(dump_json(remember_rule(args.statement, args.scope, args.why, args.example, args.trigger, args.source, config)))
    elif args.command == "rules":
        print(dump_json(rules_in_force(args.prompt, args.context, args.project, args.limit, config)))
    elif args.command == "rule-feedback":
        print(dump_json(rule_feedback(args.id, args.outcome, config)))
    elif args.command == "rule-forget":
        print(dump_json(forget_rule(args.id, config)))
    elif args.command == "rule-context":
        print(dump_json(context_view(args.key, config)))
    elif args.command == "rules-brief":
        brief_text = _rules_brief(config, args.session, args.fresh)
        if brief_text:
            print(brief_text)
    elif args.command == "rules-repair":
        print(_format_repairs(repair_rules(args.apply, config)))
    elif args.command == "session-register":
        import json
        import sys

        payload = json.loads(sys.stdin.read() or "{}") if args.stdin else None
        register_session(args.session_id, args.cwd, config, payload=payload, pid=args.pid)
    elif args.command == "session-event":
        import json
        import sys

        session_event(json.loads(sys.stdin.read()), config)
    elif args.command == "usage-record":
        import json
        import sys

        record_usage(json.loads(sys.stdin.read()), config)
    elif args.command == "crew":
        try:
            return _crew(args, config)
        except cues.CueError as exc:
            print(f"Error: {exc}")
            return 2
    elif args.command == "cue":
        try:
            return _cue(args, config)
        except cues.CueError as exc:
            print(f"Error: {exc}")
            return 2
    elif args.command == "ask":
        try:
            return _ask(args, config)
        except asks.AskError as exc:
            print(f"Error: {exc}")
            return 2
    elif args.command == "claim-edit":
        import json
        import sys

        tool_input = json.loads(sys.stdin.read()).get("tool_input") or {}
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if isinstance(path, str) and path:
            claim_path(args.session_id, path, config)
    elif args.command == "repo-state":
        print(dump_json(repo_state(args.repo, config)))
    elif args.command == "activity":
        report = recent_activity(args.since, args.until, args.author, args.roots, config)
        print(dump_json(report) if args.json else _format_activity(report))
    elif args.command == "forget":
        print(dump_json(forget(args.id, config)))
    elif args.command == "resolve":
        print(dump_json(resolve(args.id, config)))
    elif args.command == "snooze":
        print(dump_json(snooze(args.id, args.until, config)))
    elif args.command == "reminders-brief":
        brief_text = reminder_brief(config, session_start=args.session_start)
        if brief_text:
            print(brief_text)
    elif args.command == "notify-due":
        report = notify_due(config)
        asked = report["asks"]
        # Runs every few minutes from a scheduler whose log is this output, so a quiet run prints nothing.
        if report["notified"] or report["failed"] or report.get("error") or any(asked.values()):
            print(dump_json(report))
        return 1 if report["failed"] or report.get("error") or asked["failed"] else 0
    elif args.command == "export":
        report = export(args.out, config)
        print(dump_json(report) if args.out else report["markdown"])
    elif args.command == "bench":
        return bench_server.serve(
            config, args.port, args.bind, tuple(args.allowed_host), args.open, args.rotate_token,
            allow_writes=args.allow_writes,
        )
    elif args.command == "remote":
        if args.remote_command == "inbox":
            print(dump_json(remote.inbox(config, include_decided=args.all)))
        elif args.remote_command == "audit":
            print(dump_json(remote.audit_rows(config, args.limit)))
        else:
            try:
                print(dump_json(remote.decide(config, args.id, "released" if args.remote_command == "release" else "dropped")))
            except ValueError as exc:
                print(f"Error: {exc}")
                return 2
    elif args.command == "brain-health":
        report = brain_health(checks=args.check or (WEEKLY_CHECKS if args.weekly else None))
        print(dump_json(report) if args.json else _format_health(report))
    elif args.command == "self-update":
        print(dump_json(self_update(config)))
    elif args.command == "unattended-preflight":
        if args.approve:
            print(dump_json({"approved": approve_project_config(Path(args.dir), config)}))
        ready, reason = guard_ready(config)
        ok, why = preflight(Path(args.dir), config) if ready else (False, reason)
        print(dump_json({"ok": ok, "reason": why}))
        return 0 if ok else 1
    elif args.command == "guard-report":
        report = guard_report(config)
        print(dump_json(report) if args.json else _format_guard_report(report))
    elif args.command == "stores":
        report = stores()
        print(dump_json(report) if args.json else _format_stores(report))
    elif args.command == "graph":
        if not args.export:
            return bench_server.serve(config, args.port, open_browser=not args.no_open, page="#/graph")
        report = export_graph(config, args.export, redact=not args.no_redact)
        if report.get("error"):
            print(f"Error: {report['error']}")
            return 1
        masked = "Secrets the redactor recognises are masked, but " if not args.no_redact else "Nothing is redacted: "
        print(
            f"Wrote {report['notes']} notes and {report['edges']} links to {report['path']}.\n"
            f"Warning: {masked}the file holds the full text of every exported note, resolved and superseded included. "
            "Share it only where you would share the brain itself."
        )
    elif args.command == "mcp-server":
        return serve()
    return 0


def _crew(args: argparse.Namespace, config: WorkbenchConfig) -> int:
    from . import crewhost

    command = args.crew_command
    if command == "status":
        report = {
            "sessions": session_states(config, include_ended=args.all), "limit_until": limit_until(config),
            **crewhost.crew_view(config),
        }
        print(dump_json(report) if args.json else _format_crew(report))
    elif command == "ensure":
        report = crewhost.ensure(config, args.member)
        print(dump_json(report))
        return 0 if report["ok"] else 1
    elif command == "wake":
        report = crewhost.wake(config, args.member, args.text, started_by="cli")
        print(dump_json(report))
        return 1 if report["status"] == "refused" else 0
    elif command == "deliver":
        import json
        import sys

        try:
            payload = json.loads(sys.stdin.read())
        except ValueError:
            payload = {}
        session_id = payload.get("session_id") if isinstance(payload, dict) else None
        text = crewhost.deliver(config, session_id if isinstance(session_id, str) else None, via=args.via)
        if text:
            print(text)
    elif command == "stop":
        print(dump_json(crewhost.stop(config, args.run_id, args.grace)))
    return 0


def _cue(args: argparse.Namespace, config: WorkbenchConfig) -> int:
    command = args.cue_command
    if command == "tick":
        report = cues.tick(config)
        # The OS timer logs this output, so a pass that did nothing prints nothing.
        if any(report[key] for key in ("errors", "fired", "missed", "started", "reaped")):
            print(dump_json(report))
        return 1 if report["errors"] else 0
    if command == "run":
        return cues.run_loop(config)
    if command == "exec":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        return cues.exec_run(args.base, argv)
    if command == "add":
        schedule = {"at": args.at} if args.at else {"cron": args.cron} if args.cron else {"every": args.every}
        max_late = args.max_late if args.max_late is not None else (cues.DEFAULT_MAX_LATE_S if args.catchup == "skip" else None)
        print(dump_json(cues.add_cue(
            config, schedule, args.target, args.profile, args.prompt, catchup=args.catchup, max_late_s=max_late,
            tz=args.tz, priority=args.priority, budget_usd=args.budget_usd, require_proof=args.require_proof,
        )))
    elif command in ("set", "queue-add", "start", "cancel", "queue-cancel", "report"):
        return _self_cue(args, config)
    elif command == "list":
        report = cues.list_cues(config)
        print(dump_json(report) if args.json else _format_cues(report))
    elif command == "pause":
        print(dump_json(cues.pause(config, args.member, args.chain, args.hard)))
    elif command == "resume":
        print(dump_json(cues.resume(config, args.member, args.chain)))
    elif command == "kill":
        print(dump_json(cues.kill(config, item_id=args.item, cue_id=args.cue)))
    elif command == "queue":
        report = cues.queue_view(config, include_finished=args.all)
        print(dump_json(report) if args.json else _format_queue(report))
    elif command == "runs":
        report = cues.list_runs(config, args.cue, args.limit)
        print(dump_json(report) if args.json else _format_runs(report))
    elif command == "deadman":
        report = cues.deadman(config, restart=args.restart)
        if not report["ok"]:
            print(dump_json(report))
        return 0 if report["ok"] else 1
    elif command == "watch":
        return _watch(args, config)
    elif command == "changes":
        print(dump_json(watches.change_list(config, cue_id=args.cue, watch_id=args.watch, limit=args.limit)))
    elif command == "change-emit":
        import os

        run_id = args.run_id or os.environ.get(cues.RUN_ENV["run_id"]) or None
        print(dump_json(watches.change_emit(
            config, args.source, args.key, args.version, args.hash, args.summary, args.url, args.actor, run_id, os.environ,
        )))
    elif command == "change-ack":
        print(dump_json(watches.change_ack(config, args.outcome, cue_id=args.cue, change_ids=args.ids)))
    elif command == "record-write":
        import json
        import sys

        watches.record_write(config, json.loads(sys.stdin.read()))
    elif command == "os-diff":
        report = cues.os_diff(config, apply=args.apply)
        print(dump_json(report))
        return 1 if any(report[key] for key in ("missing", "changed", "unmanaged", "both")) and not args.apply else 0
    return 0


def _self_cue(args: argparse.Namespace, config: WorkbenchConfig) -> int:
    import json

    from . import selfcue

    command = args.cue_command
    if command in ("set", "queue-add"):
        common = {
            "profile": args.profile, "priority": args.priority, "refs": args.ref,
            "reason": args.reason, "source_ref": args.source_ref, "source_trust": args.source_trust,
        }
    if command == "set":
        try:
            when = json.loads(args.when) if args.when else None
        except ValueError:
            raise cues.CueError(f"--when is not JSON: {args.when!r}") from None
        result = selfcue.cue_set(
            config, args.target, args.prompt, at=args.at, cron=args.cron, every=args.every, when=when, tz=args.tz,
            budget_usd=args.budget_usd, expires_at=args.expires_at, **common,
        )
    elif command == "queue-add":
        result = selfcue.queue_add(
            config, args.target, args.prompt, depends_on=args.depends_on, not_before=args.not_before, **common
        )
    elif command == "start":
        spec = {"cwd": args.cwd, "prompt": args.prompt, "prompt_path": args.prompt_path, "profile": args.profile,
                "started_by": args.started_by, "priority": args.priority}
        result = selfcue.start(config, {key: value for key, value in spec.items() if value is not None})
        print(dump_json(result))
        return 0 if result["status"] != "refused" else 1
    elif command == "cancel":
        result = selfcue.cue_cancel(config, args.id)
    elif command == "queue-cancel":
        result = selfcue.queue_cancel(config, args.id)
    else:
        result = selfcue.run_report(config, args.id)
    print(dump_json(result))
    return 0


def _watch(args: argparse.Namespace, config: WorkbenchConfig) -> int:
    import json

    command = args.watch_command
    if command == "add":
        fields = ("path", "repo", "url", "ref", "endpoint", "name", "source")
        params = {name: getattr(args, name) for name in fields if getattr(args, name)}
        if args.key:
            params["item_key"] = args.key
        if args.argv_json:
            try:
                params["argv"] = json.loads(args.argv_json)
            except ValueError as exc:
                raise cues.CueError(f"--argv-json is not JSON: {exc}") from None
        print(dump_json(watches.add_watch(
            config, args.adapter, params, args.target, args.profile, owner=args.owner, interval_s=args.interval,
            ignore_actors=args.ignore_actor, shadow=args.shadow,
        )))
    elif command == "list":
        report = watches.list_watches(config)
        print(dump_json(report) if args.json else _format_watches(report))
    elif command == "rm":
        print(dump_json(watches.remove_watch(config, args.id)))
    elif command == "metrics":
        print(dump_json(watches.watch_metrics(config)))
    return 0


def _format_watches(report: dict) -> str:
    if not report["available"]:
        return report["reason"]
    lines = [
        f"{watch['id']:>4}  {watch['adapter']:<7} {watch['status']:<10} cue {watch['cue_id']}  {watch['source']} {watch['item_key']}"
        + (f"  ({watch['last_error'][:80]})" if watch["last_error"] else "")
        for watch in report["items"]
    ]
    return "\n".join(lines) or "No watches."


def _ask(args: argparse.Namespace, config: WorkbenchConfig) -> int:
    import getpass

    command = args.ask_command
    if command == "file":
        print(dump_json(asks.file(
            args.question, args.why_human, args.default, args.deadline, context=args.context, refs=args.ref,
            on=args.on, durable=args.durable, outward=args.outward, external=args.external, asked_by=getpass.getuser(),
            repo=args.repo, ask_anyway=args.ask_anyway, config=config,
        )))
    elif command == "list":
        report = asks.list_asks(config, args.tab)
        print(dump_json(report) if args.json else _format_asks(report))
    elif command == "show":
        ask = asks.get(args.id, config)
        if ask is None:
            raise asks.AskError(f"no ask {args.id}")
        print(dump_json(ask))
    elif command == "answer":
        approve = True if args.approve else False if args.reject else None
        print(dump_json(asks.answer(args.id, args.text, by=getpass.getuser(), via="cli", approve=approve, config=config)))
    elif command == "withdraw":
        print(dump_json(asks.withdraw(args.id, args.by, config)))
    elif command == "brief":
        text = asks.brief(args.session, config)
        if text:
            print(text)
    return 0


def _format_asks(report: dict) -> str:
    if not report["available"]:
        return report["reason"]
    lines = [
        f"{ask['id']:>5}  {ask['status']:<11} on {ask['on_whom'] or 'human'}  {' '.join(ask['question'].split())[:70]}"
        + (f"\n       {ask['if_no_answer']}" if ask["status"] == "open" else f"\n       {asks.wake_line(ask)}")
        for ask in report["items"]
    ]
    return "\n".join(lines) or "No asks."


def _when(epoch: int | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch else "-"


def _format_cues(report: dict) -> str:
    if not report["available"]:
        return report["reason"]
    lines = []
    for cue in report["items"]:
        state = "on" if cue["enabled"] else "off"
        what = cue["source_ref"] or " ".join((cue["prompt"] or "").split())[:60]
        lines.append(f"{cue['id']:>4}  {cue['kind']:<7} {state:<3} next {_when(cue['next_fire_at'])}  {cue['target'] or '-'}  {what}")
    return "\n".join(lines) or "No cues."


def _format_queue(report: dict) -> str:
    if not report["available"]:
        return report["reason"]
    lines = [
        f"{item['id']:>5}  cue {item['cue_id']}  {item['state']}" + (f" ({item['wait_reason']})" if item["wait_reason"] else "")
        + f"  due {_when(item['fire_at'])}  {item['target'] or '-'}"
        for item in report["items"]
    ]
    return "\n".join(lines) or "The queue is empty."


def _format_runs(report: dict) -> str:
    if not report["available"]:
        return report["reason"]
    lines = [
        f"{run['id']:>5}  cue {run['cue_id']}  {run['mode']:<8} {run['status']:<11} {_when(run['started_at'])}"
        + (f"  ${run['cost_usd']:.2f}" if run["cost_usd"] else "") + (f"  {run['output_tail'][:80]}" if run["output_tail"] else "")
        for run in report["items"]
    ]
    return "\n".join(lines) or "No runs yet."


RULE_STATEMENT_CHARS = 200
# Claude Code previews only 2,000 chars of a hook output over 10,000, and recall shares this hook.
RULES_BRIEF_CHARS = 1200
RULES_BRIEF_LIMIT = 5


def _rules_brief(config: WorkbenchConfig, session_id: str | None = None, fresh: bool = False) -> str:
    """Rules whose scope matches the current repo and branch, as compact lines for a hook.

    Matched on scope only: trigger words are common enough to fire a rule on
    unrelated prompts. Not threshold-gated, because the short prompts that
    inject no notes ("yes", "go") are where an unrepeated rule gets forgotten.
    With a session, each rule is shown once until fresh starts the session over.
    """
    import subprocess

    context = []
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if top.returncode == 0 and top.stdout.strip():
            context.append(f"repo:{Path(top.stdout.strip()).name}")
            branch = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if branch.returncode == 0 and branch.stdout.strip():
                context.append(f"branch:{branch.stdout.strip()}")
    except (OSError, subprocess.SubprocessError):
        pass
    report = rules_in_force(context=context, limit=RULES_BRIEF_LIMIT, config=config, record=False)
    return _format_rules_brief(report, config, session_id, fresh)[0]


def _format_rules_brief(report: dict, config: WorkbenchConfig, session_id: str | None, fresh: bool) -> tuple[str, list[int]]:
    """The brief, and the ids of the rules it shows; only those count as surfaced."""
    found = report.get("rules") or []
    if session_id and not fresh:
        shown_before = rules_shown(session_id, config)
        found = [rule for rule in found if rule["id"] not in shown_before]
    lines = ["Rules in force here (brain_context <key> for the full picture):"]
    shown: list[int] = []
    for rule in found:
        statement = " ".join(str(rule.get("statement", "")).split())
        if len(statement) > RULE_STATEMENT_CHARS:
            statement = statement[: RULE_STATEMENT_CHARS - 3].rstrip() + "..."
        line = f"- [rule#{rule['id']}] ({rule.get('scope')}) {statement}"
        # A rule that does not fit stays unshown, so the next prompt carries it.
        if len("\n".join([*lines, line])) > RULES_BRIEF_CHARS:
            break
        lines.append(line)
        shown.append(rule["id"])
    if session_id:
        record_rules_shown(session_id, shown, config, replace=fresh)
    record_surfaced(shown, config)
    if not shown:
        return "", shown
    if report.get("conflicts"):
        conflict = f"- conflicting rules at equal specificity: {report['conflicts']} — say which you followed"
        if len("\n".join([*lines, conflict])) <= RULES_BRIEF_CHARS:
            lines.append(conflict)
    return "\n".join(lines), shown


def _format_repairs(report: dict) -> str:
    repairs = report["repairs"]
    if not repairs:
        return "No rule has arguments swallowed into its statement."
    lines = []
    for repair in repairs:
        lines.append(f"rule#{repair['id']}")
        for field, value in repair["after"].items():
            if repair["before"][field]:
                lines.extend(_diff_lines("-", field, repair["before"][field]))
            lines.extend(_diff_lines("+", field, value))
        lines.append("")
    if report["applied"]:
        lines.append(f"Repaired {len(repairs)} rule(s).")
    else:
        lines.append(f"Dry run: {len(repairs)} rule(s) would change. Run export first, then rules-repair --apply.")
    return "\n".join(lines)


def _diff_lines(sign: str, field: str, value: str) -> list[str]:
    first, *rest = value.splitlines() or [""]
    return [f"{sign} {field}: {first}", *(f"{sign}   {line}" for line in rest)]


def _recall_brief(prompt: str, config: WorkbenchConfig, session_id: str | None = None) -> str:
    """Top brain hits for a user prompt, as compact one-liners.

    Threshold-gated so trivial prompts ("yes", "go") inject nothing: the prompt
    must carry at least two distinctive terms, and prompt_hits applies the
    relevance floor and per-session dedupe. Full note bodies stay pull-based
    via brain_recall — this only surfaces ids and hooks.
    """
    import re as _re

    prompt = prompt.strip()[:400]
    distinctive = _re.findall(r"[A-Za-z0-9_/-]{4,}", prompt)
    if len(set(term.lower() for term in distinctive)) < 2:
        return ""
    notes = prompt_hits(prompt, session_id=session_id, limit=5, config=config)
    if not notes:
        return ""
    lines = ["Possibly relevant brain notes (brain_recall <id/query> for full text):"]
    for note in notes:
        content = " ".join(str(note.get("content", "")).split())
        if len(content) > 150:
            content = content[:150].rstrip() + "..."
        project = note.get("project") or "-"
        lines.append(f"- [{note.get('kind', 'note')}#{note.get('id', '?')}] ({project}) {content}")
    return "\n".join(lines)


SUBAGENT_CONTEXT_CHARS = 2000


def _subagent_brief(payload_text: str, config: WorkbenchConfig) -> str:
    """Stash the Agent prompt on PreToolUse; on SubagentStart, return its recall as hook JSON."""
    import json

    try:
        payload = json.loads(payload_text)
    except ValueError:
        return ""
    if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str):
        return ""
    session_id = payload["session_id"]
    event = payload.get("hook_event_name")
    if event == "PreToolUse":
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, dict) and isinstance(tool_input.get("prompt"), str):
            agent_type = tool_input.get("subagent_type") or "general-purpose"
            model = tool_input.get("model") if isinstance(tool_input.get("model"), str) else ""
            stash_spawn_prompt(session_id, str(agent_type), tool_input["prompt"], config, model)
        return ""
    if event != "SubagentStart":
        return ""
    agent_type = str(payload.get("agent_type") or "")
    prompt, model = pop_spawn_prompt(session_id, agent_type, config)
    if not prompt:
        return ""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    guidance = _subagent_model_guidance(session_id, agent_type, model, cwd, config)
    # No session dedupe: the subagent has not seen what the parent was shown.
    # Guidance goes first so the cap below never cuts it.
    parts = [part for part in (guidance, _recall_brief(prompt, config), _rules_brief(config)) if part]
    if not parts:
        return ""
    context = "\n".join(parts)[:SUBAGENT_CONTEXT_CHARS]
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": context}})


def _subagent_model_guidance(session_id: str, agent_type: str, model: str, cwd: str | None, config: WorkbenchConfig) -> str:
    """The subagent block for the spawn's model, else its agent file's, else the parent's; empty on any failure."""
    import sys

    try:
        model = model or agent_file_model(agent_type, cwd)
        if model in ("", "inherit"):
            model = session_models(config).get(session_id, "")
        return subagent_guidance(model)
    except Exception as exc:  # noqa: BLE001 - recall and rules must still reach the subagent
        print(f"subagent model guidance failed: {exc!r}", file=sys.stderr)
        return ""


def _format_activity(report: dict) -> str:
    if report.get("error"):
        return f"Error: {report['error']}"
    window = report.get("window", {})
    lines = [f"Commits {window.get('since')} .. {window.get('until') or 'now'}"]
    lines.append(
        f"{report['total_commits']} commit(s) in {report['repos_with_activity']}/{report['repos_scanned']} repo(s)"
    )
    for repo in report.get("repos", []):
        lines.append("")
        lines.append(f"{repo['repo']} ({repo['commit_count']}) [{repo['branch']}]")
        for commit in repo["commits"]:
            lines.append(f"  {commit['sha']}  {commit['at'][:16].replace('T', ' ')}  {commit['subject']}")
    for key in ("hint", "note"):
        if report.get(key):
            lines.extend(["", report[key]])
    return "\n".join(lines)


def _format_crew(report: dict) -> str:
    lines = [f"Usage limit held until {report['limit_until']}"] if report["limit_until"] else []
    beat = report.get("dispatcher")
    if beat and beat["mode"] == "server":
        lines.append(f"Dispatcher heartbeat {beat['age_s']}s ago" + ("  STALE" if beat["stale"] else ""))
    for row in report.get("members", []):
        flags = [flag for flag, on in (("STALE", row["stale"]), ("guard_stale", row["guard_stale"])) if on]
        lines.append(
            f"{row['role']} {row['name']} ({row['host']})  {row['state'] or 'never seen'}"
            + (f" ({row['state_detail']})" if row["state_detail"] else "")
            + (f"  inbox {row['inbox']}" if row["inbox"] else "") + "".join(f"  {flag}" for flag in flags)
        )
    lines.extend(f"Error: {error}" for error in report.get("errors", []))
    for row in report["sessions"]:
        state = row.get("state") or "unknown"
        if row.get("state_detail"):
            state += f" ({row['state_detail']})"
        where = Path(row["repo"]).name + (f"@{row['branch']}" if row.get("branch") else "") if row.get("repo") else "-"
        lines.append(
            f"{row['session_id'][:8]}  {state}  {where}  {row.get('model') or '-'}  since {row.get('state_at') or row['started_at']}"
            + (f"  started by {row['started_by']}" if row.get("started_by") else "")
        )
    return "\n".join(lines) or "No sessions recorded."


def _format_health(report: dict) -> str:
    if report.get("error") or report.get("warning"):
        return report.get("error") or report["warning"]
    lines = []
    for check in report["checks"]:
        if check["suppressed"]:
            lines.append(f"{check['check']}: suppressed, {check['reason']}")
            continue
        samples = ", ".join(str(item) for item in check["sample_ids"])
        lines.append(f"{check['check']}: {check['count']} [{check['severity']}]" + (f" e.g. {samples}" if samples else ""))
    return "\n".join(lines)


def _format_guard_report(report: dict) -> str:
    if not report.get("available", True):
        return report["reason"]
    lines = []
    for rule in report["rules"]:
        label = f" ({rule['label']})" if rule["label"] else ""
        counts = "  ".join(
            f"{d} {rule[d + '_24h']}/{rule[d + '_7d']}" for d in ("deny", "ask", "warn", "log") if rule[d + "_7d"]
        )
        lines.append(f"{rule['rule']}{label}: {counts} (24h/7d), last {rule['last_fired']} in {rule['last_session']}")
    if not lines:
        lines.append("No guard events in 7 days.")
    if report["telemetry_gaps"]:
        lines.append(f"Telemetry gaps: {report['telemetry_gaps']} events could not be written")
    for item in report["stale_sessions"]:
        lines.append(f"Stale: session {item['session_id']} started on other standing instructions or hooks; restart it")
    for item in report["live_drift"]:
        lines.append(f"Drift: session {item['session_id']} ran {item['fingerprints']} versions of the guard code")
    for item in report["unguarded"]:
        lines.append(f"Unguarded: session {item['session_id']} never registered at SessionStart")
    return "\n".join(lines)


def _format_stores(report: list) -> str:
    lines = []
    for store in report:
        size = "missing" if store["size_bytes"] is None else f"{store['size_bytes']:,} bytes"
        items = "" if store["items"] is None else f", {store['items']:,} items"
        lines.append(f"[{store['group']}] {store['store']}: {store['answers']} ({size}{items}) {store['path']}")
    return "\n".join(lines)


def _format_context(report: dict) -> str:
    lines = [f"Context: {report['path']}", f"Exists: {report['exists']}"]
    if report.get("warnings"):
        lines.append("Warnings: " + "; ".join(report["warnings"]))
    if report.get("docs"):
        lines.append("")
        lines.append("Docs:")
        for doc in report["docs"]:
            lines.append(f"- {doc['title']} ({doc['path']})")
    if report.get("commands"):
        lines.append("")
        lines.append("Commands:")
        for command in report["commands"]:
            lines.append(f"- {command['command']} ({command['source']})")
    return "\n".join(lines)


def _format_search(report: dict) -> str:
    lines = [f"Search: {report['query']}"]
    for hit in report.get("hits", []):
        lines.append(f"- score={hit['score']} {hit['path']}:{hit['line']} {hit['snippet']}")
    return "\n".join(lines)


def _format_brief(report: dict) -> str:
    lines = [f"Brief: {report['query']}"]
    if report.get("likely_repos"):
        lines.append("")
        lines.append("Likely repos:")
        lines.extend(f"- {repo}" for repo in report["likely_repos"])
    if report.get("brain_notes"):
        lines.append("")
        lines.append("Brain notes:")
        for note in report["brain_notes"]:
            lines.append(f"- [{note['kind']}#{note['id']}] {note['content'][:200]}")
    if report.get("code_hits"):
        lines.append("")
        lines.append("Code hits:")
        for hit in report["code_hits"][:10]:
            lines.append(f"- {hit['repo_path']}/{hit['path']} {hit['snippet'][:160]}")
    if report.get("doc_hits"):
        lines.append("")
        lines.append("Doc hits:")
        for hit in report["doc_hits"][:10]:
            lines.append(f"- {hit['path']}:{hit['line']} {hit['snippet'][:160]}")
    if report.get("commands"):
        lines.append("")
        lines.append("Commands:")
        for command in report["commands"][:10]:
            lines.append(f"- {command['command']}")
    for warning in report.get("warnings", []):
        lines.append("")
        lines.append(f"Warning: {warning}")
    return "\n".join(lines)
