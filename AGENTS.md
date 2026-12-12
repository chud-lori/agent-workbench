# Agent Workbench — Agent Guide

Local, dependency-free MCP server + CLI: FTS code index over `~/repo`, persistent cross-tool memory ("brain"), and local AI-setup diagnostics. No LLM calls; deterministic retrieval only.

Registered MCP names: `agent-workbench` (Claude Code), `agent_workbench` (Codex).
CLI fallback: `python3 <path-to-agent-workbench>/run_cli.py <command>` (this repo's root).

New machine? See **Harness setup** below to register the MCP and install the standing instructions into your own harness configs.

## Standing instructions (any harness, any repo)

0. **Coding discipline** — four rules for *how* to change code, not which tool to use. They apply to any agent in any harness; the full version with examples and a check per rule is `harness/coding-discipline.md`, which setup.sh installs to `~/.config/agent-workbench/coding-discipline.md` so the standing instructions can point at a fixed path.
   1. **Think before coding.** State the assumptions that matter. Present both readings of an ambiguous request rather than silently picking one. Push back once when a simpler path exists. Stop and name what is unclear instead of guessing — a question costs a minute, a wrong premise costs the review and the revert.
   2. **Simplicity first.** Minimum code that solves the problem: no unrequested features, no abstraction for a single use, no configurability nobody asked for, no error handling for impossible states, no premature generality. 200 lines where 50 would do gets rewritten before it is shown.
   3. **Surgical changes.** Touch only what the request requires — no drive-by refactors, reformatting, or comment tidying of adjacent code. Match the surrounding style even where you would differ. Mention pre-existing dead code; delete only the orphans your own change created. Every changed line should trace to something the human asked for.
   4. **Goal-driven execution.** Recast the task as something checkable ("fix the bug" → "write a test that reproduces it, then make it pass"), state multi-step plans as `<step> → verify: <check>`, then run the checks and report what they actually printed. "Should work" is not a result, and neither is a green test you did not run.

   The tradeoff is deliberate — caution over speed — so use judgment on trivial fixes.

   **Review your own diff before reporting it done.** `/pr-review` applies the numbered rules to *someone else's* PR; the same rules apply to your own work without anyone invoking a skill. setup.sh copies the checklist to `~/.config/agent-workbench/review-rules.md` so it is readable with no skill loaded. The **Gate** tier applies to every change, however small: unparameterised input reaching an interpreter, a secret in code or logs, an unbounded destructive operation, a swallowed failure, or re-entry into a recorded `gotcha`. Scope the rest to the diff — a one-line fix needs the Gate tier only; a change touching schemas, shared code, or several files earns the Justify and Lock tiers as well. Say which rules you knowingly accepted and why, rather than leaving the human to find them.

1. **Task start**: for a nontrivial ticket/feature/bug, call `brief_task` with the ticket key or feature phrase first. It returns likely repos, code hits, doc hits, saved brain notes, and runnable repo commands in one call — use it before grepping manually.
2. **Store durable knowledge**: when you learn something durable during work — schema quirks, deploy steps, API behaviors, tricky conventions, decisions made with the user — save it with `brain_remember`:
   - `kind`: `decision` | `fact` | `gotcha` | `preference` | `todo` | `note` | `reference`
   - `project`: repo directory name (e.g. `my-api`)
   - `tags`: short keywords for recall
   - Every note must include a source reference — a ticket key, Slack channel + date, doc name, file path, or for code on GitHub a permalink pinned to a commit SHA (`repo@sha path:line`; branch links rot). Notes without breadcrumbs are dead ends.
   - Never store secrets, tokens, or anything trivially derivable from the code itself.
3. **Correct, don't contradict**: when new knowledge corrects or extends an earlier note, use `brain_amend` (append a dated addendum, or replace the body) or re-store with `supersedes=[ids]` — superseded notes are hidden from default recall so stale claims can't resurface as truth. `brain_remember` returns `similar_notes` when it spots likely overlap; review them before stacking a near-duplicate.
4. **Recall before re-deriving**: before answering questions about past decisions or cross-repo conventions, check `brain_recall` (query, or filter by `project`/`kind`). Pass `thread=<tag/key/keyword>` for a chronological digest of one storyline (superseded collapsed to stubs), or `since=`/`until=` (`'yesterday'`, `'2026-07-15'`, `'7d'`) to bound by when notes were stored. When a stored todo is done, mark it with `brain_resolve` (do not forget it — history matters); resolved notes are hidden from default recall unless you pass `include_resolved`. Back up the brain with `brain_export`.
   - **Reminders**: "remind me Friday at 3pm to …" is a `todo` stored with `due`. Resolve the phrase to an absolute time yourself (the workbench parses only ISO datetimes and dates) and repeat the resolved time back to the user. A due reminder is injected on every prompt until `brain_resolve` (done) or `brain_snooze(id, until)` (later).
   - The brain is a store of durable facts, **not an activity log**. "What did I do yesterday?" is not a recall question: use `recent_activity` for the git evidence and the `/standup` skill to merge it with Slack, calendar, and PRs.
5. **Pin canonical sources**: store runbooks, wiki pages, dashboards as `kind=reference` notes (title + key sections + URL/page id). They surface in `brain_recall` and as `pinned_references` in `brief_task`.
5b. **Promote what proves general**: the brain is personal; teams share through git-versioned markdown. When a personal note proves broadly useful (a gotcha others will hit, a convention), `brain_promote` it into the team's reference file/playbook and open a PR there. Evidence and one-off details stay personal.
5c. **Attribute rules**: when a stored note or convention decides something in your work, say so in one short line — `brain#42: this repo ships without unit tests` — so the human knows it was a recorded rule, not a whim.
6. **Check deployed reality**: before claiming how production behaves or writing prod patches, run `repo_state` on the repo — local checkouts often sit on feature branches with undeployed changes. `brief_task` runs this automatically when the query mentions prod/deploy and warns on divergence.
7. **Index freshness**: if `code_search`/`brief_task` warn the index is stale, run `refresh_code_index` (incremental, fast). `rebuild_code_index` only after changing index roots.
8. **Diagnostics**: `doctor_report` when local AI setup misbehaves (secrets hygiene, MCP config, permissions); `mcp_health` for MCP config checks; `work_sources_status` when the Slack/Google/Atlassian connector MCPs misbehave.

## Tool map

| Tool | Use |
|---|---|
| `brief_task` | one-call task context pack (code + docs + brain + pinned references + commands; warns on prod-divergent repos, and on code hits another session edited this week; pass `session_id` to leave out your own). A note list longer than 5 comes back as summaries; `summary_only` forces either way |
| `brain_remember` / `brain_recall` / `brain_forget` | persistent cross-session, cross-tool memory (`supersedes=[ids]` retires corrected notes; `thread=` digests a storyline; `since=`/`until=` bounds by when a note was stored). More than 5 hits come back as one-line summaries (id, kind, project, title, created date) with `truncated`; `ids=[...]` fetches full bodies |
| `brain_amend` | correct/extend an existing note in place (append a dated addendum or replace) |
| `brain_rule_remember` / `brain_rules_in_force` | contextual **rules** — how to behave in a context, learned from a correction. Retrieved by scope match, never text similarity |
| `brain_rule_feedback` / `brain_context` | record that a surfaced rule failed or retire it; view one context's rules plus health flags (never surfaced, keeps being corrected) |
| `brain_rule_forget` | delete a rule by id. Rule ids and note ids are separate sequences, so `brain_forget` deletes notes only and names the note it removed. Rule ids are never reissued (`rule_seq`, like `note_seq`) |
| recall telemetry | every `brain_recall` hit increments that note's `recall_count` and stamps `last_recalled_at`. A rehearsed note then outranks an equally-matching note nobody has opened. Counters appear in recall output only once non-zero, and never reorder a date-ordered listing |
| note ids | monotonic and never reissued. SQLite frees the rowid of the highest row on delete, and a note id is a reference — cited by hand as `brain#42` and by every side table — so a reused id rebinds those silently. `brain.NOTE_KEYED_TABLES` lists every table `forget()` must clear, and a test fails if a table keys on `note_id` without being listed |
| `brain_promote` | append a proven note to a shared, git-versioned markdown reference (team playbook); stamps the note so it promotes once |
| `brain_resolve` | mark a todo/note resolved (hidden from default recall; `include_resolved` shows it) |
| reminders | `brain_remember` with `kind=todo` and `due` (ISO datetime, local unless it has an offset; a bare date means 09:00 local) makes a reminder. `due` on any other kind, or text that is not ISO, is rejected. Stored in the `note_due` side table as UTC epoch seconds, not as a column on the FTS `notes` table, which has no column indexes and would need a full rebuild to gain one. `brain_snooze(id, until)` moves it and lets it notify again; `brain_resolve` marks it done |
| `brain_export` | dump all brain notes to markdown (backup) |
| `brain_graph` | link health of the brain, read-only: orphan notes, references to ids that do not exist, most-cited notes. Edges are inline `<kind>#<id>` / `brain#<id>` references plus supersedes chains. The CLI twin `run_cli.py graph` opens the Graph page of the bench; `--export FILE` writes one self-contained HTML holding every note's text, redacted unless `--no-redact` |
| `run_cli.py bench` | operator console on loopback (CLI only, no MCP tool): Overview, Cues (queue, runs, reminders), Crew with a Guard tab, Asks, Watches, Brain search and note pages, rules with surfaced and corrected counts, recall stats, Brain health, and the graph. Loopback bind only, `Host` checked, reads are GET and HEAD with SQLite `mode=ro`; writes are JSON `POST`s needing the session cookie, a matching `Origin` and the page's CSRF token, refused without `--allow-writes` except the stop switch, and each attempt is written to the append-only `bench_audit` table in `.state/bench-audit.sqlite` before it runs, and logged as a `bench:<action>` guard event; a persistent 0600 token exchanged for a `SameSite=Strict` cookie holding an in-memory session value, and every returned string passed through `scanners.redact` |
| `brain_health` | read-only hygiene checks, each with a count, sample ids, severity and cost: stale and recently changed notes, references to missing, resolved or superseded notes, dead `path:line` references, projects missing from the index, near-duplicate, corrupt, silent, corrected and unexplained rules, oversized notes. `weekly=true` adds injected hook block sizes and dead doc paths. `stale_30d` stays suppressed until recall stats are 30 days old. Runs are kept in `brain_health_runs` in the ledger. CLI `brain-health [--json] [--check NAME] [--weekly]`; CLI `stores [--json]` maps where knowledge lives, who writes and reads it, and its live size |
| `crew_status` | read-only session registry: every session's state (`registered`, `working`, `at_prompt`, `idle`, `limit`, `failed`, `stuck`, `ended`), repo, branch, model, who started it, pid liveness and transcript mtime, plus `limit_until`. Live states need `setup.sh --crew`. CLI `crew status [--all] [--json]` |
| `guard_report` | guard telemetry, read-only: deny, ask, warn and log counts per guard rule for 24 h and 7 d, telemetry gaps, sessions to restart because the standing block, SessionStart hook or workbench `HEAD` changed, sessions that ran two versions of the guard code, and sessions that never registered at SessionStart (`unguarded:bare`). Events live 30 days in `guard_events` in the ledger. CLI `guard-report [--json]` |
| `repo_state` | branch + ahead/behind origin/main|master + dirty/staleness for a repo — run before prod-behavior claims |
| `recent_activity` | commits you made in a time window across every local repo (all branches, so unpushed work shows) — the git half of "what did I do yesterday?". Per-repo counts by default; `repo=<name>` returns that repo's commits |
| result size | every tool result is capped at about 10 KB by dropping whole list items, flagged with `truncated` and `dropped_items`. `brain_export` and `doctor_report` are exempt, since no argument could narrow them |
| `code_search` | bm25 keyword search over indexed repos |
| `codebase_overview` | languages/package files/docs per indexed repo |
| `search_knowledge` | live search over CLAUDE.md/AGENTS.md/SKILL.md/READMEs |
| `find_service_context` | locate repo + commands for a service name |
| `rebuild_code_index` / `refresh_code_index` / `index_status` | manage the index |
| `doctor_report` / `mcp_health` / `work_sources_status` | diagnostics |
| `ask_file` / `ask_status` / `ask_list` / `ask_answer` / `ask_withdraw` | asks: a question for a human or crew member with a safe default (`do_not_run`, `do_not_send`, `hold`, `proceed`) and a deadline. `why_human` is required; `proceed` needs `outward=false` and `external=false` stated and is refused for outward actions; a prior decision comes back as `prior` instead of an ask. Non-blocking: check `ask_status`; in a cue run, `blocking=true` queues the task's continuation. A human answers from the bench or a terminal (`ask answer`); over MCP only the addressed member named by the server's `AGENT_WORKBENCH_MEMBER`, or a chat relay that stays unconfirmed. These checks stop accidents, not a determined same-user process. Readers `asks.list_asks`, `asks.get`; the bench answers with `asks.answer_ask` |

## Harness setup (per user machine)

Everything below assumes this repo is cloned at `$WORKBENCH`, wherever that is — defaults derive from the clone's own location, so no particular directory layout is assumed. The only requirement is Python ≥3.10 — the [work-mcp](https://github.com/chud-lori/work-mcp) sidecar (Slack/Google connector MCPs) is optional; without it, `work_sources_status` simply reports it absent and everything else works. To set up the connectors too, clone work-mcp beside this repo (or set `AGENT_WORKBENCH_WORK_MCP_ROOT`) and follow its README/setup.sh.

**Recommended: run `./setup.sh`** — it does every numbered step below in one idempotent pass: detects your harnesses (Claude Code / Codex / Gemini CLI), registers the MCP server, installs the standing instructions into the right global instruction file (marker-fenced `<!-- agent-workbench:start/end -->` block, refreshed in place on re-run), wires the Claude Code hooks via `harness/install_hooks.py` (re-runs upgrade existing entries instead of duplicating), optionally seeds guard patterns, offers optional companion plugins and skills from upstream (caveman for concise output; a multi-phase security-audit skill; prints ponytail's in-app install prompts — none is vendored here, so each stays current with its own maintainer and carries no licence obligation into this repo; any already installed as a Claude Code plugin or skill is skipped), shows the index roots and lets you add folders, and builds the index, or refreshes new folders and changed files when one exists. `./uninstall.sh` reverses all of it but never touches `.state/` — the brain survives. The steps below are the manual equivalent.

**1. Register the MCP server:**

```bash
# Claude Code (user scope = all projects)
claude mcp add --scope user agent-workbench python3 "$WORKBENCH/run_mcp.py"

# Codex — add to ~/.codex/config.toml
[mcp_servers.agent_workbench]
command = "python3"
args = ["<WORKBENCH>/run_mcp.py"]
startup_timeout_sec = 20
tool_timeout_sec = 90
enabled = true

# Gemini CLI — add to ~/.gemini/settings.json under "mcpServers"
"agent-workbench": { "command": "python3", "args": ["<WORKBENCH>/run_mcp.py"] }
```

**2. Install the standing instructions** so every session uses the workbench without being asked. Append `harness/standing-instructions.md` to your harness's global instruction file:

```bash
cat "$WORKBENCH/harness/standing-instructions.md" >> ~/.claude/CLAUDE.md   # Claude Code
cat "$WORKBENCH/harness/standing-instructions.md" >> ~/.codex/AGENTS.md   # Codex
cat "$WORKBENCH/harness/standing-instructions.md" >> ~/.gemini/GEMINI.md  # Gemini CLI
```

**3. Point it at your code and build the index:**

```bash
export AGENT_WORKBENCH_REPO_ROOT=~/repo            # where your work repos live (default ~/repo)
export AGENT_WORKBENCH_INDEX_ROOTS=~/repo          # optional: extra roots, colon-separated
python3 "$WORKBENCH/run_cli.py" index
```

Set the env vars in your shell profile if you change the defaults; the MCP server reads them at launch. Without `AGENT_WORKBENCH_INDEX_ROOTS`, the roots come from `.state/index-roots` (one path per line), which setup.sh appends to when you add folders, and fall back to the repo root. `refresh-index` with a new root adds it alongside the repos already indexed, and drops repos under the refreshed roots that are gone from disk; `index` rebuilds everything from scratch.

**4. Install the SessionStart hook (Claude Code):** records the session (`session_id`, repo, branch, `started_at`) in `.state/ledger.sqlite`, prints the session id for `brief_task`, auto-injects the 5 most recent brain notes and every overdue reminder (from all projects) into every session's context, self-updates the workbench (background `git pull --ff-only`, only on a clean working tree), and refreshes the code index in the background. The matcher includes `resume|clear|compact` so the brain **re-primes after a context compaction or clear** instead of fading mid-session; on `compact` or `clear` (the payload's `source` field) it also re-shows the rules in force, which the prompt hook shows only once per session. Add to `~/.claude/settings.json` (replace `<WORKBENCH>` with your clone path):

```json
{"hooks": {"SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/session-start.sh"}]}]}}
```

The script resolves the workbench root from its own location, prints nothing if the brain is empty, and always exits 0 so it can never break session start. A resumed or compacted session re-registers under the same `session_id`, keeping its first `started_at`. Every hook reads its stdin through `harness/hooks/lib/hook-input.sh`, which sets `HOOK_PAYLOAD` and `HOOK_SESSION_ID`, so no hook parses `session_id` on its own. (All the hook snippets here are what `harness/install_hooks.py` writes for you.)

**5. Install the Stop hook (Claude Code):** enforces the "store durable knowledge" instruction instead of leaving it to model judgment. At every turn end it blocks the stop once and tells the model to save any decisions, gotchas, run results, or new conventions from the turn with `brain_remember` (or end immediately if nothing durable was learned). The `stop_hook_active` flag guarantees it can never loop, and the script always exits 0.

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/stop-memory-checkpoint.sh"}]}]}}
```

**6. Install the UserPromptSubmit hook (Claude Code):** approximates involuntary human recall. On every user prompt it first injects every reminder that is due and not resolved or superseded, whatever the prompt says, as `Reminder due Fri 12 Dec 15:00 (2h ago), brain#N: <first line>`. That is one query driven off the `note_due_at` index (a `CROSS JOIN` keeps the planner from scanning the FTS table; `tests/test_reminders.py` asserts the plan), capped at 10 lines, and its errors go to `.state/hook-errors.log` rather than the prompt. It then FTS-matches the prompt against brain notes and injects up to 5 one-line hits (ids + hooks) into the turn's context; full bodies stay pull-based via `brain_recall`. Trivial prompts ("yes", "go") inject nothing, and a hit must clear `prompt_recall.RELEVANCE_FLOOR`: its bm25 score divided by `sqrt(distinct prompt terms) * ln(note count)`, so long prompts and large brains are not favoured and conversational filler stays under the floor. Within one session (keyed on the hook's `session_id`) a note is injected once and only again on a stronger match; that state is `.state/prompt-recall-sessions.json`, dropped after 24 hours and capped at the 50 newest sessions. It then injects the rules whose scope matches the working directory's `repo:` and `branch:` (plus global rules), each once per session (the same sessions file), with statements cut to 200 characters and the block held to 1,200. Always exits 0.

```json
{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/prompt-recall.sh"}]}]}}
```

**7. Install the PreToolUse guard (Claude Code, optional):** forces explicit human approval for any Bash command matching your guard patterns — enforcement outside the model, for the commands that must never run on autopilot (prod hosts, destructive infra). The mechanism is generic; patterns are per-machine and untracked: copy `harness/guard-patterns.example.txt` to `.state/guard-patterns.txt` and add your org's regexes (or point `AGENT_WORKBENCH_GUARD_PATTERNS` elsewhere). No patterns file = no pattern matching. Separately, the guard denies an agent's `git commit` when `harness/gates/check_diff.py` finds a script-enforced Gate violation (CR-02 secret shapes, CR-09 swallowed failures) in the added lines; `gate-allow: CR-NN` in a comment on the flagged line overrides one known false positive. This is agent-scoped rather than a git hook because those checks are not conventions to impose on every repo on the machine. `rules.md` labels each Gate rule script-enforced or model-enforced, and `tests/test_gates.py` shows each check catching a real case and passing its near-miss. Every deny and ask is recorded in the ledger's `guard_events` (command redacted and cut to 120 characters) and read back by `guard_report`; a `ConfigChange` hook (`config-change.sh`, which `install_hooks.py` wires) records settings edits beside them.

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/pretooluse-guard.sh"}]}]}}
```

**7a. Install the edit claim hook (Claude Code):** `harness/hooks/claim-edit.sh`, wired as `PostToolUse` on `Edit|Write|MultiEdit|NotebookEdit`, claims the edited file for the session in the ledger's `claims` table. Its only reader is `brief_task`: when a code hit is a file another session claimed in the last week, it warns "another session (<id>) claimed <repo>/<path> 20 minutes ago". The claim warns and never blocks, because a session that exits without releasing a claim would otherwise lock the file. Claims older than a week are ignored and deleted on the next write. This is a lock with an expiry, not a tracker: conclusions that outlive the task go to the brain through `brain_remember`.

```json
{"hooks": {"PostToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/claim-edit.sh"}]}]}}
```

**7b. Install the subagent recall hook (Claude Code):** `harness/hooks/subagent-recall.sh` is wired twice. As `PreToolUse` with matcher `Agent` it stashes the spawn prompt in `.state/spawn-prompts/` and prints nothing, so the call is never rewritten or blocked. As `SubagentStart` it claims that prompt and returns the same note hits and rules `prompt-recall.sh` would give it, as `hookSpecificOutput.additionalContext`, which Claude Code adds to the subagent's context before its first prompt ([hooks reference](https://code.claude.com/docs/en/hooks#subagentstart)). The stash exists because the `SubagentStart` payload carries `agent_id` and `agent_type` but not the prompt. A start claims the oldest stashed prompt from its session, preferring one of the same agent type; parallel spawns were observed to start in call order, and a stash older than two minutes is dropped. Rewriting the prompt with `PreToolUse` `updatedInput` was rejected: in auto mode Claude Code denies an `Agent` call whose input a hook changed after review. No session dedupe applies, since the subagent has not seen what the parent was shown, and the block is capped at 2000 characters. A resumed subagent gets nothing, because a resume makes no `Agent` call.

```json
{"hooks": {"PreToolUse": [{"matcher": "Agent", "hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/subagent-recall.sh"}]}], "SubagentStart": [{"hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/subagent-recall.sh"}]}]}}
```

**7c. Install the model guidance hook (Claude Code):** `harness/hooks/model-switch.sh`, wired as `PostModelSwitch`, prints the new model's prompting guidance from `harness/model-guidance/`. Claude Code sends it with the next request ([hooks reference](https://code.claude.com/docs/en/hooks#postmodelswitch)). `session-start.sh` adds the same block on `startup`, `compact` and `clear`, and `subagent-recall.sh` adds the model's subagent bullets. A model with no guidance file gets nothing. `harness/model-guidance/README.md` covers the file format, the budgets and the refresh.

```json
{"hooks": {"PostModelSwitch": [{"hooks": [{"type": "command", "command": "bash <WORKBENCH>/harness/hooks/model-switch.sh"}]}]}}
```

Together the hooks close the second-brain loop at the harness level: SessionStart primes, UserPromptSubmit recalls per-turn, SubagentStart recalls per-spawn, Stop stores, PreToolUse guards. Cost: one extra short model pass per turn plus a few injected lines per prompt.

**8. Install the brain-harvest skill (Claude Code):** the hooks capture knowledge from *interactive agent work*; `/brain-harvest` backfills everything else. Run it weekly: it scans your merged PRs (`gh`), resolved Jira tickets, and Slack activity for the past window, dedupes against existing brain notes, and proposes new notes — nothing is stored without your approval. Works with any model. Skill source: `harness/skills/brain-harvest/SKILL.md`; setup.sh symlinks it, or manually:

```bash
mkdir -p ~/.claude/skills && ln -s "$WORKBENCH/harness/skills/brain-harvest" ~/.claude/skills/brain-harvest
```

Requires the `gh` CLI (authenticated) plus the Atlassian and Slack MCPs for full coverage; missing sources are skipped with a note.

**9. Install the standup skill (Claude Code):** `/standup` answers "what did I do yesterday?" — the one question the brain cannot answer, because it stores durable facts rather than an activity log. It merges four sources the model fans out over: `recent_activity` (git, incl. unpushed branches), `gh` PRs, Slack, and Google Calendar, then verifies threads before writing a paste-ready Done / Today / Blockers summary. setup.sh symlinks every directory under `harness/skills/`, so it installs alongside brain-harvest; manually:

```bash
mkdir -p ~/.claude/skills && ln -s "$WORKBENCH/harness/skills/standup" ~/.claude/skills/standup
```

Degrades cleanly: any missing source is skipped and called out, since a silently absent source reads as "nothing happened there."

**10. Install the evidence skills (Claude Code):** four more skills follow the same fan-out-and-verify pattern as `/standup` — resolve named people, repos and tickets to exact keys, gather from every source in parallel, verify threads before presenting, cite a surface for every line. That convention is written once, in `harness/skills/fan-out-and-verify.md`, which setup.sh copies to `~/.config/agent-workbench/fan-out-and-verify.md`; `/standup`, `/brain-harvest`, `/postmortem`, `/why` and `/meeting-prep` point at it and keep only the prose where they differ. Re-run setup.sh after editing it, since the installed file is a copy:

- `/postmortem` — reconstruct an incident from Slack + `recent_activity` + deploys + PRs + tickets into a timeline (cause introduced → detected → mitigated → resolved), a blameless five-whys, and a draft with owned action items. Ends by *proposing* one root-cause `gotcha` for the brain — approval-gated.
- `/why` — code archaeology: climb blame → commit → PR → ticket → Slack → brain to answer "why does this code exist", with a cited evidence chain and an honest "no recorded reason survives" when the chain dead-ends.
- `/meeting-prep` — one-page brief for the next calendar event: agenda + what changed since last occurrence + what you owe / are owed + likely topics, from calendar, Slack, Jira, PRs, and brain notes.
- `/pr-review` — opinionated review of a GitHub PR, branch, or working diff: loads the project's recorded gotchas/decisions first (a change that walks back into a recorded trap is the highest-value finding), then checks comment noise, overengineering, security, algorithmic efficiency, simplicity, and maintainability. Every finding needs a concrete fix; an "overengineered" call must name the simpler alternative and an "inefficient" one must name the scale where it hurts. Posting to GitHub is approval-gated and never `--approve`s. Complements Claude Code's built-in `/code-review` (correctness bugs) rather than duplicating it. Findings cite numbered rules from `harness/skills/pr-review/rules.md` (CR-01…CR-38, tiered Gate / Justify / Lock, each naming the evidence it demands), are attacked once before being reported (a finding you never tried to kill is a guess with a rule number attached), and can be written as records checked by `harness/skills/pr-review/validate_findings.py` — stdlib, no dependencies — which fails a `confirmed` record missing its trace, an unknown rule id, or a severity on a `needs_validation` record; with `--repo` it also fails a `confirmed` location that is not a real line of a file inside the checkout, and with `--diff` one that is not on a line the change added, unless the record says `pre_existing: true`. A repository's `THREAT-MODEL.md` (or `docs/THREAT-MODEL.md`), read from the base branch, aims the review and drops the findings it declares out of scope, each recorded as `rejected` with the entry cited; `threat-model-template.md` is a starting point for owners. The review closes with a mechanical verdict — FAIL on any Gate finding, PASS WITH FIXES, or an honest PASS. CR-35…37 make a recorded gotcha, decision, or preference outrank any generic review opinion. The review starts by running `harness/gates/check_diff.py` over the diff, which decides the script-enforced parts of CR-02 and CR-09; a clean exit does not clear the model-enforced rest.

- `/voice` — drafts a message in the user's own voice, and learns that voice from the messages they actually sent. It owns the harvest and the draft gate; it does **not** own storage. Voice is one context (`audience:<person>`, `channel:<name>`), so a voice rule is an ordinary contextual rule in the rule engine, and `brain_context audience:<name>` *is* the profile — there is no second artifact to keep in sync. The live thread outranks a harvested pattern, raw message bodies and `U0…` ids are never stored, and with no Slack connector it says so and falls back to the brain's existing correction notes.

setup.sh symlinks every directory under `harness/skills/`, so these install with the rest; manually:

```bash
mkdir -p ~/.claude/skills
for s in postmortem why meeting-prep pr-review; do ln -s "$WORKBENCH/harness/skills/$s" ~/.claude/skills/$s; done
```

**11. Install the brain-primed agent types (Claude Code):** a subagent gets no SessionStart priming, no prompt-recall injection, and none of the parent's context. Measured over 211 local subagent transcripts, before the subagent recall hook (step 7b) existed: 208 could reach the brain, 5 called `brain_recall`, and 0 ever got a note injected. That hook now injects the notes matching the spawn prompt, but only the first 400 characters of the prompt are matched and only one-line hits arrive, so recall that follows the task as it unfolds still has to live in the subagent's own system prompt. `harness/agents/` ships three types that recall before they act:

- `scout` — read-only investigator: `brain_recall`/`brief_task` first, filesystem second; reports `path:line` and `brain#id`, and flags notes the code contradicts.
- `implementer` — writes to the project's recorded conventions (decisions, gotchas, preferences), matches surrounding style, and proves the change with the project's own checks.
- `adversary` — loads the project's known failure modes (`kind=gotcha`) before reading a diff, then reports only findings with a concrete failure scenario.

