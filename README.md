<p align="center">
  <img src="assets/logo.svg" alt="Agent Workbench logo" width="140">
</p>

<h1 align="center">Agent Workbench</h1>

<p align="center">
  <b>A local, dependency-free memory and context layer for AI coding agents<br>(Claude Code, Codex, Gemini CLI).</b>
</p>

<p align="center">
  <a href="https://chud-lori.github.io/agent-workbench/">Website</a> ·
  <a href="AGENTS.md">Agent guide</a> ·
  <a href="ARCHITECTURE.md">Architecture</a>
</p>

<p align="center">
  <img alt="Python ≥3.10, stdlib only" src="https://img.shields.io/badge/python-%E2%89%A53.10%20stdlib--only-3776AB?logo=python&logoColor=white">
  <img alt="MCP server" src="https://img.shields.io/badge/MCP-stdio%20server-6d28d9">
  <img alt="No LLM calls" src="https://img.shields.io/badge/LLM%20calls-none-2ea043">
</p>

Every agent session starts from zero: no memory of yesterday's decisions, no view across your repos, and no idea whether its own setup is broken. Agent Workbench puts three stores on the machine to fix that:

- **A persistent brain.** Durable notes (decisions, facts, gotchas, preferences, todos, references) in SQLite FTS5 with the porter tokenizer, in one file every harness on the machine reads. What Claude Code stores today, Codex recalls tomorrow.
- **A local code index.** One bm25 query across every indexed repo, with incremental refresh. No embeddings and no API calls, so the same query returns the same rows; your agent does the semantic reasoning on top.
- **Setup diagnostics.** Five local scans: MCP config files, assistant permission allowlists, secrets on disk, oversized state, and stale doc paths.

It is a single stdio MCP server plus CLI in stdlib-only Python (3.10 or newer, the sole requirement). It makes **no LLM calls and no network calls**: the package imports only the standard library. The one socket it opens is the opt-in `bench` command (and its `graph` alias), which serves a read-only console on loopback. Git is shelled out to; nothing else leaves the machine. See [ARCHITECTURE.md](ARCHITECTURE.md) for the full design.

## Quickstart

```bash
git clone https://github.com/chud-lori/agent-workbench.git
cd agent-workbench
./setup.sh
```

`setup.sh` detects your harnesses (Claude Code / Codex / Gemini CLI), registers the MCP server, installs the standing instructions in a marker-fenced block so re-runs refresh in place, wires the Claude Code hooks, links the skills and agent types, raises Claude Code's transcript retention off its 30-day default, offers optional third-party skills and plugins from upstream rather than vendoring them (skipping any already installed), shows the index roots and lets you add folders to them, and builds the code index, or refreshes new folders and changed files when one exists. It is idempotent, so re-run it anytime. `./uninstall.sh` reverses all of it but never touches `.state/`, so the brain and the index survive.

`./setup.sh --notify` also installs a job that shows a desktop notification when a reminder falls due: a launchd agent on macOS, or a systemd user timer on Linux (a crontab line where systemd is absent), running every 5 minutes. It is off unless you pass the flag, and `./uninstall.sh` (or `python3 harness/install_notify.py --remove`) removes it. Under cron, `notify-send` may need `DBUS_SESSION_BUS_ADDRESS` to reach your desktop.

`./setup.sh --crew` also installs the crew state hooks and wraps your status line (both in the hooks table below), so the session registry knows what each session is doing and when a usage limit resets. On a server it also installs the cue dispatcher loop under launchd or systemd, plus a dead-man check every 5 minutes. It is off unless you pass the flag; `./uninstall.sh` removes the hooks and puts your own status line back.

`./setup.sh --cues` installs the cue dispatcher for a laptop instead: an OS timer that runs one `cue tick` pass every 2 minutes, with no resident process. A cue is a stored trigger (a time, a cron line, an interval) plus a folder and a prompt; when it fires, the dispatcher starts your own `claude -p` there, headless, one run at a time. It takes over the reminder notifier. Runs start only once the unattended guard is installed; until then `cue tick` holds them and says so. Without either flag nothing is scheduled. `--max-budget-usd` caps spend on API-billed accounts only; on a subscription plan the dispatcher holds cues until the usage window resets instead.

`setup.sh` is a bash script that writes symlinks, so it targets a Unix shell. Manual per-harness steps are in [AGENTS.md → Harness setup](AGENTS.md).

## Configuration

Environment variables with defaults. Nothing is hardcoded to a particular machine layout except the state directory default, which is noted below:

| Env var | Default | Purpose |
|---|---|---|
| `AGENT_WORKBENCH_REPO_ROOT` | `~/repo` | Where your work repos live |
| `AGENT_WORKBENCH_INDEX_ROOTS` | repo root | Roots to index (colon/comma-separated) |
| `AGENT_WORKBENCH_PROJECTS_ROOT` | the directory holding the clone | Secondary root scanned by diagnostics and activity |
| `AGENT_WORKBENCH_STATE_DIR` | `.state/` inside the clone | SQLite state location (index, brain, session ledger). Moves with the clone |
| `AGENT_WORKBENCH_WORK_MCP_ROOT` | `work-mcp/` beside the clone | Optional connector sidecar (see below) |
| `AGENT_WORKBENCH_CLAUDE_HOME` / `_CODEX_HOME` | `~/.claude` / `~/.codex` | Harness config locations for diagnostics |

