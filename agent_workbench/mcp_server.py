from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable

from . import asks
from .activity import recent_activity
from .brain import amend, export, forget, get_notes, promote, recall, remember, resolve, snooze
from .code_index import code_search, codebase_overview, index_status, rebuild_index, refresh_index
from .config import default_config
from .graph import stats as graph_stats
from .guards import guard_report
from .knowledge import WEEKLY_CHECKS, brain_health, brief_task, find_service_context, search_knowledge
from .ledger import limit_until, session_states
from .repo_state import repo_state
from .rules import context_view, forget_rule, remember_rule, rule_feedback, rules_in_force
from .scanners import doctor_report, mcp_health
from .util import dump_json
from .work_sources import work_sources_status


PROTOCOL_VERSION = "2025-06-18"

# Above this many notes, recall and brief_task return one-line summaries unless summary_only=false.
SUMMARY_THRESHOLD = 5
SUMMARY_CHARS = 160
RESULT_BYTE_CAP = 10_000
# Neither can be narrowed by an argument: a cut export or findings list could never be completed.
UNCAPPED_TOOLS = {"brain_export", "doctor_report"}


ToolHandler = Callable[[dict[str, Any]], dict[str, Any]]


TOOLS: dict[str, dict[str, Any]] = {
    "doctor_report": {
        "description": "Return local Agent Workbench diagnostics: secrets, MCP config, broad permissions, stale docs, and large state.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "mcp_health": {
        "description": "Check local MCP config health for Codex/Claude/project MCP files.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "search_knowledge": {
        "description": "Search local repo docs, AGENTS.md, CLAUDE.md, SKILL.md, and README files.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    "brief_task": {
        "description": "One-call orchestrated brief for a ticket/feature/phrase: merges code index hits, agent docs, saved brain notes, likely repos, and repo commands. Warns when another session edited a file in the code hits within the last week. A note list longer than 5 comes back as one-line summaries (id, kind, project, title, created date); fetch bodies with brain_recall ids=[...]. Results over ~10 KB drop whole items from the longest lists and set truncated.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "summary_only": {"type": "boolean", "description": "Force note summaries (true) or full bodies (false). Default: summaries when a list has more than 5 notes"},
                "session_id": {"type": "string", "description": "This session's id, printed at session start, so its own file claims are not reported back"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    "brain_remember": {
        "description": "Persist a durable note (decision, fact, gotcha, preference, todo, reference) so future sessions can recall it. Pass supersedes=[ids] when this note corrects/replaces older ones — superseded notes are hidden from default recall. The result may include similar_notes; review them and amend/supersede instead of stacking contradictions. Use kind=reference to pin canonical docs (runbooks, wiki pages, dashboards) with their title, key sections, and URL/id so they surface in recall and brief_task. For a reminder (\"remind me Friday at 3pm to ...\"), store kind=todo with due: resolve the phrase yourself to an absolute ISO time, then repeat the resolved time (the result's `due`) back to the user so a wrong guess is caught at once. A due reminder is shown on every prompt until brain_resolve or brain_snooze.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "kind": {"type": "string", "enum": ["decision", "fact", "gotcha", "preference", "todo", "note", "reference"]},
                "project": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "supersedes": {"type": "array", "items": {"type": "integer"}, "description": "Note ids this note corrects/replaces; they get hidden from default recall"},
                "due": {"type": "string", "description": "kind=todo only. An absolute ISO datetime (2026-12-12T15:00, local time unless it carries an offset) or a date (2026-12-12, meaning 09:00 local). No natural language: convert 'Friday 3pm' or 'next week' yourself"},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
    },
    "brain_amend": {
        "description": "Update an existing brain note in place: mode=append (default) adds a dated addendum, mode=replace rewrites the body. Prefer this over storing a near-duplicate note when correcting or extending earlier knowledge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["append", "replace"]},
            },
            "required": ["id", "content"],
            "additionalProperties": False,
        },
    },
    "brain_rule_remember": {
        "description": "Store a contextual RULE: how to behave in a context, learned from a correction. Different from brain_remember, which stores what is true. Give the narrowest scope that explains the correction (repo:x, workstream:y, audience:qa, task:z, channel:c) — a global rule applies everywhere and a global rule that is wrong somewhere gets ignored everywhere. A correction that restates an existing rule in the same scope sharpens that rule instead of duplicating it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statement": {"type": "string", "description": "The behaviour to follow"},
                "scope": {"type": "array", "items": {"type": "string"}, "description": "Context keys, each type:value. Omit for a rule that truly holds everywhere"},
                "why": {"type": "string", "description": "The user's reason, quoted where possible"},
                "example": {"type": "string", "description": "One real case this came from"},
                "trigger": {"type": "array", "items": {"type": "string"}, "description": "Words that signal the context is active even when the scope keys are not known"},
                "source": {"type": "string", "description": "Where this came from: ticket, thread, file:line, session date"},
            },
            "required": ["statement"],
            "additionalProperties": False,
        },
    },
    "brain_rules_in_force": {
        "description": "The rules governing the active context, most specific first. Retrieved by scope match rather than text similarity, so a rule comes back when you are in its context even when the prompt shares no words with the correction that created it. Reports which rules overlap at equal specificity so an ambiguity is visible rather than silently resolved.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The current request, matched against rule triggers"},
                "context": {"type": "array", "items": {"type": "string"}, "description": "Active context keys, each type:value"},
                "project": {"type": "string", "description": "Repo dir name; adds repo:<name> to the context"},
                "limit": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
    "brain_rule_feedback": {
        "description": "Record that a surfaced rule failed (outcome=corrected), or retire it (outcome=retire). There is no 'applied' outcome on purpose: self-reported compliance is not evidence, so the measurable facts are that a rule was surfaced and that the output still had to be corrected.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "outcome": {"type": "string", "enum": ["corrected", "retire"]},
            },
            "required": ["id", "outcome"],
            "additionalProperties": False,
        },
    },
    "brain_rule_forget": {
        "description": "Delete a RULE by id (ids come from brain_rules_in_force or brain_context), with its scope and trigger index rows. Rule ids and note ids are separate sequences; brain_forget deletes notes. Returns matched plus the deleted rule's statement and scope.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    "brain_context": {
        "description": "Everything known about behaving in one context: its rules most-specific-first, plus health flags — rules never surfaced there (likely mis-scoped) and rules corrected more than once after being shown (likely wrong).",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string", "description": "A single context key, type:value"}},
            "required": ["key"],
            "additionalProperties": False,
        },
    },
    "brain_promote": {
        "description": "Promote a personal brain note into a shared, git-versioned markdown reference file (team playbook, skill references/, runbook repo). Appends the note as a readable block and stamps the note so it is never promoted twice. Use when a personal learning proves general enough for the whole team.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "target": {"type": "string", "description": "Markdown file path to append the note to"},
            },
            "required": ["id", "target"],
            "additionalProperties": False,
        },
    },
    "brain_recall": {
        "description": "Search saved brain notes by query/project/kind; omit query to list most recent notes. Bound by when notes were stored with since/until ('yesterday', '2026-07-15', '7d'). Superseded notes are hidden unless include_superseded. Pass thread=<tag/key/keyword> for a chronological digest of every note on that storyline (superseded collapsed to stubs). Note: the brain holds durable facts, not an activity log — for what you actually did in a window, use recent_activity. More than 5 hits come back as one-line summaries (id, kind, project, title, created date) with truncated and notes_count; pass ids=[...] for full bodies. Results over ~10 KB drop whole notes and set truncated.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}, "description": "Fetch these notes in full by id (resolved and superseded included); other filters are ignored"},
                "summary_only": {"type": "boolean", "description": "Force summaries (true) or full bodies (false). Default: summaries above 5 hits"},
                "query": {"type": "string"},
                "project": {"type": "string"},
                "kind": {"type": "string"},
                "limit": {"type": "integer"},
                "include_resolved": {"type": "boolean"},
                "include_superseded": {"type": "boolean"},
                "thread": {"type": "string", "description": "Tag, issue key, or keyword to digest chronologically"},
                "since": {
                    "type": "string",
                    "description": "Only notes stored at/after this: YYYY-MM-DD, ISO timestamp, 'today', 'yesterday', or 'Nd'/'Nh'/'Nw' ago. Filters before `limit`, so nothing is silently dropped.",
                },
                "until": {
                    "type": "string",
                    "description": "Only notes stored at/before this (inclusive; a bare date covers that whole day).",
                },
            },
            "additionalProperties": False,
        },
    },
    "brain_forget": {
        "description": "Delete a brain NOTE by id (ids come from brain_recall). Not for rules: rule ids are a separate sequence, so use brain_rule_forget. Returns the deleted note's kind, project and title so a wrong id shows.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    "brain_resolve": {
        "description": "Mark a brain note resolved by id so default brain_recall hides it. On a reminder this means done: it stops showing on every prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    "brain_snooze": {
        "description": "Move a reminder (a todo with a due time) to a later time, so it stops showing until then and notifies again. Same formats as brain_remember due; resolve phrases like 'tomorrow morning' to an absolute time yourself and repeat it back to the user. Use brain_resolve when the reminder is done.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "until": {"type": "string", "description": "ISO datetime (local unless it has an offset) or a date (09:00 local)"},
            },
            "required": ["id", "until"],
            "additionalProperties": False,
        },
    },
    "brain_export": {
        "description": "Export all brain notes (including resolved) as a markdown document, optionally written to a file.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    "brain_graph": {
        "description": "Health of the links between brain notes, read-only: orphan notes (no inline reference in or out) with sample ids, references to note ids that do not exist, and the most-cited notes. Links are inline `<kind>#<id>` / `brain#<id>` references plus supersedes chains; resolved and superseded notes are left out. For the visual graph, run the CLI `graph` command.",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string", "description": "Only notes filed under this project"}},
            "additionalProperties": False,
        },
    },
    "brain_health": {
        "description": "Read-only hygiene checks over the brain and its rules, each with a count, sample ids, severity and cost: notes not recalled in 30 days (suppressed while recall stats are younger than that), notes changed in 7 days, references to missing, resolved or superseded notes, path:line references to missing files or lines, projects missing from the code index, near-duplicate rules and notes restating a rule, rules with swallowed markup, rules never surfaced or corrected twice, never/always rules without a why, and notes over 8 KB. Runs the daily tier by default; weekly=true adds injected hook block sizes and dead doc paths. Each run is kept in the ledger for trends.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "checks": {"type": "array", "items": {"type": "string", "enum": list(WEEKLY_CHECKS)}, "description": "Run only these checks"},
                "weekly": {"type": "boolean", "description": "Run every check, the weekly ones included"},
            },
            "additionalProperties": False,
        },
    },
    "guard_report": {
        "description": "Guard telemetry, read-only: deny, ask, warn and log counts per guard rule for 24 h and 7 d with the last time and session each fired, telemetry gaps (events that could not be written), sessions whose standing instructions, SessionStart hook or workbench HEAD changed since they started (they should restart), sessions that ran more than one version of the guard code, and sessions that fired guards or claimed files without registering at SessionStart (unguarded:bare).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "find_service_context": {
        "description": "Find likely repo/service context and commands for a service name.",
        "inputSchema": {
            "type": "object",
            "properties": {"service": {"type": "string"}},
            "required": ["service"],
            "additionalProperties": False,
        },
    },
    "rebuild_code_index": {
        "description": "Rebuild the local SQLite FTS code/product index. Defaults to the configured index roots (AGENT_WORKBENCH_INDEX_ROOTS, else .state/index-roots, else ~/repo). Writes only to the Agent Workbench .state directory.",
        "inputSchema": {
            "type": "object",
            "properties": {"roots": {"type": "array", "items": {"type": "string"}}},
            "additionalProperties": False,
        },
    },
    "refresh_code_index": {
        "description": "Incrementally refresh the local SQLite FTS code/product index (defaults to the configured index roots), skipping unchanged files; a new root is added alongside existing repos.",
        "inputSchema": {
            "type": "object",
            "properties": {"roots": {"type": "array", "items": {"type": "string"}}},
            "additionalProperties": False,
        },
    },
    "index_status": {
        "description": "Report code index freshness: repo/document counts and age in hours.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "code_search": {
        "description": "Search the local SQLite FTS code/product index. Run rebuild_code_index first if needed.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    "codebase_overview": {
        "description": "Return indexed repo/product overview: languages, package files, and docs.",
        "inputSchema": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    "work_sources_status": {
        "description": "Inspect configured work MCP sources: Slack, Google Workspace, Atlassian, and Agent Workbench. Does not expose secrets.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "repo_state": {
        "description": "Report a repo's working-tree state vs its deployed baseline: current branch, ahead/behind origin/main|master, dirty files, fetch staleness. Call before making claims about production behavior from local code — local checkouts often sit on feature branches with undeployed changes.",
        "inputSchema": {
            "type": "object",
            "properties": {"repo": {"type": "string", "description": "Repo name (under the repo/projects roots) or absolute path"}},
            "required": ["repo"],
            "additionalProperties": False,
        },
    },
    "crew_status": {
        "description": (
            "Read-only. Sessions in the registry with their state (registered, working, at_prompt, idle, limit, "
            "failed, stuck, ended), repo, branch, model, who started them, pid liveness and transcript mtime, "
            "plus limit_until: when a usage limit being held ends. Live states need setup.sh --crew."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"include_ended": {"type": "boolean", "description": "Also list sessions that ended in the last week"}},
            "additionalProperties": False,
        },
    },
    "recent_activity": {
        "description": (
            "What you committed in a time window, across every local repo (scans all branches, so "
            "unpushed work that `gh` cannot see still shows up). The git evidence for standups and "
            '"what did I do yesterday?" — commits only; pair it with Slack/calendar/PR lookups for a '
            "full picture, since this server has no network access. Returns per-repo commit counts by "
            "default; pass repo=<name> for that repo's commits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {
                    "type": "string",
                    "description": "Start of window: YYYY-MM-DD, ISO timestamp, 'today', 'yesterday', or 'Nd'/'Nh'/'Nw' ago. Default 'yesterday'.",
                },
                "until": {
                    "type": "string",
                    "description": "End of window (inclusive; a bare date covers that whole day). Omit for 'up to now'.",
                },
                "author": {
                    "type": "string",
                    "description": "Author name/email substring. Defaults per-repo to that repo's git config user.email.",
                },
                "repo": {
                    "type": "string",
                    "description": "Repo name or path from a previous call; returns only that repo, with its commits.",
                },
                "roots": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Override the directories scanned. Defaults to the index roots plus the projects root.",
                },
            },
            "additionalProperties": False,
        },
    },
    "ask_file": {
        "description": (
            "Ask a human (or a crew member) a question you cannot settle yourself, with a safe default applied if "
            "nobody answers by the deadline. why_human is required: name what you cannot decide (authority, a missing "
            "fact, taste, something irreversible); if none applies, decide it yourself. default_action proceed is "
            "refused for actions that reach other people (send, post, merge, invite, publish) or came from outside. "
            "When a stored decision or rule may already answer it, nothing is filed and `prior` lists them. "
            "The call never blocks: carry on and check ask_status. In a cue run, blocking=true queues this task's "
            "continuation to start once the ask settles, and you can end your turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "why_human": {"type": "string"},
                "default_action": {"type": "string", "enum": list(asks.DEFAULT_ACTIONS)},
                "deadline": {"type": "string", "description": "Absolute ISO datetime (local unless it has an offset) or a date (09:00 local); resolve relative phrases yourself"},
                "context": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}, "description": "Sources: ticket keys, file paths, docs, channel + date. Required when durable"},
                "on": {"type": "string", "description": "human (default) or a crew member declared in .state/crew/members.json"},
                "blocking": {"type": "boolean"},
                "durable": {"type": "boolean", "description": "Store the answer as a decision note"},
                "outward": {"type": "boolean", "description": "The action reaches other people. proceed needs false, stated"},
                "external": {"type": "boolean", "description": "The action was prompted by outside content. proceed needs false, stated"},
                "session_id": {"type": "string", "description": "This session's id; recorded as unverified, so check ask_status for the answer"},
                "repo": {"type": "string"},
                "ask_anyway": {"type": "boolean", "description": "File even though `prior` came back"},
            },
            "required": ["question", "why_human", "default_action", "deadline"],
            "additionalProperties": False,
        },
    },
    "ask_status": {
        "description": "Read-only. An ask's state, its answer or the default applied, and the line a wake carries.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    "ask_list": {
        "description": "Read-only. Asks newest first; tab on_you (open, for a human), others (open, for members), unconfirmed or resolved.",
        "inputSchema": {
            "type": "object",
            "properties": {"tab": {"type": "string", "enum": list(asks.TABS)}, "limit": {"type": "integer"}},
            "additionalProperties": False,
        },
    },
    "ask_answer": {
        "description": (
            "Answer an ask addressed to this session's crew member (via=member; the member is the one this server "
            "was started for, not an argument), or relay a chat answer (via=chat, by=the sender). A relayed chat "
            "answer stays unconfirmed until a human confirms it on the bench or the CLI. Asks for a human and guard "
            "approvals cannot be answered as a member."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "answer": {"type": "string"},
                "via": {"type": "string", "enum": ["member", "chat"]},
                "by": {"type": "string", "description": "via=chat: who sent the answer; ignored for via=member"},
            },
            "required": ["id", "answer", "via"],
            "additionalProperties": False,
        },
    },
    "ask_withdraw": {
        "description": "Withdraw an open ask this cue run filed and no longer needs; a guard ask cannot be withdrawn.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}

_TARGET = {"type": "string", "description": "Folder the run works in; must be one the profile may target"}
_PROMPT = {"type": "string", "description": "What the run is asked to do"}
_REFS = {"type": "array", "items": {"type": "string"}, "description": "References such as cal:<id> or brain#<id>"}
_CUE_COMMON = {
    "profile": {"type": "string", "description": "Profile to run under; a cue run may only use its own"},
    "priority": {"type": "integer", "description": "0 or lower; an agent cannot jump ahead of human cues"},
    "refs": _REFS,
    "reason": {"type": "string", "description": "Why this cue exists, shown to the human"},
    "source_ref": {"type": "string", "description": "What caused it: an event id, a watch id, brain#<id>, a queue item"},
    "source_trust": {
        "type": "string", "enum": ["internal", "allowlisted", "external"],
        "description": (
            "external (content from someone not on an allowlist) holds the cue for a human yes. Default internal "
            "from an interactive session, external from a cue run, and never more trusted than the run that sets it"
        ),
    },
}
TOOLS.update({
    "cue_set": {
        "description": (
            "Schedule your own future work: a headless run of your agent CLI at a time, on a schedule, or when a "
            "condition holds. Exactly one of at (ISO time, local unless it has an offset), cron, every (seconds), or "
            'when ({"after": queue_item_id}, {"ask": id}, {"watch": id}). For a meeting, at= the start minus the lead, '
            'with refs=["cal:<id>"]. '
            "Returns cue_id and next_fire_local: repeat that resolved time back to the user. Capped per agent "
            "(20 an hour, 50 open), chain depth 3, repeats under 15 minutes refused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET, "prompt": _PROMPT,
                "at": {"type": "string"}, "cron": {"type": "string"}, "every": {"type": "integer"},
                "when": {"type": "object"}, "tz": {"type": "string", "description": "IANA zone for cron"},
                "budget_usd": {"type": "number", "description": "Daily spend cap for this cue"},
                "expires_at": {"type": "string", "description": "ISO time after which the cue never fires"},
                **_CUE_COMMON,
            },
            "required": ["target", "prompt"],
            "additionalProperties": False,
        },
    },
    "queue_add": {
        "description": (
            "Add one queue item: a headless run that starts once every depends_on item is done (done with proof; "
            "done_unproven never counts) and not_before has passed. Same caps as cue_set."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET, "prompt": _PROMPT,
                "depends_on": {"type": "array", "items": {"type": "integer"}},
                "not_before": {"type": "string", "description": "ISO time"},
                **_CUE_COMMON,
            },
            "required": ["target", "prompt"],
            "additionalProperties": False,
        },
    },
    "run_start": {
        "description": (
            "Start a headless run now, through the cue dispatcher and its guard checks. RunSpec: cwd, prompt or "
            "prompt_path, profile, started_by, priority. Model, tools and limits come from the profile. host is "
            "headless, or on a server bg or tmux with the crew member to wake. Returns run_id and status running, deferred (with the wait reason) or refused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": _TARGET, "prompt": _PROMPT, "prompt_path": {"type": "string", "description": "A file inside cwd"},
                "profile": {"type": "string"}, "started_by": {"type": "string"}, "priority": {"type": "integer"},
                "host": {"type": "string"}, "member": {"type": "string"}, "permission_mode": {"type": "string"}, "bare": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    "cue_list": {
        "description": "Cues, by default only those you set or that are in your chain (mine=false lists every cue).",
        "inputSchema": {"type": "object", "properties": {"mine": {"type": "boolean"}}, "additionalProperties": False},
    },
    "cue_cancel": {
        "description": "Cancel a cue you set or one in your chain; its waiting items are cancelled and running ones stopped.",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"], "additionalProperties": False},
    },
    "queue_list": {
        "description": "Queue items, newest first, with why each waits; state= filters (waiting, running, done, done_unproven, failed, ...).",
        "inputSchema": {"type": "object", "properties": {"state": {"type": "string"}}, "additionalProperties": False},
    },
    "queue_cancel": {
        "description": "Cancel a queue item you created or one in your chain.",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"], "additionalProperties": False},
    },
    "run_report": {
        "description": "Read-only. A queue item's state and its latest run: status, exit code, cost, proof verdict, subagent use.",
        "inputSchema": {
            "type": "object", "properties": {"queue_item_id": {"type": "integer"}}, "required": ["queue_item_id"],
            "additionalProperties": False,
        },
    },
})
CUE_TOOLS = ("cue_set", "queue_add", "run_start", "cue_list", "cue_cancel", "queue_list", "queue_cancel", "run_report")


def serve() -> int:
    handlers: dict[str, ToolHandler] = {
        "doctor_report": lambda args: doctor_report(default_config()),
        "mcp_health": lambda args: mcp_health(default_config()),
        "search_knowledge": lambda args: search_knowledge(args.get("query", ""), default_config(), args.get("limit")),
        "brief_task": lambda args: _brief_task(args),
        "find_service_context": lambda args: find_service_context(args.get("service", ""), default_config()),
        "rebuild_code_index": lambda args: rebuild_index(default_config(), args.get("roots")),
        "refresh_code_index": lambda args: refresh_index(default_config(), args.get("roots")),
        "index_status": lambda args: index_status(default_config()),
        "code_search": lambda args: code_search(args.get("query", ""), default_config(), args.get("limit", 20)),
        "codebase_overview": lambda args: codebase_overview(args.get("target"), default_config()),
        "brain_remember": lambda args: remember(
            args.get("content", ""),
            args.get("kind", "note"),
            args.get("project"),
            args.get("tags"),
            default_config(),
            supersedes=args.get("supersedes"),
            due=args.get("due"),
        ),
        "brain_promote": lambda args: promote(args.get("id", 0), args.get("target", ""), default_config()),
        "brain_rule_remember": lambda args: remember_rule(
            args.get("statement", ""),
            args.get("scope"),
            args.get("why"),
            args.get("example"),
            args.get("trigger"),
            args.get("source"),
            default_config(),
        ),
        "brain_rules_in_force": lambda args: rules_in_force(
            args.get("prompt"),
            args.get("context"),
            args.get("project"),
            args.get("limit", 10),
            default_config(),
        ),
        "brain_rule_feedback": lambda args: rule_feedback(args.get("id", 0), args.get("outcome", ""), default_config()),
        "brain_rule_forget": lambda args: forget_rule(args.get("id", 0), default_config()),
        "brain_context": lambda args: context_view(args.get("key", ""), default_config()),
        "brain_amend": lambda args: amend(
            args.get("id", 0),
            args.get("content", ""),
            args.get("mode", "append"),
            default_config(),
        ),
        "brain_recall": lambda args: _brain_recall(args),
        "repo_state": lambda args: repo_state(args.get("repo", ""), default_config()),
        "recent_activity": lambda args: _recent_activity(args),
        "crew_status": lambda args: {
            "sessions": session_states(default_config(), include_ended=bool(args.get("include_ended"))),
            "limit_until": limit_until(default_config()),
        },
        "brain_forget": lambda args: forget(args.get("id", 0), default_config()),
        "brain_resolve": lambda args: resolve(args.get("id", 0), default_config()),
        "brain_snooze": lambda args: snooze(args.get("id", 0), args.get("until", ""), default_config()),
        "brain_export": lambda args: export(args.get("path"), default_config()),
        "brain_graph": lambda args: graph_stats(args.get("project"), default_config()),
        "brain_health": lambda args: brain_health(checks=args.get("checks") or (WEEKLY_CHECKS if args.get("weekly") else None)),
        "guard_report": lambda args: guard_report(default_config()),
        "work_sources_status": lambda args: work_sources_status(default_config()),
        **{name: (lambda args, name=name: _cue_tool(name, args)) for name in CUE_TOOLS},
        "ask_file": lambda args: _asks(_ask_file, args),
        "ask_status": lambda args: _asks(lambda a: asks.status(a.get("id", 0), default_config()), args),
        "ask_list": lambda args: _asks(lambda a: asks.list_asks(default_config(), a.get("tab"), a.get("limit", 100)), args),
        "ask_answer": lambda args: _asks(_ask_answer, args),
        "ask_withdraw": lambda args: _asks(_ask_withdraw, args),
    }
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            response = _handle_request(request, handlers)
        except Exception as exc:
            response = _error(None, -32603, str(exc))
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


def _handle_request(request: dict[str, Any], handlers: dict[str, ToolHandler]) -> dict[str, Any] | None:
    method = request.get("method")
    request_id = request.get("id")
    if request_id is None:
        return None
    if method == "initialize":
        client_version = (request.get("params") or {}).get("protocolVersion")
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": client_version if client_version == PROTOCOL_VERSION else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agent-workbench", "version": "0.5.0"},
                "instructions": (
                    "Agent Workbench: local setup diagnostics, an FTS code index over ~/repo, and a persistent brain. "
                    "Start a task with brief_task (merges code hits, docs, brain notes, and pinned references). "
                    "Store durable decisions/gotchas with brain_remember; correct earlier notes with brain_amend or "
                    "supersedes=[ids] instead of stacking contradictions. Use brain_recall thread=<key> for a "
                    "chronological storyline digest. Before claiming how production behaves, run repo_state on the "
                    "repo — local checkouts often carry undeployed branches."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"tools": [{"name": name, **spec} for name, spec in TOOLS.items()]},
        }
    if method == "tools/call":
        params = request.get("params", {})
        name = params.get("name")
        args = params.get("arguments") or {}
        handler = handlers.get(name)
        if not handler:
            return _error(request_id, -32602, f"Unknown tool: {name}")
        result = handler(args)
        if name not in UNCAPPED_TOOLS:
            result = _cap_result(result)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": dump_json(result)}],
                "structuredContent": result,
                "isError": False,
            },
        }
    return _error(request_id, -32601, f"Method not found: {method}")