setup.sh symlinks every `harness/agents/*.md` into `~/.claude/agents/`; manually:

```bash
mkdir -p ~/.claude/agents
for a in "$WORKBENCH"/harness/agents/*.md; do ln -s "$a" ~/.claude/agents/"$(basename "$a")"; done
```

The parent's half of the job is a standing instruction: hand a subagent *evidence* (file:line, the snippet, `brain#id`), not conclusions it must re-derive.

**An implementer does not review its own change.** Its `tools:` allowlist holds no `Agent` or `Task` tool and its prompt forbids asking for a reviewer, because a reviewer the author briefs checks the author's account rather than the code. The parent runs `adversary` itself with the diff, the task, and the project's gotchas, and leaves out the implementer's summary; the adversary sets such a summary aside if one reaches it. This is a convention the parent follows, not a mechanism: a session that calls both agents can still pass whatever context it likes. `tests/test_agent_types.py` fails if the implementer gains a spawn tool.

When several subagents share a named entity, resolve it once in the parent and put the exact keys at the top of every brief, so no agent re-resolves it with a looser match:

```text
Resolved keys (use these exactly; do not substitute a name or substring match):
- person: account id U…, git author "Jane Doe <jane@example.com>"  (confirmed: profile lookup + git log --author sample)
- repos: org/api, org/web  (confirmed: listed by the user)
- ticket: PROJ-123  (confirmed: opened it)
Task: <what this agent does>  Returns: <the record shape>
```