## MCP tools

43 tools. The reference below covers the general ones; the tool table in AGENTS.md lists every tool in the `TOOLS` table of `agent_workbench/mcp_server.py`, including the `ask_*`, `cue_*`, `queue_*` and `run_*` tools.

**Task start:**

- `brief_task` (CLI `brief`) - one call for a ticket key or feature phrase: code hits, doc hits, matching brain notes, pinned references, likely repos, and runnable repo commands. On a prod- or deploy-flavored query it also checks the likely repo against its origin baseline and warns on divergence. It warns when another session edited a file in its code hits within the last week (pass `session_id`, printed at session start, so your own edits are left out). Brain note lists longer than 5 come back as one-line summaries

**Brain (persistent cross-tool memory):**

- `brain_remember` (CLI `remember`) - store a durable note (`decision` / `fact` / `gotcha` / `preference` / `todo` / `note` / `reference`) with project and tags. Pass `supersedes=[ids]` to hide the notes it corrects; the result may carry `similar_notes`, which is the prompt to amend instead of stacking a near-duplicate. Convention (not enforced by the store): every note carries a source reference, such as a ticket key, a Slack thread, a doc name, or a SHA-pinned permalink. A `todo` can carry `due` (an ISO datetime, local unless it has an offset, or a date meaning 09:00 local), which makes it a reminder: once due it is shown on every prompt until resolved or snoozed. The workbench does not parse "Friday 3pm"; the assistant resolves the phrase to an absolute time and repeats it back to the user
- `brain_snooze` (CLI `snooze`) - move a reminder's due time; it stops showing until then and notifies again. Stored as UTC epoch seconds in the `note_due` side table and shown in local time
- `brain_recall` (CLI `recall`) - FTS search with porter stemming; recent notes when no query; `thread=<key>` digests one storyline chronologically; `since`/`until` bound by when a note was stored (`'yesterday'`, `'2026-07-15'`, `'7d'`). Resolved and superseded notes stay hidden unless asked for. More than 5 hits come back as one-line summaries (id, kind, project, title, created date); `ids=[...]` returns full bodies, and `summary_only` forces either shape
- `brain_rule_remember` / `brain_rules_in_force` (CLI `rule`, `rules`, `rule-context`, `rule-feedback`) - contextual rules: how to behave in a context, learned from a correction. Scoped to `repo:`/`workstream:`/`task:`/`audience:`/`channel:` keys and retrieved by scope match rather than text similarity, so a rule returns when its context returns even if the request shares no words with the correction. A rule applies when every key in its scope is active, which is how one context inherits another's rules. Overlapping rules of equal standing are reported as conflicts rather than silently resolved
- Note ids are monotonic and never reissued, because an id is a reference: SQLite frees the rowid of the highest row on delete, and a reused id would quietly rebind every `brain#42` citation and side-table row pointing at it
- Recall is counted. Each hit bumps that note's `recall_count` and `last_recalled_at`, and a rehearsed note wins a tie against an equally-matching note nobody has read. The counters are a read signal: they say which notes are doing work and which have been inert since the day they were written. Date-ordered listings are left alone, because a boost there would rewrite a timeline
- `brain_rule_remember` refuses a statement over 600 characters, or one holding tool-call markup (`<parameter`, `</statement>`, `</why>`), which is what a call with misquoted arguments leaves behind. CLI `rules-repair` finds rules stored that way and splits the swallowed `why`, `example`, `scope`, `trigger` and `source` back out; it prints the diff and writes only with `--apply`, so run `export` first
- `brain_rule_forget` (CLI `rule-forget`) - delete a rule and its scope and trigger index rows; rule ids are a separate sequence from note ids, so `brain_forget` never reaches a rule. A deleted rule's id is never reissued
- `brain_amend` (CLI `amend`) - correct a note in place: append a dated addendum, or replace the body
- `brain_promote` (CLI `promote`) - append a proven personal note to a shared, git-versioned markdown file, and stamp it so it promotes once
- `brain_resolve` / `brain_forget` (CLI `resolve` / `forget`) - mark done (kept, hidden from default recall) / delete. `brain_forget` deletes notes only and returns the deleted note's kind, project and title
- `brain_export` (CLI `export`) - dump all notes to markdown. The index is rebuildable; the brain is not, so this is the backup
- `brain_graph` (CLI `graph`) - how notes link through inline references (`gotcha#7`, `brain#42`) and supersedes chains. The MCP tool returns no note bodies: counts and sample ids of orphan notes and of references to ids that do not exist, and the ids and first lines of the most-cited notes. The CLI opens the Graph page of the bench (see [The bench](#the-bench))
- `brain_health` (CLI `brain-health`) - read-only hygiene checks over notes and rules, each returning a count, sample ids, a severity and its cost in ms. See [Brain health](#brain-health)

**Code index and docs:**

- `code_search` (CLI `code-search`) - bm25 keyword search across every indexed repo at once
- `refresh_code_index` / `rebuild_code_index` / `index_status` (CLI `refresh-index` / `index` / `index-status`) - incremental refresh (the one to run on a stale-index warning) / full rebuild (after changing index roots) / freshness report
- `codebase_overview` (CLI `overview`) - languages, package files, docs per repo
- `search_knowledge` (CLI `search`) - live search over agent docs (CLAUDE.md, AGENTS.md, SKILL.md, READMEs), read from disk at query time
- `find_service_context` (CLI `service`) - locate the repo and commands for a service name

**Repo and activity:**

- `repo_state` (CLI `repo-state`) - branch, ahead/behind `origin/main` or `origin/master`, dirty files, fetch staleness, and whether the path is a linked worktree. Run it before claiming how production behaves from local code
- `recent_activity` (CLI `activity`) - commits you made in a time window across every local repo; scans all branches, so unpushed work `gh` cannot see still shows up. Commits only, since the server has no network access: the `/standup` skill merges it with Slack, calendar, and PRs, because the brain stores durable facts, not an activity log. Returns per-repo counts by default; `repo=<name>` returns that repo's commits

**Diagnostics:**

- `doctor_report` (CLI `doctor`) - findings from five scans: MCP configs, permission allowlists, secrets on disk, oversized state, stale doc paths
- `mcp_health` / `work_sources_status` (CLI `mcp-check` / `work-sources`) - MCP config checks / connector sidecar health, with no secrets printed

Many CLI commands have no MCP twin, among them `cue` (the cue dispatcher; `ask` has the `ask_*` tools), `context` summarises one path, `recall-brief` returns the compact note lines the prompt hook injects, `reminders-brief` returns the lines for due reminders (`--session-start` for the short block), `notify-due` shows a desktop notification for each reminder that fell due since its last run (what `setup.sh --notify` schedules), and `mcp-server` is what the MCP registration runs.

## Hooks (Claude Code)

Standing instructions make an agent *likely* to use the brain. The hooks make most of the loop happen whether or not the model cooperates, because the harness runs them. `harness/install_hooks.py` wires them, recognises its own entries even if the clone moved, and upgrades in place rather than duplicating.

| Event | Script | Does |
|---|---|---|
| `SessionStart` | `session-start.sh` | Records the session's `session_id`, repo, branch and start time in `.state/ledger.sqlite`; a resume or compact updates the same row. Prints the session id, for `brief_task`, up to five recent brain notes (trimmed, with ids), and the first three overdue reminders from every project, each cut to 100 characters, with a count of the rest. Matcher `startup\|resume\|clear\|compact`, so the brain re-primes after a context compaction or clear; on `compact` or `clear` (the payload's `source`) it also re-shows the rules in force and restarts that session's record of rules shown. Then detaches a background job that refreshes the index and fast-forwards the clone with `git pull --ff-only`, but only when the working tree is clean |
| `UserPromptSubmit` | `prompt-recall.sh` | First injects every reminder that is due and not resolved, whatever the prompt says (one indexed query on `note_due_at`, at most 10 lines). Then FTS-matches the prompt and injects up to five one-line hits with ids; bodies stay pull-based via `brain_recall`. A hit must clear a relevance floor on its length- and brain-size-normalised bm25 score, so a generic prompt injects nothing, and a note already injected in the same session (keyed on `session_id`) is skipped unless it now matches more strongly. Then injects the rules whose scope matches the current repo and branch, plus global rules; trigger words are not used here. Each rule is injected once per session, its statement cut to 200 characters behind its `rule#id`, and the rules block stays within 1,200 characters, since Claude Code shows only a 2,000-character preview of hook output over 10,000 |
| `Stop` | `stop-memory-checkpoint.sh` | Blocks the stop once and tells the model to store anything durable from the turn. It cannot loop: the hook stays silent when the model is already continuing from its own previous block |
| `PreToolUse` (matcher `Agent`) + `SubagentStart` | `subagent-recall.sh` | Gives a subagent the note hits and rules `prompt-recall.sh` would give its spawn prompt, as `additionalContext` at its start. `SubagentStart` carries no prompt, so the `PreToolUse` half stashes it in `.state/spawn-prompts/` and the start claims the oldest one from the same session, preferring the same agent type. No session dedupe, so a note the parent already saw still reaches the subagent; capped at 2000 characters. The `PreToolUse` half prints nothing, so the `Agent` call is never rewritten or blocked |
| `SessionStart` + `PostModelSwitch` + `SubagentStart` | `session-start.sh`, `model-switch.sh`, `subagent-recall.sh` | Add the prompting guidance for the session's model from `harness/model-guidance/` (see its README). SessionStart prints it on `startup`, `compact` and `clear`, at most 900 characters. PostModelSwitch prints the new model's block once, and Claude Code sends it with the next request. A subagent gets at most 400 characters for the spawn's `model`, else its agent file's `model:`, else the parent's model. A model with no file gets nothing |
| `PostToolUse` (matcher `Edit\|Write\|MultiEdit\|NotebookEdit`) | `claim-edit.sh` | Records the edited file as claimed by this session in `.state/ledger.sqlite`. `brief_task` in another session warns when one of its code hits was claimed, and how long ago. Warn-only, since a session that exits leaves its claims behind; claims expire after a week |
| `UserPromptSubmit`, `PermissionRequest`, `PreToolUse`/`PostToolUse` (matcher `AskUserQuestion`), `Notification` (`idle_prompt`, `elicitation_dialog`, `elicitation_url_dialog`), `Stop`, `StopFailure`, `SessionEnd`; only with `setup.sh --crew` | `session-state.sh` | Records the session's state in the ledger: `working`, `at_prompt` (a permission prompt, a question or an MCP form), `idle`, `limit` (StopFailure `rate_limit`), `failed` (any other StopFailure) or `ended`. `PermissionRequest` is used instead of the `permission_prompt` notification because it fires at once; the notification waits about 6 s. Prints nothing |
| status line, only with `setup.sh --crew` | `statusline-usage.sh` | Wraps your status line command: records the payload's `rate_limits` windows in `usage_snapshots` (at most once a minute per session), then runs your command on the same input. Only subscription plans send `rate_limits`, and only after the first response |
| `PreToolUse` | `pretooluse-guard.sh` | Forces explicit human approval for Bash commands matching your regex patterns; the patterns file is per-machine and untracked, and a missing or empty file turns that half off. Also denies a `git commit` whose added lines fail a script-enforced Gate check (see below). Each deny and ask writes one row to `guard_events` in `.state/ledger.sqlite` (see Guard telemetry) |
| `ConfigChange` | `config-change.sh` | Records a `config:change` guard event, so a settings or hook edit mid-session shows up beside the guard decisions it may change |

The session hooks read their stdin through `harness/hooks/lib/hook-input.sh`, so each gets the same `session_id`. All of them are best-effort by design and always exit zero. A hook that can break session start is worse than a hook that occasionally does nothing. The reminder step sends its errors to `.state/hook-errors.log` instead of discarding them, so a broken reminder check is visible without blocking the prompt.

### Guard telemetry

`guard-report` (CLI, `--json`) and the `guard_report` MCP tool read it back: deny, ask, warn and log counts per rule for 24 hours and 7 days, with the last time and session each rule fired.

- **Rules** are namespaced: `pattern:<sha8>` for a guard pattern, labelled with the comment line above it in the patterns file; `gate:CR-02` for a Gate check; `config:change`; `unguarded:bare`.
- **Redaction.** `detail` is the tool name and the first 120 characters of the command, masked first by `redaction.redact`, the same redactor the bench uses (`REDACT_PATTERNS`: key and token shapes, authorization and cookie headers, URL credentials, secret-named `key=value` pairs, `--token`-style flags, `mysql -p`, `sshpass -p` and `curl -u user:pass`). The full command survives only as `cmd_sha256`, for grouping. Edit and Write contents are never stored.
- **Write path.** `harness/hooks/lib/guard_log.py` makes one insert with a 1-second timeout, after the decision is printed. A failed write appends one byte to `.state/guard-telemetry-gaps`, so parallel failures lose no count, and the report shows its size as telemetry gaps. The decision never waits on the write, and no shell redirect sits in its path: the guard opens `hook-errors.log` from Python and prints its decision even when the log, `.state` or the ledger cannot be written.
- **Fingerprints.** Each event carries `fp_live`, a hash of our hook entries in `settings.json`, every script under `harness/hooks/`, `check_diff.py` and the patterns file; a session that logs two values ran two versions of the guard. SessionStart records `fp_start`, a hash of the standing-instructions block in `CLAUDE.md`, `session-start.sh` and the workbench `HEAD`; the report lists sessions whose `fp_start` no longer matches, which should restart.
- **Unguarded.** A session that wrote guard events or file claims but never registered at SessionStart is reported as `unguarded:bare`: a `--bare` launch or a partial install.
- **Retention.** Events are kept 30 days. Each SessionStart rolls older ones into `guard_daily(day, rule, deny, ask, warn)`, which is kept a year.

## Commit attribution guard

Two plain git hooks in `harness/git-hooks/` keep commits attributed to the human who owns the repo, for any assistant rather than one vendor:

- `commit-msg` strips `Co-Authored-By:` and "Generated with" attribution lines (and robot-emoji trailers) from the message, and says what it removed
- `pre-commit` refuses a commit authored or committed under an assistant or bot identity, or with no email set

`setup.sh` copies them to `~/.config/agent-workbench/git-hooks/` and points `core.hooksPath` there, so the guard covers every repo and survives any branch checkout. They are copies on purpose: a hook symlinked into the tree it guards vanishes the moment you check out a branch that predates it, and git treats a missing hook as no hook, so it fails without a word. Re-run `setup.sh` after editing one. They chain to any repo-local hooks, keep real human co-authors, and leave prose that merely mentions these tools alone.

## Script-enforced Gate checks

`harness/gates/check_diff.py` decides the Gate rules from `/pr-review` that a pattern can decide cleanly, on the **added** lines of a diff only, so existing code never blocks:

- CR-02: private key headers, AWS key ids, GitHub tokens, Slack tokens. Findings name the kind of secret, never the value
- CR-09: a bare or `Exception` `except` whose body is only `pass` (Python), an empty `catch {}` or `.catch(() => {})` (JS, TS, Java, Kotlin, C#, Swift), `_ = err` or an empty `if err != nil {}` (Go)

Everything else in the Gate tier is labelled model-enforced in `rules.md`, with the reason. Run it on staged changes (`check_diff.py`), a range (`check_diff.py origin/main...HEAD`), or a PR (`gh pr diff 12 | check_diff.py -`). It exits 1 on a finding. Mark a known false positive with `gate-allow: CR-09` (or `CR-02`) in a comment on that line.

The PreToolUse guard runs it when the agent runs `git commit` (`-a` includes unstaged tracked changes) and denies the commit on a finding. It is agent-scoped on purpose, not a git hook: these are not conventions to force on every repo on the machine. A file staged in the same command as the commit (`git add x && git commit`) is not staged yet when the hook runs, so `/pr-review` runs the checker again on the full diff.

## Skills (Claude Code)

Seven skills under `harness/skills/` share one pattern: resolve named people, repos and tickets to exact keys, gather from every work source in parallel, verify threads before presenting, cite a surface for every line. The five evidence skills read that convention from one file, `harness/skills/fan-out-and-verify.md`. setup.sh symlinks the skills into `~/.claude/skills/` and copies the convention to `~/.config/agent-workbench/`.

- `/standup` - "what did I do yesterday?" from git, PRs, Slack, calendar, and brain notes, as paste-ready Done / Today / Blockers
- `/brain-harvest` - weekly backfill: scan merged PRs, resolved tickets, and Slack for durable knowledge the hooks missed, deduped against existing notes and approval-gated
- `/postmortem` - incident reconstruction: evidence timeline, blameless five-whys, action items with owners; proposes one root-cause gotcha for the brain
- `/why` - code archaeology: blame to commit to PR to ticket to Slack to brain, answering "why does this code exist" with a cited chain, and saying so plainly when no reason was recorded
- `/pr-review` - reviews a PR, branch, or diff against the project's recorded conventions plus six axes (comment noise, overengineering, security, efficiency, simplicity, maintainability), citing numbered rules and closing on a Gate/Justify/Lock verdict. Findings can be emitted as records and checked by a stdlib validator, so a claim that lacks its evidence fails before it reaches the author, as does one whose file or line does not exist in the checkout or sits outside the lines the change added. A repository's `THREAT-MODEL.md` decides which findings are out of scope, and each one dropped is said
- `/meeting-prep` - one-page brief for the next calendar event: what changed since last time, what you owe and are owed, likely topics
- `/voice` - drafts in your own voice and learns it from what you actually sent. Patterns are stored as audience-scoped contextual rules rather than a separate profile, so `brain_context audience:<name>` is the profile. Never stores raw message bodies or Slack ids

## Agent types (Claude Code)

Subagents get no hooks and none of the parent's context, so brain recall has to live in their own system prompt. They also run with a restricted toolset that holds no MCP tools, so they recall through Bash with the CLI launcher setup.sh installs at `~/.config/agent-workbench/bin/aw`. `harness/agents/` ships three types that do it, symlinked into `~/.claude/agents/`:

- `scout` - read-only investigator; recalls notes before searching the filesystem, cites `path:line` and `brain#id`
- `implementer` - implements against recorded decisions, gotchas, and preferences, matches surrounding style, verifies with the project's own checks, and never invokes its own reviewer
- `adversary` - loads known failure modes first, then reviews a diff for findings with a concrete failure scenario

Each type declares the shape of its return, and the parent validates it with `harness/agents/validate_return.py` before acting. A record that names no evidence (a `path:line`, a `brain#id`, a commit, or a command with what it printed) is rejected, and one bad record rejects the whole return rather than being quietly dropped. The standing instructions make this a boundary rule: an uncited claim does not cross from a subagent to its parent, or from one session to the next.

## Slash commands (Claude Code)

`harness/commands/` ships prompts you invoke by name, symlinked into `~/.claude/commands/`. A command is for behaviour that should be opt-in per turn, where a hook would fire on every turn in every project.

- `/say <prompt>` - answers, then speaks the answer aloud through macOS `say`, as a short spoken version written for the ear rather than the finished reply run through a markdown stripper

## CLI

Every MCP tool has a CLI equivalent for shells, cron jobs, and hooks:

```bash
python3 run_cli.py brief "TICKET-1234"
python3 run_cli.py remember "orders API paginates at 50, per TICKET-1234" --kind fact --project my-api
python3 run_cli.py recall "pagination"
python3 run_cli.py resolve 7          # mark a todo done (kept, hidden from default recall)
python3 run_cli.py remember "send the report" --kind todo --due 2026-12-12T15:00   # a reminder
python3 run_cli.py snooze 8 2026-12-13  # move it to 09:00 tomorrow
python3 run_cli.py export --out brain-backup.md
python3 run_cli.py bench              # read-only console over the brain on 127.0.0.1:8765
python3 run_cli.py brain-health       # daily hygiene checks; --weekly adds hook block sizes and doc paths
python3 run_cli.py stores             # where knowledge lives, who writes and reads it, live sizes
python3 run_cli.py index && python3 run_cli.py index-status
python3 run_cli.py code-search "rate limiter"
python3 run_cli.py repo-state my-api
python3 run_cli.py doctor --all
python3 run_cli.py mcp-server         # what the MCP registration runs
python3 run_cli.py cue add --cron "55 14 * * 1-5" --target ~/repo/my-api --profile review --prompt "review open PRs"
python3 run_cli.py cue list && python3 run_cli.py cue queue && python3 run_cli.py cue runs
python3 run_cli.py cue pause          # stop new starts now; --hard also stops running ones; cue resume undoes it
python3 run_cli.py cue os-diff        # the OS scheduler against what setup.sh installed; --apply restores it
```

## The bench

```bash
python3 run_cli.py bench                      # serves on 127.0.0.1:8765 and prints a link; opens nothing
python3 run_cli.py bench --open --port 9000   # open the default browser too
python3 run_cli.py bench --rotate-token       # issue a new token; earlier links stop working
python3 run_cli.py bench --allow-writes       # also allow resume, pause, cancel and answering asks
python3 run_cli.py graph                      # the same server, opened on the Graph page
python3 run_cli.py graph --export graph.html  # one self-contained file, no server
```

The bench is a console for the person running the agents, read-only unless started with `--allow-writes`. Its pages:

- **Brain**: search notes and read the results as a table (id, kind, project, first line, when stored, how often recalled, and a snippet around the match). Kind, project, tag, status and recall are filters, and each option shows how many rows it leads to. A note page shows the body, the notes it cites and the notes citing it, its supersedes chain in both directions, and a link to show it in the graph. The Rules tab lists each rule with its scope, how often it was shown to an agent and how often it was still corrected; Recall stats shows which notes agents actually use.
- **Brain health**: the store map and the health checks, with counts and sample note ids, once the workbench includes them; until then the page says so.
- **Graph**: link structure only. It opens on one note and its neighbours (`#/graph?focus=<id>&hops=2`, or the most cited note), cut on the server to the closest 100 notes so the page stays small; the whole brain loads only when you ask for it.
- **Overview**: "Needs you now", sorted by deadline: open asks, failed runs, runs that claim done without proof, cues at the chain limit or from an outside source, reminders that are due, and sessions waiting at a prompt. Below it, summary counts that link to their rows, a health strip (dispatcher, timer, dispatcher settings, guard telemetry) and the state of the stop switch.
- **Cues**: tabs for Upcoming, Queue, Runs, Recurring, Reminders and Upkeep. Each cue shows who created it and why, its trust, chain depth and last run; each queue item says in words why it is waiting; each run shows its result, proof verdict and the end of its output (ANSI stripped, at most 200 lines and 16 KB).
- **Crew**: each session's state, last activity, model, who started it, crew, claimed files and whether it needs a restart. The Guard tab lists deny, ask, warn and log counts per guard rule for 24 h and 7 d.
- **Asks**: On you, Others, Unconfirmed and Resolved, each row with its "If no answer by <time>: <default>" box. Until the asks feature is installed it shows the unattended guard's asks only.
- **Watches**: watches, their changes in the last 24 h, unreadable sources and the token metrics, once the watches feature is installed; until then the page says so.

Overview polls every 15 seconds and the other pages every 30, while the tab is visible; each page shows when it last updated, and that line turns amber and says why when the data is stale or the server stops answering. Times are shown in your local timezone, as a date and a relative time. Keys: `g` then a page letter (`o` `c` `r` `a` `w` `b` `h` `g`), `/` to search, `j`/`k` to move through rows, `Enter` to open, `Esc` to go back. A button switches between the system theme, light and dark.

In local mode the server binds loopback only and any other `--bind` is refused; server mode can add this node's tailnet address (see [Remote access over a tailnet](#remote-access-over-a-tailnet-server-mode-only)). It refuses any `Host` but `127.0.0.1:<port>`, `localhost:<port>` and the names passed with `--allowed-host`, answers GET and HEAD for reads, and opens every store with SQLite `mode=ro`. The token lives in `.state/bench-token`, readable only by you, so the link survives restarts. Opening `?token=` sets an `HttpOnly`, `SameSite=Strict` cookie and redirects to the same page without the token, so it never stays in the address bar or history. The cookie holds a session value that lives only as long as the server, not the token, so after a restart you open the token link again. Every text field the server returns passes through the redactor, which masks bearer headers, passwords in URLs, GitHub and `sk-` keys, JWTs, private key blocks and `.env`-style `KEY=value` secrets. Note text is rendered as text, never HTML, under a Content-Security-Policy with no inline script. The renderer is [force-graph](https://github.com/vasturiano/force-graph) 1.52.0 (MIT), vendored under `agent_workbench/web/vendor/` with its sha256 checked by a test, and it loads only on the Graph page.

**Writes.** The header button "Stop all self-started work" pauses every cue and stops running self-started work, the same as `cue pause --hard`. It works on a read-only bench, because stopping is the safe direction. Resume (which needs the word `resume` typed), pause, cancelling a cue or queue item and answering an ask need `--allow-writes`; without it they are refused with 403. Every write is a `POST` with a JSON body (a form body gets 415), the session cookie, an `Origin` matching the bench, and the `X-Bench-CSRF` token the page carries in a `<meta>` tag rather than a cookie, since a page on another loopback port could read a cookie. Each write calls the existing module function (`cues.pause`, `cues.resume`, `cues.kill`, `asks.answer`, or `unattended.answer_ask` for guard asks until the asks feature is installed). A guard ask is answered with Approve or Reject. Before the action runs, the bench appends a row to `bench_audit(at, actor, action, target, payload_redacted, result, remote)` in `.state/bench-audit.sqlite` (mode 0600), and fills in the result afterwards, so a crash still leaves the attempt; the bench never deletes from it. Every attempt is also a guard event with rule `bench:<action>`, so it shows in `guard-report` and the Guard tab. Asks and watches are shown with their approval hash dropped and any `*_json` field cut to a short, redacted summary. On a tailnet bind the remote gate refuses every `POST` except `/mcp`, so bench writes work on loopback only.

`--export` inlines the graph page, the renderer and every note into one file that opens offline. It runs the same redactor unless you pass `--no-redact`, and it prints a warning, because the file still holds the full text of the brain.

## Brain health

```bash
python3 run_cli.py brain-health                    # the daily checks
python3 run_cli.py brain-health --weekly --json    # every check, as JSON
python3 run_cli.py brain-health --check rule_corrupt --check note_size
python3 run_cli.py stores --json
```

The brain is opened with SQLite `mode=ro`, and so are the code index and the session ledger. Each run's counts and sample ids go to `brain_health_runs` in `.state/ledger.sqlite`, so a reader can draw trends.

| Check | Flags | Tier |
|---|---|---|
| `stale_30d` | notes neither written nor recalled in 30 days. Suppressed, with a reason, until the oldest recall stamp is 30 days old, since before that every note reads as stale | daily |
| `changed_7d` | notes created, or amended (`[AMENDED date]`), in the last 7 days | daily |
| `dangling_brain_ref` | `kind#id` references to ids that do not exist, or to resolved or superseded notes | daily |
| `dead_path_ref` | `dir/file.ext:line` references whose file is missing or shorter than the line. Relative paths resolve under the indexed repo named by the note's project; absolute ones are checked as they are. A bare file name is skipped, since it cannot be placed without guessing | daily |
| `not_indexed` | projects named by notes or ledger sessions that the code index does not hold | daily |
| `rule_near_dup` | rule pairs with token overlap of 0.6 or more, and notes that restate a rule | daily |
| `rule_corrupt` | `<parameter`, `</statement>` or `</why>` in a statement, or a statement over 600 chars with no why | daily |
| `rule_never_surfaced` / `rule_corrected` | never surfaced and older than 14 days / corrected twice or more | daily |
| `absolute_rule_without_why` | "never" or "always" with no why | daily |
| `note_size` / `standing_instructions_size` | notes over 8 KB / `harness/standing-instructions.md` over 60 lines | daily |
| `injected_block_size` | hook blocks over budget (SessionStart 2,500, recall 800 chars), and contexts where the rules brief leaves out an in-scope rule, past its 5-rule limit or its 1,200-char cap. Built in-process from a temporary copy of the brain, so measuring does not bump recall or surfacing counters | weekly |
| `doc_dead_paths` | the doctor's stale doc path scan | weekly |

`stores` lists every place the workbench keeps knowledge, grouped as brain, rules, harness and playbooks: what each answers, who writes and reads it, when, its path, size and item count.

## Asks

When an agent needs a human it files an ask instead of stalling at a prompt: the question, why a human must decide, a safe default, and a deadline.

```bash
python3 run_cli.py ask list --tab on_you      # waiting on you; each shows "If no answer by <time>: <default>"
python3 run_cli.py ask answer 12 "use release-2"   # needs an interactive terminal
python3 run_cli.py ask answer 13 --approve    # a guard ask: type 13 back to approve that exact action, once
```

- MCP `ask_file` needs `why_human` (authority, a missing fact, taste, something irreversible); without it the agent is told to decide itself. The default is `do_not_run`, `do_not_send`, `hold` or `proceed`. `proceed` needs `outward=false` and `external=false` stated, and is refused for anything that reads as reaching other people.
- A stored decision that may already answer the question comes back as `prior` and nothing is filed.
- At the deadline the default applies and the ask turns `unconfirmed`. A guard ask's session sees the answer or the default on its next prompt; an agent's ask is read with `ask_status`. An approved guard ask from a cue run resumes that run's session once, on the dispatcher's next pass after the run ends. A blocking ask filed from a cue run queues that task's continuation, one level deeper in its chain and one per run, which starts with the answer.
- Reminders ride on `notify-due`: at filing, +1 h, +4 h, daily at 09:00 and 30 min before the deadline, never 20:00 to 08:00.
- Over MCP, `ask_answer` is for the declared crew member the ask names, taken from the server's `AGENT_WORKBENCH_MEMBER`, or for relaying chat. A relayed chat answer stays `unconfirmed` until a human confirms it, and a member's answer is shown as `answered by member <name>`.
- How far a human-only answer holds: the only hard boundary is in unattended runs: the sandbox's `denyWrite` on `.state/` for Bash, and `Edit`/`Write` deny rules on the same folders for the file tools. In an interactive session any process of yours can write `.state/crew.sqlite`, so the terminal check, the typed-back id, the bench's in-memory secret and the guard's `ask answer` deny stop an agent's mistake, not a determined one; a pty passes the terminal check.

## Crew hosts (server mode only)

A lead and its members run as long-lived `claude --bg` sessions or tmux windows, declared in `.state/crew/members.json` (ARCHITECTURE.md section 12). Each member is launched with its profile's permission mode, tool lists and Bash sandbox, only once the unattended guard is ready. The `-p` only limits (`max_turns`, `max_budget_usd`) do not apply to a member. A lead needs a profile of your own with the workbench MCP server, which `doctor` checks.

- The members of one crew are one user's agents, so they are one trust domain. Inbox addressing stops accidental cross-delivery; it is not a boundary, and one member can read another's inbox through `crew deliver`. These checks stop accidents, not a determined member. The sandbox's `denyWrite` on `.state/` does hold: a member's shell cannot write `crew.sqlite`.
- Every wake from a cue run waits for a human as an ask, with the whole text shown, as a cue run's `run_start` does.

## Optional: connector sidecar

[work-mcp](https://github.com/chud-lori/work-mcp) is a companion project holding Slack and Google Workspace connector MCPs. Agent Workbench does not need it: `work_sources_status` simply reports whether it is present and healthy. The separation is deliberate, so connector credentials never live in (or flow through) this project.

## Design notes

- **Lexical, not RAG.** Retrieval is SQLite FTS5 plus bm25: exact, explainable, zero-dependency, and reproducible. A miss is a query problem you can see rather than a distance threshold you cannot. Query expansion and synthesis are the LLM's job, and brain notes carry source breadcrumbs the agent can follow into Jira, Slack, or GitHub via their own MCPs.
- **Worktree-aware.** Repos are identified by their shared git dir, so a linked worktree folds into its main checkout: commits are counted once, the index keeps one checkout per repository, and `repo_state` tells an agent when it is standing in a worktree.
- **State is local and mostly disposable.** Everything lives in `.state/` (gitignored). `index.sqlite` is rebuildable at any time; `brain.sqlite` is the only thing worth backing up, which is what `brain_export` is for.
- **The brain is personal, playbooks are shared.** Notes stay in your state directory; teams share through git-versioned markdown via `brain_promote`. Evidence and one-off details stay personal.
- **Instruction-based vs hook-enforced.** Standing instructions make agents *likely* to use the brain; the SessionStart hook makes recall *guaranteed*. Use both.

## Design direction

`DESIGN.md` holds the sourced design direction for the website in `docs/`: identity, palette, typography, the liveliness dials, and the open questions the repo has not answered. Any change to `docs/index.html` should be checked against it, and user-facing doc changes land in both this README and the site.

## License

Currently unlicensed (all rights reserved). Open an issue if you want to use it and this matters to you.

## Remote access over a tailnet (server mode only)

```bash
python3 run_cli.py bench --bind "$(tailscale ip -4)" --allowed-host server.example.ts.net
claude mcp add --transport http workbench-server http://server.example.ts.net:8765/mcp   # on the other machine
python3 run_cli.py remote inbox           # messages from tailnet peers, held
python3 run_cli.py remote release 3       # marks it released; nothing delivers it yet. Or: remote drop 3
python3 run_cli.py remote audit           # one row per request
```

With `"mode": "server"` in `.state/crew/dispatcher.json`, `bench --bind` accepts exactly the address `tailscale ip -4` reports, and nothing else: `0.0.0.0` and `::` are refused in every mode, and in local mode any non-loopback bind reports "server mode only". On that bind every request passes a gate first:

- The peer must be in the tailnet range (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`), must not be this node, and must resolve through `tailscale whois --json` (cached 60 s) to a user or to tags. A client that sends a `Tailscale-User-*` header is refused; identity comes from whois only.
- Requests are rate-limited per principal (120 a minute), counted before any other check. `Host` must be an allowed host other than `localhost`, and `Origin`, when sent, must match one (403 otherwise). `/mcp` takes `Content-Type: application/json` only (415 otherwise) and bodies up to 16 KB, and a connection idle or slow for 30 s is dropped (a body that stalls gets 408).
- Every request writes one `remote_audit` row in `crew.sqlite`: peer IP, node, login, tags, method, path without the query, tool, a sha256 of the arguments (never the text) and the decision. Rows are kept 30 days. The one exception is a rate-limited principal: its first 429 is written, the rest are counted, and its next admitted request first writes one `rate_limited: N suppressed` row.

`POST /mcp` speaks MCP Streamable HTTP with single JSON responses. A peer gets the read-only `crew_status` and `crew_result` by default. `.state/remote-allow.txt`, which must be yours and mode 0600, grants more, one `principal tool[,tool] [target-glob]` per line, where the principal is a login or a tag; a grant's glob replaces the default `*`, so `tag:ci crew_result web-*` narrows what that node reads. The only other tool is `remote_send`, which stores the text in `remote_inbox` as held: nothing reaches a session. `remote release` only marks a message released; nothing delivers a released message to a session yet. Releasing, dropping, answering asks and resuming are host CLI commands and are never exposed on `/mcp`; a file naming a tool that is not a remote tool is refused whole.

Identity rests on the source address, so server mode needs tailscaled running with its netfilter rules on, and no other network on that host using `100.64.0.0/10`; otherwise a host on that network could pose as a tailnet peer.

Run the bench and the dispatcher as a different OS user from the agents on that server. Otherwise an agent's Bash can read `.state/bench-token` and `remote-allow.txt` and reach the port from the node itself.