def _cue_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """The self-cueing tools; a refusal comes back as {"error": reason} so the agent can read why."""
    from . import selfcue

    config = default_config()
    # Only declared arguments pass, so a caller cannot hand in its own environment or identity.
    args = {key: value for key, value in args.items() if key in TOOLS[name]["inputSchema"]["properties"]}
    calls: dict[str, Callable[[], dict[str, Any]]] = {
        "cue_set": lambda: selfcue.cue_set(config, args.pop("target", ""), args.pop("prompt", ""), **args),
        "queue_add": lambda: selfcue.queue_add(config, args.pop("target", ""), args.pop("prompt", ""), **args),
        "run_start": lambda: selfcue.start(config, args),
        "cue_list": lambda: selfcue.cue_list(config, mine=args.get("mine", True)),
        "cue_cancel": lambda: selfcue.cue_cancel(config, args.get("id", 0)),
        "queue_list": lambda: selfcue.queue_list(config, args.get("state")),
        "queue_cancel": lambda: selfcue.queue_cancel(config, args.get("id", 0)),
        "run_report": lambda: selfcue.run_report(config, args.get("queue_item_id", 0)),
    }
    try:
        return calls[name]()
    except selfcue.CueError as exc:
        return {"error": str(exc)}


def _asks(call: ToolHandler, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return call(args)
    except asks.AskError as exc:
        return {"error": str(exc)}


def _ask_file(args: dict[str, Any]) -> dict[str, Any]:
    return asks.file(
        args.get("question", ""), args.get("why_human", ""), args.get("default_action", ""), args.get("deadline", ""),
        context=args.get("context"), refs=args.get("refs"), on=args.get("on", "human"),
        blocking=bool(args.get("blocking")), durable=bool(args.get("durable")), outward=args.get("outward"),
        external=args.get("external"), asked_by=_asker(args), run_id=os.environ.get("AGENT_WORKBENCH_RUN_ID"),
        repo=args.get("repo"), ask_anyway=bool(args.get("ask_anyway")), config=default_config(),
    )


def _ask_withdraw(args: dict[str, Any]) -> dict[str, Any]:
    run_id = os.environ.get("AGENT_WORKBENCH_RUN_ID")
    if not run_id:
        return {"error": "over MCP only a cue run withdraws its own asks; outside one, let the deadline apply the default"}
    return asks.withdraw(args.get("id", 0), run_id, default_config())


def _asker(args: dict[str, Any]) -> str | None:
    """The cue run this server was launched in; else the caller's session id, marked unverified and never briefed."""
    if os.environ.get("AGENT_WORKBENCH_RUN_ID"):
        return os.environ["AGENT_WORKBENCH_RUN_ID"]
    return f"unverified:{args['session_id']}" if args.get("session_id") else None


def _ask_answer(args: dict[str, Any]) -> dict[str, Any]:
    # The bench and the CLI are the human channels, and MCP does not offer them.
    if args.get("via") not in ("member", "chat"):
        return {"error": "over MCP an ask is answered via member or chat"}
    if args["via"] == "member":
        by = os.environ.get("AGENT_WORKBENCH_MEMBER", "")
        if not by:
            return {"error": "this session was not started as a crew member, so it cannot answer as one"}
    else:
        by = args.get("by", "")
    return asks.answer(args.get("id", 0), args.get("answer", ""), by=by, via=args["via"], config=default_config())


def _brain_recall(args: dict[str, Any]) -> dict[str, Any]:
    if args.get("ids"):
        result = get_notes(args["ids"], default_config())
        if args.get("summary_only"):
            _summarise(result, "notes", True)
        return result
    result = recall(
        args.get("query"),
        args.get("project"),
        args.get("kind"),
        args.get("limit", 20),
        args.get("include_resolved", False),
        default_config(),
        thread=args.get("thread"),
        include_superseded=args.get("include_superseded", False),
        since=args.get("since"),
        until=args.get("until"),
    )
    _summarise(result, "notes", args.get("summary_only"))
    return result


def _brief_task(args: dict[str, Any]) -> dict[str, Any]:
    result = brief_task(args.get("query", ""), default_config(), args.get("session_id"))
    for key in ("brain_notes", "pinned_references"):
        _summarise(result, key, args.get("summary_only"))
    return result


def _recent_activity(args: dict[str, Any]) -> dict[str, Any]:
    result = recent_activity(
        args.get("since", "yesterday"),
        args.get("until"),
        args.get("author"),
        args.get("roots"),
        default_config(),
    )
    repo = args.get("repo")
    if repo:
        result["repos"] = [entry for entry in result["repos"] if repo in (entry["repo"], entry["path"])]
        if not result["repos"]:
            _add_hint(result, f"no activity for repo {repo!r} in this window; call without repo to list active repos.")
    elif result.get("repos"):
        for entry in result["repos"]:
            entry.pop("commits", None)
        _add_hint(result, "counts only; pass repo=<name> for that repo's commits.")
    return result


def _summarise(result: dict[str, Any], key: str, summary_only: bool | None) -> None:
    """Swap note bodies for one-line summaries in place; summary_only=None means only above the threshold."""
    notes = result.get(key)
    if not isinstance(notes, list) or not notes:
        return
    if summary_only is None:
        summary_only = len(notes) > SUMMARY_THRESHOLD
    if not summary_only:
        return
    result[key] = [_note_summary(note) for note in notes]
    result["truncated"] = True
    result[f"{key}_count"] = len(notes)
    _add_hint(result, f"{key} are summaries; brain_recall ids=[...] returns full bodies.")


def _note_summary(note: dict[str, Any]) -> dict[str, Any]:
    lines = (note.get("content") or "").strip().splitlines()
    title = lines[0].strip() if lines else ""
    if len(title) > SUMMARY_CHARS:
        title = title[: SUMMARY_CHARS - 1] + "…"
    summary = {key: note.get(key) for key in ("id", "kind", "project", "created_at_iso")}
    summary["title"] = title
    return summary


def _cap_result(result: Any) -> Any:
    """Drop whole items from the largest lists until the serialised result fits RESULT_BYTE_CAP."""
    if not isinstance(result, dict) or _size(result) <= RESULT_BYTE_CAP:
        return result
    dropped: dict[str, int] = {}
    result["truncated"] = True
    result["dropped_items"] = dropped
    _add_hint(result, f"result capped at {RESULT_BYTE_CAP} bytes; narrow the query or filters to see the dropped items.")
    while _size(result) > RESULT_BYTE_CAP:
        # A list is never emptied, so one oversized item still comes back whole.
        candidates = [(path, items) for path, items in _lists(result, "") if len(items) > 1]
        if not candidates:
            break
        path, items = max(candidates, key=lambda candidate: _size(candidate[1]))
        items.pop()
        dropped[path] = dropped.get(path, 0) + 1
    return result


def _lists(value: Any, path: str):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _lists(child, f"{path}.{key}" if path else key)
    elif isinstance(value, list):
        yield path, value
        for child in value:
            yield from _lists(child, f"{path}[]")


def _size(value: Any) -> int:
    return len(dump_json(value).encode("utf-8"))


def _add_hint(result: dict[str, Any], hint: str) -> None:
    result["hint"] = f"{result['hint']} {hint}" if result.get("hint") else hint


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