**Their return is schema-checked, not read as prose.** Each type declares a ```returns-schema``` block in its own markdown, and the parent runs `harness/agents/validate_return.py <type> -` over the reply before believing any of it. Every record must name evidence — `path`, `brain_id`, `commit`, a `command` with what it printed (even when the output would not reproduce), or for an implementer the verification command and what it printed — because a claim the parent cannot trace is a guess with a sentence around it. This is the boundary rule in the standing instructions: an uncited claim does not cross from a subagent to its parent, or from one session to the next, and the parent never cites the subagent as its source. `scout` and `adversary` records may add `verified_against` (`repo@ref sha`, or `local checkout only`), since a `path:line` read on a feature branch looks the same as one read on the deployed branch. One bad record rejects the **whole** return: dropping it would lose work silently, which is the failure the validator exists to prevent. An empty record list is legal only for `adversary`, where finding no bug is a real answer. `tests/test_agent_returns.py` also checks each agent's own worked example against its own schema, so a type cannot teach the shape it would reject.

**They recall through Bash, not the MCP tools.** Each type runs with a restricted `tools:` allowlist, and that allowlist holds no `mcp__agent-workbench__*` tool — so an instruction to call `brain_recall` is an instruction to call a tool the agent does not have. The first version shipped exactly that: agents guessed a name (`agent-workbench__brain_recall`) and failed with "No such tool available". Listing an MCP tool in `tools:` is not a dependable fix either, since unknown allowlist names are dropped silently. So setup.sh installs a launcher at `~/.config/agent-workbench/bin/aw` (outside the clone, like the git hooks) and every agent type recalls with it:

```bash
"${XDG_CONFIG_HOME:-$HOME/.config}/agent-workbench/bin/aw" recall "<keywords>" --project <repo> --kind gotcha
```

This also keeps agent prompts free of any machine-specific clone path. `tests/test_agent_types.py` fails if an agent is told to use a tool its allowlist lacks.

**12. Install the slash commands (Claude Code):** `harness/commands/*.md` ships prompts you invoke by name. A command is the right shape when the *behaviour* should be opt-in per turn rather than standing — the opposite of a hook, which fires on every turn in every project whether you wanted it or not.

- `/say <prompt>` — answers, then speaks the answer aloud through macOS `say`. The model writes a short spoken version (no markdown, no code, no URLs) and plays it detached, so a long utterance does not hold the turn open.

A Stop hook could speak every reply instead, and that was the first design. It does not survive contact with the Stop hook in step 5: that one blocks turn-end once, so `Stop` fires twice per turn, and a speaking hook reads a half-finished answer on the first fire before being killed mid-word and restarted on the second. `stop_hook_active` does not reliably distinguish the last fire, so there is no clean gate. A command also lets the model write *for the ear* rather than running a finished reply through a markdown stripper.

setup.sh symlinks every `harness/commands/*.md` into `~/.claude/commands/`; manually:

```bash
mkdir -p ~/.claude/commands
for c in "$WORKBENCH"/harness/commands/*.md; do ln -s "$c" ~/.claude/commands/"$(basename "$c")"; done
```

A newly linked command is live immediately, including in the session that linked it.
**13. Contextual rules (any harness):** a brain note records *what is true*; a rule records *how to behave here*. The two are not interchangeable, because the same situation needs different behaviour in different contexts — what counts as enough testing depends on whether it is a dependency bump or a feature, and how a message is phrased depends on who reads it.

Rules live in their own table in `brain.sqlite` and are retrieved by **scope match, not text similarity**. That is the whole point: a correction stored while preparing a test handoff comes back on "is this ready for QA?", which shares no words with it. Note recall could never make that connection.

- `brain_rule_remember` — statement, the user's reason, one real example, and the narrowest scope that explains the correction: `repo:x`, `workstream:y`, `task:z`, `audience:qa`, `channel:c`. A rule restating one already in the same scope sharpens it rather than stacking a near-duplicate.
- `brain_rules_in_force` — the rules governing the active context, most specific first. A rule applies when **every** key in its scope is active, which is also the inheritance mechanism: declare `repo:svc` and `workstream:runtime-upgrade` together and you inherit the rules of each, with no parent pointers. Ties fall to the key type, ordered `repo` > `workstream` > `task` > `audience` > `channel`, then to the newest rule.
- `brain_rule_feedback` / `brain_context` — a rule corrected twice after being shown is wrong; one `brain_context` reports as never surfaced is scoped to keys that never co-occur. Neither is visible unless the failure is recorded.

Scope and trigger are stored on the rule as text, because that is what a human reads back, and mirrored into `rule_scope` / `rule_trigger` for lookup. The candidate query is driven off those indexes rather than scanning the table, since `prompt-recall.sh` runs it on **every** turn; `tests/test_rules.py` asserts the query plan contains no `SCAN rules`. A global rule carries a `@global` sentinel key so even that branch is indexed, and a brain written before the index tables existed backfills itself on first use rather than needing a migration step.

**Conflicts are reported, not hidden.** Two equally-specific rules whose statements overlap come back as `conflicts`, and the standing instructions say to follow the first and name it. Two equally-specific rules that say unrelated things are not a conflict, they are two rules.

**There is deliberately no `applied` outcome.** Whether the model truly obeyed a rule is self-reported, and self-reported compliance is not evidence. What can be measured is that a rule was surfaced and that the user still had to correct the output.

`prompt-recall.sh` injects the rules in force on every prompt, next to the note hits. It matches on **scope only**: the hook knows `repo:` and `branch:` from the working directory, so it injects global rules and rules every one of whose keys is among those. Trigger words are not used there, because common words fired `task:` and `workstream:` rules on unrelated prompts; triggers still apply when `brain_rules_in_force` is called with a `prompt`. Unlike note recall it is not threshold-gated, because a one-word prompt is exactly where an unrepeated rule gets forgotten. A rule is injected once per session and again after a compact or clear; its statement is cut to 200 characters behind its `rule#id`, and `brain_context` holds the full text.

`brain_rule_remember` refuses a statement over 600 characters, or one containing `<parameter`, `</statement>` or `</why>`: a tool call with misquoted arguments swallows `why` and `example` into the statement. `run_cli.py rules-repair` splits rules already stored that way back into their fields. It is a dry run that prints the diff until given `--apply`; export the brain first.

**14. Transcript retention (Claude Code):** setup.sh sets `cleanupPeriodDays: 3650` in `~/.claude/settings.json` when unset. Claude Code otherwise prunes `~/.claude/projects` after **30 days**, silently deleting session history on a rolling basis. An existing value is left alone.

**14a. Reminder notifications (opt-in):** a reminder otherwise surfaces only when you next type. `./setup.sh --notify` runs `harness/install_notify.py`, which schedules `run_cli.py notify-due` every 5 minutes: a launchd agent (`~/Library/LaunchAgents/agent-workbench.notify-due.plist`) on macOS, a systemd user timer (`agent-workbench-notify-due.timer`) on Linux, or a crontab line where systemd is absent. Each reminder notifies once (`note_due.notified_at`), and again only after a snooze. The text reaches `osascript` as an argument, never inside the script, and `notify-send` after `--`. Output goes to `.state/notify-due.log`, and only when something was sent or failed. Without the flag nothing is installed; `./uninstall.sh` or `python3 harness/install_notify.py --remove` takes it out.

**14b. Session registry and usage (opt-in crew hooks):** `./setup.sh --crew` (or `python3 harness/install_hooks.py --crew`) adds `harness/hooks/session-state.sh` on `UserPromptSubmit`, `PermissionRequest`, `PreToolUse`/`PostToolUse` for `AskUserQuestion`, `Notification` (`idle_prompt|elicitation_dialog|elicitation_url_dialog`), `Stop`, `StopFailure` and `SessionEnd`, and wraps the status line with `harness/hooks/statusline-usage.sh`, which records `rate_limits` and then runs your own command. Without the flag the default hook set is unchanged; SessionStart still fills the new columns (model, permission mode, transcript path, pid, account). `--remove` takes the crew hooks out and restores the status line. There is no catch-all `PreToolUse` hook, so a state can lag mid-turn: `crew_status` reports the transcript's mtime and whether the pid is alive for that. A launcher sets `AGENT_WORKBENCH_STARTED_BY`, `AGENT_WORKBENCH_RUN_ID`, `AGENT_WORKBENCH_CREW`, `AGENT_WORKBENCH_ROLE` and `AGENT_WORKBENCH_HOST_KIND` in the session's environment, and SessionStart records them. Readers in Python: `ledger.session_states(config, start_timeout_s=60, include_ended=False)` and `ledger.limit_until(config, account=None)`, both read-only.

**14c. Cue dispatcher (opt-in):** `./setup.sh --cues` (a laptop) or `--crew` (a server) runs `harness/install_notify.py --cues local|server`. Local mode schedules `run_cli.py cue tick` every 2 minutes; server mode keeps `cue run` alive under launchd `KeepAlive` or a systemd user service with `Restart=on-failure`, adds `cue deadman --restart` every 5 minutes, and runs `loginctl enable-linger` on Linux. Either one removes the reminder notifier, since the dispatcher runs `notify-due` as an upkeep cue, and records what it wrote in `.state/crew/os-entries.json`; `cue os-diff` compares the OS scheduler with that file and writes only with `--apply`. Cues, the queue and run history live in `.state/crew.sqlite`. `cue add` makes a prompt cue (`--at`, `--cron` or `--every`, `--target`, `--profile`, `--catchup run_once|skip`, `--max-late`); command cues come only from `.state/crew/commands.json`, which, like `dispatcher.json`, is read only when it is yours and mode 0600. Profiles come from the unattended guard's `load_profile`. `cue pause [--all|--chain N|--member X] [--hard]` and `cue resume` work from a shell whatever else is down. Agent runs need the unattended guard (`agent_workbench/unattended.py`); without it `cue tick` holds them and exits 1 with "unattended guard not installed (#61)". Each run's environment carries `AGENT_WORKBENCH_RUN_ID`, `AGENT_WORKBENCH_CUE_ID` and `AGENT_WORKBENCH_CHAIN_ID`, which guard events record. Server-only features (`cue run`, `cue deadman`, `pause --member`, `alert_argv`, MemoryMax) fail in local mode with "not available in local mode (server mode only)". Readers for the bench: `cues.list_cues`, `cues.queue_view`, `cues.list_runs`. ARCHITECTURE.md has the full model.

**15. Install the commit attribution guard (any agent, any harness):** two plain git hooks in `harness/git-hooks/`, so the rule holds for *every* assistant that commits — and for humans — rather than depending on one vendor's instructions:

- `commit-msg` **strips** AI-attribution lines (`Co-Authored-By:` / `Assisted-by:` naming an assistant, `Generated with …`, robot-emoji lines) and reports what it removed. It strips rather than rejects because the outcome that matters is a clean message, and stripping reaches it in one pass even when an agent's own harness keeps re-adding the trailer.
- `pre-commit` **refuses** a commit whose author or committer is an assistant/bot identity, or whose email is unset. Identity is fixed before the message exists and a hook cannot rewrite it, so this one must reject.

Both chain to a repo-local hook of the same name afterwards, so enabling them machine-wide never silently disables a project's own hooks.

setup.sh **copies** them to `~/.config/agent-workbench/git-hooks/` and points git at that. Never symlink a hook into the working tree it guards: checking out a branch that predates the hook makes the symlink dangle, and a dangling hook fails *silently* — the worst way for a guardrail to fail. Because they are copies, re-run setup.sh after editing a hook.

```bash
HOOKS_DIR=~/.config/agent-workbench/git-hooks
mkdir -p "$HOOKS_DIR"
cp "$WORKBENCH"/harness/git-hooks/{commit-msg,pre-commit} "$HOOKS_DIR"/
chmod +x "$HOOKS_DIR"/*

git config --global core.hooksPath "$HOOKS_DIR"   # every repo on the machine
# or, one repo only:
cp "$HOOKS_DIR"/* <repo>/.git/hooks/
```

Why it exists: an AI trailer that reaches GitHub attaches a bot account to the repository's contributor graph, and that cache persists long after the trailer is scrubbed. `git commit --no-verify` still bypasses the hooks by design — this is a guardrail against automation, not a lock against the repo owner. Human co-authors and prose that merely mentions these tools are deliberately left alone (`tests/test_commit_guard.py`).

## Machine-local instructions (third-party plugins)

The marker-fenced block in each harness's global instruction file is **shared**: it is this repo's content, it is refreshed in place on every `setup.sh` run, and it reaches anyone who clones the repo. Anything that depends on software only *you* installed does not belong there — it would break for everyone else, and a refresh would overwrite a hand-edit anyway.

Write it **below** the `<!-- agent-workbench:end -->` marker instead, under a heading like `# Machine notes`. setup.sh never touches anything outside the fences.

The case that keeps coming up is a **quality or house-style plugin whose rules ship as skills**. Enabling such a plugin does nothing on its own: skills load on demand, so unless a session invokes one, the rules sit unread on disk and output is unaffected. To actually apply it, the machine-local note should say three things:

1. **Which skill**, by name, and **when to load it** — "before finishing a change that touches code comments" is actionable; "follow the style guide" is not.
2. **Which rules win** where the plugin overlaps the `/pr-review` rules in `harness/skills/pr-review/rules.md`. Two rule sets that quietly disagree are worse than one: decide the precedence and write it down.
3. That it is **instruction-based**, not enforced. A note makes the skill likely to load, not guaranteed. A hook cannot substitute here, because it cannot tell from the tool call alone whether the change touched the thing the plugin governs.

To check whether a plugin is actually shaping your output, grep your instruction files for its skill names. No reference means nothing is cueing it, however enabled it looks in `settings.json`.

## What setup.sh cannot install for you

The MCP server, the hooks, the skills and the agent types install from this repo. Everything the *skills* then reach for comes from outside it, and a missing one rarely announces itself: the skill runs, returns a thinner answer, and nothing says a source was absent. setup.sh therefore ends with a **Prerequisites** report — informational only, since a missing optional tool is not a broken setup:

| Tool | Needed by | Without it |
|---|---|---|
| `git` | `recent_activity`, `repo_state`, the commit guard | those return nothing useful; everything else still works |
| `gh` (authenticated) | the PR half of `/standup`, `/brain-harvest`, `/postmortem`, `/why`, `/pr-review` | PR lookups return nothing. **An installed but unauthenticated `gh` is the quiet case**, so setup.sh runs `gh auth status` rather than just checking the binary |
| `node` ≥ 18 | the companion plugins and skills offered at setup | those offers are skipped |
| Slack / Atlassian / calendar MCPs | the non-git sources in the evidence skills | that source is skipped |

**Every skill that reaches for one of these must say so when it is missing.** A silently absent source reads as "nothing happened there", which is the failure the whole evidence pattern exists to avoid. `tests/test_skill_contract.py` enforces it: a skill that calls an external tool without saying, in its own text or in the convention it points at, what happens when the tool is absent or unauthenticated fails the suite, as does a `setup.sh` that stops reporting these.

## Measuring the brain (blind replay)

To prove (or debug) the memory's value, replay a task the team already finished: check out the repo pinned to just before the real fix (single branch, no remote), give the same prompt to the same model twice — once with the workbench MCP/hooks disabled, once enabled — and score both against the shipped fix and your conventions (correctness, rules followed, tool calls, tokens, wall time). Run it blind (no session memory of the original work). This also audits the brain itself: a replay that contradicts a stored note means the note needs `brain_amend`.

## Worktrees

A linked worktree shares its history and its `.git` common dir with the main
checkout — it is a second *view* of one repo, not a second repo. Everything that
counts, names, or indexes repositories keys on `git rev-parse --git-common-dir`
(`repo_state.git_common_dir`) so that:

- `recent_activity` counts each commit once, reports the main checkout as the
  repo, and lists the folded worktrees and their branches under `worktrees` —
  scanning both trees used to double every commit.
- the code index keeps **one checkout per repository**, so a search cannot
  return whichever branch happened to be indexed last. An orphaned worktree
  (main checkout gone) is still indexed, since it is then the only view.
- `repo_state` flags `worktree: true` with `main_worktree`, and warns that other
  repo tooling may be describing the main checkout's branch rather than this
  one. It also reads `FETCH_HEAD` from the common dir — a worktree's `.git` is a
  file, so the old `.git/FETCH_HEAD` path silently never existed.

Regression tests live in `tests/test_worktree.py` and build a real worktree.

## Project conventions (when editing this repo)

- Python ≥3.10, stdlib only — do not add dependencies. `tomllib` is 3.11+, so it is imported through `util.load_toml()`, which raises a named reason on 3.10; callers must report that they could not read a file rather than reporting it as absent (`tests/test_portability.py` guards this).
- State lives in `.state/` (`index.sqlite`, `brain.sqlite`, `ledger.sqlite`, `crew.sqlite`, `crew/`); never commit it.
- The bench API (`bench_server.py`) has conventions its tests enforce: every list endpoint returns `{generated_at, source_updated_at, stale_after_s, counts, items, next_cursor}`; every `counts` key and value is a filter on the same endpoint that returns exactly that many rows; times are UTC epoch integers; responses carry an `ETag` that ignores `generated_at`; a store that does not exist answers `{"available": false, "reason"}`. Page scripts in `web/` and `web/bench/` reach the DOM through `textContent` only, and a test fails on any HTML sink.
- `doctor` scans with `scanners.SECRET_PATTERNS`; the redactor uses `scanners.REDACT_PATTERNS`. Both live in `agent_workbench/redaction.py`, which imports only `re` so the guard hook can load it, and `scanners` re-exports them. The redactor list adds broader shapes (authorization and cookie headers, URL credentials, GitHub and `sk-` keys, JWTs, `KEY=value`, password flags) that would turn placeholders in `.env.example` files into false critical findings. A new real-secret shape goes in `SECRET_PATTERNS` and reaches both. A named group `secret` masks only that part of the match.
- `agent_workbench/web/vendor/force-graph.min.js` is a pinned third-party build. Replacing it means updating the sha256 in `tests/test_graph.py`, `SOURCE.txt`, and `VENDOR_STYLE_HASHES` in `graph_server.py`, which lets CSP admit the two stylesheets the bundle injects; the test recomputes those from the bundle.
- Shell hooks in `harness/git-hooks/` are POSIX `sh`, not bash, and are matched with `grep -E` — write alternations as `a|b`, never `a\|b` (inside `-E` that is a literal pipe, which once silently disabled the whole vendor list).
- Index roots come from `AGENT_WORKBENCH_INDEX_ROOTS` (colon/comma-separated), else `.state/index-roots`, else `~/repo`; explicit `roots` args override all three. Doctor intentionally also scans the projects root, which defaults to the clone's parent directory.
- Smoke test after changes: pipe `initialize` + `tools/list` JSON-RPC lines into `run_mcp.py` and check the reply.

## Agent-set cues

`cue_set`, `queue_add` and `run_start` let an agent schedule its own headless runs; `cue_list`, `cue_cancel`, `queue_list`, `queue_cancel` and `run_report` manage and read them (CLI: `cue set`, `cue queue-add`, `cue start`, `cue cancel`, `cue queue-cancel`, `cue report`). Repeat `next_fire_local` back to the user. Runs start only through the dispatcher, under the caps in ARCHITECTURE.md section 11. A cue set from inside a cue run defaults to `source_trust: external` and waits for a human unless the run declares otherwise, and it is never more trusted than that run. A cue run must end with a `json` fence in the `harness/agents/cue-run.md` shape; a `done` claim the dispatcher cannot re-check leaves the item `done_unproven`, and nothing that depends on it starts. `cue-run.md` holds a schema, not an agent type, so setup.sh does not link it.
