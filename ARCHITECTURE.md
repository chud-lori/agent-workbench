# Architecture

How Agent Workbench is put together and why. For usage, see `README.md`; for agent
behavior rules, see `AGENTS.md`.

## 1. Purpose & design principles

Agent Workbench gives coding harnesses (Claude Code, Codex, Gemini CLI) three local
capabilities: a searchable code/product index, a persistent cross-tool memory
("brain"), and setup diagnostics.

- **Dependency-free stdlib Python** (≥3.10). No pip installs, no virtualenv. Everything
  runs from a clone via `run_mcp.py` / `run_cli.py`.
- **Deterministic retrieval, no LLM calls.** The workbench never talks to a model API.
  The harness LLM is the reasoning layer; the workbench returns the same output for the
  same input and state, every time.
- **Local-first state.** All persistent state is SQLite under `.state/`:
  `index.sqlite`, `brain.sqlite`, `ledger.sqlite` for in-flight session rows, and
  `crew.sqlite` for cues, their queue and run history.
  Nothing leaves the machine; backup is `brain_export` to markdown.
- **No credentials.** Connector secrets (Slack tokens, Google OAuth, Atlassian auth)
  live in their own sidecar MCPs (the work-mcp repo). The workbench only *reports*
  connector health (`work_sources_status`) — it detects whether a token file exists but
  never reads or stores secret values, and its `doctor_report` actively hunts for
  secrets that leaked into configs and docs.

## 2. Component map

```
 Claude Code        Codex          Gemini CLI            shell / hooks
      \               |               /                        |
       \              |              /                         |
        +--------- stdio (JSON-RPC lines) --------+     run_cli.py -> cli.py
        |                                         |     (argparse subcommands)
        |   run_mcp.py -> mcp_server.py           |            |
        |   (hand-rolled JSON-RPC loop,           |            |
        |    tools/list + tools/call)             |            |
        +--------------------+--------------------+            |
                             |                                 |
                             v                                 v
        +---------------------------------------------------------------+
        |                      domain modules                           |
        |  brain.py        persistent notes (FTS5, porter) + recall tally|
        |  rules.py        contextual rules, matched by scope not text   |
        |  code_index.py   repo index build/refresh/search (FTS5)       |
        |  activity.py     git evidence per window, all local repos     |
        |  repo_state.py   branch/baseline/worktree identity (git)      |
        |  knowledge.py    doc search, brief_task, brain health, stores |
        |  graph.py        note links from inline refs (read-only)      |
        |  graph_server.py graph HTML export, shared page assets        |
        |  bench_server.py loopback operator console (web/, web/bench/)|
        |  cues.py         cue dispatcher: queue, runs, upkeep, kill switch|
        |  scanners.py     doctor: secrets/MCP/permissions/stale docs   |
        |  work_sources.py sidecar connector health (no secrets)        |
        |            (config.py = paths/env, util.py = fs/proc)         |
        +-------------------------------+-------------------------------+
                                        |
              +-------------------------+---------------------------+
              v                                                     v
   .state/index.sqlite   .state/brain.sqlite          scanned filesystem
   (code index, FTS5)    (notes + rules; one      )   the repo root, the
                         (file, several tables    )   clone's parent, the
                                                      harness config dirs,
                                                      work-mcp checkout
```

Both entry points call the same module functions with the same `WorkbenchConfig`; the
MCP server and CLI are thin transports, not separate implementations.

## 3. Data & retrieval

**This is lexical search, not embeddings/RAG.** There is no vector store and no
semantic similarity. The division of labor: the harness LLM does query expansion
(synonyms, ticket keys, alternate phrasings — just issue another cheap query), the
workbench does exact-ish term matching with bm25 ranking. Brain notes are required (by
standing instruction) to carry source references — Jira keys, Slack channel + date,
doc names, file paths — which the LLM follows up via the *other* MCP servers
(Atlassian, Slack, Google Workspace). The workbench stores breadcrumbs; the sidecars
dereference them.

### Code index (`code_index.py` → `.state/index.sqlite`)

| Aspect | Implementation |
|---|---|
| Storage | `repos` table + `documents` FTS5 virtual table (default unicode tokenizer) |
| Roots | `config.index_roots`, default `~/repo`; env-overridable; explicit `roots` arg wins |
| Repo discovery | one level: each root is a repo if it holds a marker (`.git`, `README.md`, `pyproject.toml`, `package.json`, `go.mod`), else its immediate children are checked |
| What's indexed | code suffixes (`.py .js .ts .go .java …`), `.md`, agent docs, package files; ≤256 KB per file, ≤5 dirs deep, vendor/build dirs skipped |
| Query | terms extracted by regex, quoted, joined with `AND`, ranked by `bm25(documents)`; falls back to `LIKE` substring scan on FTS errors |
| Rebuild | `rebuild_index` — wipe and re-insert everything |
| Refresh | `refresh_index` — incremental: per-file fingerprint of sha256 + mtime + size; unchanged files skipped, vanished files deleted |
| Freshness | `index_status` reports age; searches attach a warning when the index is >24 h old |

Per-repo metadata (dominant language by suffix count, present package files) feeds
`codebase_overview`.

### Brain (`brain.py` → `.state/brain.sqlite`)

| Aspect | Implementation |
|---|---|
| Storage | `notes` FTS5 table, `tokenize='porter'` (stemming: "resumed" matches "resume"), plus three plain tables beside it: `note_stats`, `note_seq`, and the rule tables below |
| Note shape | content, kind (`decision fact gotcha preference todo note`), project, tags, `created_at`, `resolved_at` |
| Query | terms joined with `OR` (recall-oriented, unlike the index's `AND`), ranked by `bm25(notes)`; no query = most recent first |
| Lifecycle | `resolve` stamps `resolved_at`; resolved notes are hidden from default recall (`include_resolved=true` shows them); `forget` deletes; identical content+project is deduped on insert |
| Identity | ids are allocated from a `note_seq` high-water mark and never reissued. SQLite frees the rowid of the highest row on delete, and a note id is a reference — cited by hand as `brain#42` and used as the key of every side table — so a reused id would silently rebind them. The mark seeds from the current maximum, so an existing brain adopts it with no migration |
| Recall tally | `note_stats(note_id, recall_count, last_recalled_at)`. Every hit increments it, including hits from a thread digest and from the prompt hook. A rehearsed note gets a capped boost off its `bm25` score, so it wins a tie against an equally-matching note nobody has opened. Date-ordered recall is deliberately not boosted: that ordering exists to preserve a timeline. The write swallows sqlite errors on purpose — a locked database must cost a count, not the lookup |
| Deletion | `forget` clears every table in `brain.NOTE_KEYED_TABLES`, not a hand-written list per caller. A test reads `sqlite_master` and fails if a table carries a `note_id` column without being registered |
| Migration | `_connect` detects a pre-porter or pre-`resolved_at` schema and rebuilds the table **preserving rowids**, so note ids stay stable across upgrades |
| Backup | `export` dumps everything (including resolved) to markdown, grouped by project |

### Brain graph (`graph.py`, `graph_server.py`, `web/`; reads `.state/brain.sqlite`)

| Aspect | Implementation |
|---|---|
| Edges | no link table exists, so `graph.build(conn)` derives them: `REF_PATTERN` matches `brain#<id>` or `<kind>#<id>` in note text, and an edge is kept when the id is a different note that passes the filters. Duplicate references in one note collapse to one edge. `superseded_by` adds a supersedes edge when both notes are shown |
| Dangling | a reference to an id missing from the brain is counted and listed, never drawn. A reference to a note that exists but is filtered out (resolved, superseded, another project) is neither |
| Read-only | `connect_readonly` opens the brain as a `file:` URI with `mode=ro`; `brain._connect` is not used because it runs DDL |
| MCP | `brain_graph` returns `build()` stats only (orphans with sample ids, dangling references, most cited). It never starts a server |
| Server | served by the bench (below) as its Graph page. `/api/graph` builds the whole graph, redacts every body and re-cuts each title from the redacted text, then `graph.neighbourhood` keeps the focus note and its neighbours, nearest and most cited first, up to 100 notes and 300 edges, which keeps the payload under 50 KB. With no `focus` it picks the most cited note; `all=1` returns everything |
| Page | `web/index.html`, `app.js` and `app.css`, no build step. The bench sets `index.html`'s body into its Graph section, loads the renderer and `app.js` on the first visit, and passes it a `refocus` hook so "Focus" and "Hops" refetch a server cut instead of filtering loaded notes. Note text reaches the DOM through `textContent` only. CSP is `default-src 'none'` with `script-src 'self'`; `style-src` adds the sha256 of the empty string and of the two stylesheets the renderer injects at load, instead of `'unsafe-inline'` |
| Export | `--export` inlines the page, the renderer and the full graph with bodies, redacted unless `--no-redact`. The JSON sits in a `type="application/json"` script with `<`, `>`, `&`, U+2028 and U+2029 escaped, and a `<meta>` CSP admits the two inline scripts by hash |
| Renderer | force-graph 1.52.0 (MIT), vendored with its licence; `tests/test_graph.py` pins its sha256 |

### The bench (`bench_server.py`, `web/bench.html`, `web/bench/`; reads `.state/`)

| Aspect | Implementation |
|---|---|
| Bind | `check_bind` accepts loopback addresses only (`127.0.0.0/8`, `::1`, `localhost`); anything else is refused with "server mode only". `Host` must be `<bound address>:<port>`, `localhost:<port>`, or a name passed with `--allowed-host` |
| Token | `.state/bench-token`, created `0600` on first run and re-tightened if loosened; `--rotate-token` replaces it. A request carrying `?token=` is checked with `hmac.compare_digest`, answered with a 302 to the same path without the token, and given a `bench_<port>` cookie (`HttpOnly; SameSite=Strict; Path=/`, 30 days). The cookie holds a random session value the server creates at start and keeps in memory, never the token, because cookies ignore the port and any other server on loopback receives them; a restart invalidates it, and the token link issues a fresh one. Every other request needs that cookie. A path containing `\` is refused with 400, since browsers read it as `/` in the redirect Request logging is off because the first request line carries the token |
| Methods | GET and HEAD only; anything else is 405 |
| Routes | a static allowlist (`STATIC`), the shell at `/`, `ROUTES` for list and graph endpoints, and `/api/notes/<int>` |
| API | list endpoints share one envelope, `{generated_at, source_updated_at, stale_after_s, counts, items, next_cursor}`. `counts` are facet counts: each facet is counted under every filter except its own, so picking any counted value returns exactly that many rows (`tests/test_bench.py` walks them all). `ETag` is a hash of the payload without `generated_at`, so a poll that finds nothing new is a 304. A store that is absent answers `{"available": false, "reason"}` |
| Notes | `/api/notes` filters by `q` (the brain's FTS query, ranked by `bm25`), `kind`, `project`, `tag`, `status` (`open` by default, `resolved`, `superseded`, `all`) and `recalled`, sorts by `relevance`, `newest` or `recalled`, and pages with an offset cursor. Bodies are read for the returned page only; the snippet is cut in Python from the redacted body, because SQLite's `snippet()` cuts at token boundaries and could split a secret so the redactor no longer recognises it. `/api/notes/<id>` adds cites, cited-by, the supersedes chain both ways and references to ids that do not exist |
| Rules | `/api/rules` reads the `rules` table: statement, scope keys, surfaced and corrected counts, and status (`active` by default, `retired`, `all`) |
| Brain health | `/api/health/checks` and `/api/health/stores` import `knowledge.brain_health` and `knowledge.stores` lazily, so the bench runs on a workbench without them and reports `brain health not installed` |
| Redaction | `scanners.redact` runs on every string of every JSON response, and on bodies before titles and snippets are cut. It reads `scanners.REDACT_PATTERNS`, defined in `redaction.py` and shared with the guard's event log: the `SECRET_PATTERNS` list `doctor` scans with, plus broader shapes that would make `doctor` flag placeholders such as `API_KEY=xyz` in a `.env.example`. Masking too much in the bench is harmless; a false critical in `doctor` is not |
| Page | `web/bench.html` plus ES modules in `web/bench/` (a hash router in `main.js`, one module per page), no build step and no library beyond the vendored renderer, which loads only on the Graph page. Pages poll every 30 s while the tab is visible, with `If-None-Match`, and the "updated" line turns amber with a reason when data is older than `stale_after_s` or a fetch fails |

### Session ledger (`ledger.py` → `.state/ledger.sqlite`)

| Aspect | Implementation |
|---|---|
| Storage | `sessions(session_id primary key, repo, branch, started_at, ...registry columns)` in its own file, not the brain: a session row lives for hours, a note is meant to last |
| Writer | `session-start.sh` calls `session-register <session_id> --cwd "$PWD"`. `repo` is `git rev-parse --show-toplevel` and `branch` the current branch, both null outside a repo |
| Resume / compact | an upsert on `session_id`: repo and branch are refreshed, `started_at` keeps the first registration, so a resumed or compacted session stays one row |
| Claims | `claims(session_id, path, claimed_at)`, keyed on both. `claim-edit.sh` (PostToolUse on Edit, Write, MultiEdit, NotebookEdit) upserts the edited file's realpath, so a re-edit refreshes `claimed_at` |
| Reader | `brief_task` only: a code hit whose file another session claimed within `CLAIM_TTL_SECONDS` (a week) adds a `warnings` line with the owner's short id and the claim's age. The caller's `session_id`, printed by `session-start.sh`, excludes its own claims. Warn-only, because a session that exits never releases its claims |
| Expiry | each claim write deletes claims older than the TTL, and the reader ignores them |
| Registry columns | added in place by `_open_sessions`, guarded by `pragma table_info` under a write lock, and the ledger switches to WAL. The switch waits at most 1 s for readers to leave; if one stays, the write goes ahead in the current journal mode and the next write tries again. Crew placement `crew`, `role`, `host_kind`, `pid`; `model`, `effort`, `permission_mode`; `account` (the `CLAUDE_CONFIG_DIR` folder name, else `default`); provenance `started_by` (null means a human), `run_id`, `transcript_path`; `workbench_sha` and `fp_start` (written by the guard work, not here); `state`, `state_detail`, `state_at`, `last_pass_at`, `limit_until`; `ended_at`, `end_reason`; `mode` (`unattended` when `AGENT_WORKBENCH_UNATTENDED=1`, else `interactive`) and `guard_stale` |
| Registration | `session-start.sh` pipes its payload to `session-register --stdin --pid $PPID`. The pid is the first ancestor of the hook that is not a shell. `startup`, `resume`, `clear` and `fork` set state `registered`; `compact` happens mid-turn and leaves the state alone. A start without `model` keeps the model already recorded. A new session with the pid of an older open row ends that row as `superseded`, since `/clear` starts a new id in the same process and a default install has no SessionEnd hook. `AGENT_WORKBENCH_STARTED_BY`, `_RUN_ID`, `_CREW`, `_ROLE`, `_HOST_KIND` come from the launch environment; `host_kind` falls back to `tmux` when `$TMUX` is set |
| State | `session-state.sh` (crew hooks only) pipes each payload to `session-event`, which `ledger._transition` maps: UserPromptSubmit `working`; PermissionRequest `at_prompt` (`permission: <tool>`); PreToolUse AskUserQuestion `at_prompt` (`question`) and PostToolUse back to `working`; Notification `elicitation_dialog`/`elicitation_url_dialog` `at_prompt`, `idle_prompt` `idle`; Stop `idle` and `last_pass_at`; StopFailure `rate_limit` `limit`, any other error `failed`; SessionEnd `ended` with its `reason`. An ended row changes again only on a new SessionStart. The memory checkpoint blocks the first Stop of a turn, so the row reads `idle` during that extra pass. Every change is a `session_events(session_id, at, event, detail)` row |
| Usage | `statusline-usage.sh` sends a status line payload that holds `rate_limits` to `usage-record`, which upserts each window into `usage_latest(account, window, ...)` on every call and keeps one `usage_snapshots(at, session_id, account, window, used_percentage, resets_at)` row per window at most once a minute per session. A reading that reaches 100% or moves a `resets_at` is never throttled. A window at 100% or more with a future `resets_at` sets the session's `limit_until`. On StopFailure `rate_limit`, `limit_until` is the future reset of the account's fullest window in `usage_latest`, else `LIMIT_RETRY_SECONDS` (15 min) ahead, since that payload carries no reset time |
| Reaper | every registry write: a row whose pid is gone becomes `ended` with `end_reason` `lost`; a row with no pid and no activity for 7 days (from before the registry columns) becomes `ended` / `stale`, dated at its last activity so it is collected at once; a launcher-started row (`started_by` set) still `registered` after `START_TIMEOUT_S` (60 s) with no transcript write since becomes `stuck`. A launcher that sees a sign-in or trust prompt on screen calls `mark_stuck`. Ended rows, events and snapshots older than 7 days are deleted |
| Readers | `session_states(config, start_timeout_s, include_ended)` and `limit_until(config, account)`, both `mode=ro` and safe on a ledger that predates the columns. `session_states` applies the reaper's rules at read time without writing, adds `alive` and `transcript_at`, and leaves ended rows out unless `include_ended`. It returns nothing on a ledger with no `sessions` table. CLI `crew status`, MCP `crew_status` |
| Not the brain | no status, owner assignment or history: a claim is a lock with an expiry. Anything worth keeping is stored with `brain_remember` |
| Guard events | `guard_events` (indexed on `(rule, ts)`, `session_id`, `run_id`), `guard_daily` and `session_fingerprints`, written only by `harness/hooks/lib/guard_log.py`. The guard imports it after printing its decision, so a failed write counts a gap and never changes the decision. `run_id`, `cue_id` and `chain_id` come from the run's launch environment (`AGENT_WORKBENCH_RUN_ID`, `_CUE_ID`, `_CHAIN_ID`) and are null in a session no launcher started |
| Guard report | `guards.guard_report` opens the ledger read-only and loads `guard_log.py` by path, so its fingerprints and pattern ids are computed by the same code the hooks run. Unguarded sessions are derived at read time, not stored, so one deny or ask stays one row |
| Unattended launch | `unattended.launch_argv(profile, prompt, model=, session_id=)` builds `claude -p <prompt> --output-format json --session-id --max-turns --max-budget-usd --permission-mode dontAsk --permission-prompts none --setting-sources user --strict-mcp-config --settings <sandbox> --append-system-prompt <unattended guidance> --allowedTools ...`. The sandbox settings turn Bash sandboxing on with `failIfUnavailable`, no unsandboxed retry and no auto-allow, so the allowlist stays the boundary. A profile asking for `--bare` or any mode but `dontAsk` raises `ValueError`, as does a profile list item that starts with `-`, a one-shot allow rule holding `*`, `(`, `)` or `,`, and a prompt that would parse as a flag or a subcommand. The finished argv is checked again: no element may start with a refused prefix (`--bare`, `--dangerously-skip-permissions`, `--allow-dangerously-`, `--safe-mode`, `--restricted`, `--plugin-`, `--setting-sources=`, `--permission-mode=`), and `--permission-mode dontAsk` and `--setting-sources user` each appear once. The sandbox also denies writes to the clone and the state dir. `launch_env` sets `AGENT_WORKBENCH_UNATTENDED=1`, `_RUN_ID`, `_CUE_ID`, `_CHAIN_ID`, `_STARTED_BY=cue` and strips `CLAUDE_CODE_SIMPLE` and `CLAUDE_CODE_SAFE_MODE`, either of which turns hooks off. It records `claude --version` as `AGENT_WORKBENCH_ENGINE`, and refuses a `CLAUDE_CONFIG_DIR` other than the Claude home `guard_ready` checked. Writing the run row before launch is the dispatcher's job |
| Profiles | human-written JSON in `harness/profiles/` (or `<state>/profiles/`), since `tomllib` needs Python 3.11 and the floor is 3.10. Unknown keys are refused. `external` is read-only (`--tools Glob,Grep,Read`, write, shell, posting and MCP tools disallowed); `WebFetch` is allowed only as `WebFetch(domain:<host>)` |
| Unattended guard | in a run with `AGENT_WORKBENCH_UNATTENDED=1`, `pretooluse-guard.sh` adds the destructive set (`rm -rf` or `find -delete` outside cwd, force push, `reset --hard`, `--no-verify` or `core.hooksPath`, `DROP TABLE`, `kubectl delete`, `terraform destroy`, a command word held in a variable or produced by `$(...)`, backticks or `<(...)`/`>(...)`, and git config set through `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`/`KEY_*`/`VALUE_*`, `GIT_CONFIG_GLOBAL`/`SYSTEM`, `--config-env` or `-c include.path`), turns its ask into a deny, and fails closed: an exception, a 7 s alarm (a `BaseException`, so no `OSError` handler swallows it), a commit gate that hangs past 5 s or exits with an error (rule `gate:error`; a repo with no commit yet is diffed against the empty tree), or a Python that never ran all print a deny. The fail-closed deny is a fixed message that files no ask, since filing waits on the stores that may be why the guard failed. Once the decision is printed, stdout points at `/dev/null` and the event record gets what is left of 8.5 s, so a locked ledger cannot hold the hook past Claude Code's 10 s timeout. Destructive commands are matched on parsed words: grouping, `if`/`then`, `function`, `sh -c`, `eval`, `find -exec`, `git -c alias.*`, quoting and wrappers (`env` including `-S`, `sudo`, `command`, `nice`, `timeout`, `nohup`, `xargs`, whose stdin arguments count as unknown paths) are seen through, GNU and git option abbreviations count, SQL comments are dropped and path roots folded. The destructive set is a best-effort denylist, not the boundary: the controls an unattended run rests on are the sandbox's `denyWrite` and profiles that grant no Bash by default. `permission-request.sh` turns any other permission prompt into a deny. Each such deny files an ask and says so in its reason; the third deny in a run adds `continue: false`, and `run_denials` lets the dispatcher end the run itself. An approved command runs once. When a human approves a guard ask from the bench or the CLI and its cue run has ended, the dispatcher pass queues one resume of that run's session (`when_json {"ask": id, "resume": session_id}`; `wake_queue_id` marks the ask queued, so a second pass queues nothing). The resume starts like any item, under pause, caps, budget and the target lock, and `_start` launches the argv and env `approved_resume` returns, which carry `AGENT_WORKBENCH_APPROVED_SHA256`. Only a Bash guard ask resumes, and not one whose command holds `*`, `(`, `)` or `,` (its approval is recorded but queues nothing). A cue run's `AGENT_WORKBENCH_ENGINE` is the version of the claude it launches, so the approval binds to that engine. `approved_resume` checks `guard_ready` and `preflight`, refuses an engine whose `--version` cannot be read (as `guard_ready` does), compares the approval against the engine and profile version it is about to launch (not the caller's copy of the action), launches the probed binary by its absolute path, builds the launch, then spends the approval in `asks.approval` (one conditional update on `consumed_at`; the dedupe key was freed when it was answered), and the guard denies a second use of the approved sha in that run, since the `Bash(<command>)` allow entry lasts the whole resumed session |
| Asks | `unattended.file_ask(question, why_human, default_action, approval_hash, ...)` files into the `asks` table in `crew.sqlite` (see [Asks](#asks-askspy--statecrewsqlite)), deduped on (run, rule, cmd_sha256) while open. Only a Bash action is stored, and one over 4,000 characters is not filed; `crew.sqlite` and its WAL files are 0600. `approval_hash` is sha256 over canonical JSON of the action, with the profile's content hash and the engine version included. An approval comes from the bench or an interactive terminal, and `verify_approval` passes an approval once: a used one, or one whose action changed, files a new ask |
| Crew guards | `crew-guard.sh` (PreToolUse on edits and reads): unattended, an edit inside the workbench clone or its state dir is denied, matched by file identity so another spelling of the path on a case-insensitive disk still counts (preflight uses the same check); in a crew, an edit on a file another live member claimed in the last 30 min is denied; unattended, Read, Grep and Glob over `2 * READ_RATE_N` a minute are denied. Both pretooluse hooks warn on a broad filesystem scan in a crew or unattended session and deny the next one |
| Self-update | `session-start.sh` runs `self-update`, which skips the pull while a `mode='unattended'` session is live and logs every pull as `config:change`. A pull that moves HEAD marks live crew sessions `guard_stale` unless the last hook probe saw hooks reload mid-session; the next non-compact start clears it |
| Readiness | `guard_ready` needs the guard hooks installed, user settings that parse without `disableAllHooks`, and a `doctor --probe-hooks` result showing the hooks fired under `claude -p`, recorded for the same binary (resolved path) and version the run will launch: `guard_ready(config, claude=)`, else `$AGENT_WORKBENCH_CLAUDE_BIN`, else `claude` on `PATH`. `preflight(target)` refuses a target that holds or sits inside the clone or the state dir, and a project whose settings or `.mcp.json` would run commands or widen permissions until `unattended-preflight DIR --approve` records their hash |

### Contextual rules (`rules.py` → same `.state/brain.sqlite`)

A note records *what is true*; a rule records *how to behave here*. They are not interchangeable, because the same situation needs different behaviour in different contexts.

| Aspect | Implementation |
|---|---|
| Storage | plain `rules` table, not the FTS one: a rule is found by **scope match, not text similarity**. That is the point — a correction stored while preparing a test handoff must come back on "is this ready for QA?", which shares no words with it |
| Rule shape | statement, why, example, scope, trigger, source, timestamps, `surfaced_count`, `corrected_count`, `retired_at` |
| Scope | a set of `type:value` keys. A rule applies when **every** key in its scope is active, which doubles as inheritance: declaring `repo:svc` and `workstream:runtime-upgrade` together inherits the rules of each, with no parent pointers |
| Precedence | more matched keys wins; a tie falls to the key type (`repo` > `workstream` > `task` > `audience` > `channel`), then to the newest rule |
| Lookup | `rule_scope(rule_id, key)` and `rule_trigger(rule_id, token)` mirror the text columns and carry the indexes. The candidate query is a union of indexed sources, so rows examined follow the number of rules that *could* match, not the number stored — `prompt-recall.sh` runs it on every turn. A global rule carries a `@global` sentinel key so even that branch is indexed, and a test asserts the query plan holds no `SCAN rules` |
| Conflicts | reported, never resolved silently, and only when rules are equally specific **and** their statements overlap. Two equally-specific rules that say unrelated things are two rules, not a conflict |
| Feedback | there is no `applied` outcome. Whether the model obeyed a rule is self-reported, and self-reported compliance is not evidence; what is measured is that a rule was surfaced and that the output still had to be corrected |
| Migration | a brain holding rules written before the index tables existed backfills itself on first use |

### Repository identity (`repo_state.py`)

A linked git worktree is a second *view* of one repository, not a second
repository: it has its own working directory and its own `.git` **file**, but
shares the `.git` common dir with the main checkout. Every component that
counts, names, or indexes repos therefore keys on
`git rev-parse --git-common-dir` (`git_common_dir()`), not on the directory
path:

- `activity.py` groups by common dir and reports the main checkout once, listing
  folded worktrees and their branches — scanning both trees double-counted every
  commit.
- `code_index.py` keeps one checkout per repository (`_dedupe_worktrees`), so a
  search cannot return whichever branch was indexed last. An orphaned worktree
  whose main checkout is gone is still indexed, being the only view left.
- `repo_state.py` reports `worktree: true` with `main_worktree`, and reads
  `FETCH_HEAD` from the common dir — the naive `<repo>/.git/FETCH_HEAD` path
  never exists in a worktree, so staleness checks silently no-opped.

### Cue dispatcher (`cues.py` → `.state/crew.sqlite`, `.state/crew/`)

A cue is a stored trigger plus a target and a prompt. Firing adds a queue item; the
dispatcher starts an item once its conditions hold, through the user's own `claude -p`.

| Part | How |
|---|---|
| Store | `crew.sqlite`, WAL, `busy_timeout=5000`, apart from the brain so a write every 15 s never contends with the prompt hook's reads and nothing in flight reaches `brain_export`. Tables `cues`, `queue` (`unique(cue_id, fire_at)`, so firing is idempotent), `runs`, `target_locks`, `alerts`, `heartbeat`, `control`, `metrics_daily`. Times are UTC epoch seconds |
| One pass | `tick()` holds `fcntl.flock` on `.state/cue.lock`, then: seed the upkeep cues; mirror `commands.json` into command cues when its mtime, ctime, mode or owner changed (a refused file is read again every pass; an entry removed and added back reuses its row); reap runs; fire due cues; start ready items by priority, then due time; write the heartbeat |
| Drivers | local: `cue tick` from an OS timer every 2 min, no resident process. Server: `cue run` loops the same pass at least every 15 s under launchd `KeepAlive` or systemd `Restart=on-failure` (`KillMode=process`, so a restart leaves runs alone). Both come from `harness/install_notify.py --cues local|server`, which also removes the reminder notifier, puts `PATH` and the resolved `AGENT_WORKBENCH_CLAUDE_BIN` in the dispatcher jobs' environment (a scheduler's own PATH rarely reaches claude), and records what it wrote in `crew/os-entries.json`. A `dispatcher.json` the dispatcher would refuse is replaced with the mode alone, never rewritten as trusted. The guard is asked about the claude the runs launch: `guard_ready(config, claude=...)` when it takes one, else through that variable |
| Firing | `at`, `every` (phase kept from the last fire) or 5-field `cron` with an optional IANA `tz`. A backlog is one queue item: `catchup=run_once` coalesces it, `skip` records the earlier fires `missed`. Either way the newest fire runs only while `now - due <= max_late_s` (default 300 for `skip`, none for `run_once`); past it the fire is a `missed` run and an alert |
| Waiting | an item stays `waiting` with a `wait_reason`: `paused`, `not_before`, `depends_on` (only `done` counts, not `done_unproven`), `limit until <stamp>` from `ledger.limit_until` for the dispatcher's account, `guard`, `target_busy` (a `target_locks` row, one run per target), `capacity` (`max_concurrent`: 1 local, 2 server, clamped to the CPU count), `budget`, `ask` (`when_json` `{"ask": id}` while that ask is open; a missing ask fails the item, and a woken item's prompt starts with the ask's answer line) |
| Guard gate | agent runs need `agent_workbench.unattended`, imported lazily. Missing, the pass holds them with "unattended guard not installed"; `guard_ready` false holds them too; `preflight` false fails the item. The profile is `unattended.load_profile(name)`, with `output_format` forced to `stream-json` so a start can be seen. The argv is `launch_argv(...)`, which adds the model guidance; an argv without stream-json is refused. The env is `launch_env(..., profile=...)`, which sets `AGENT_WORKBENCH_UNATTENDED=1` and the run identity that guard events record. The run row is written before the launch. A run whose `run_denials` reaches `MAX_RUN_DENIALS` is stopped, and one that ends at its turn, budget or time limit goes to `record_limit` |
| A run | `run_cli.py cue exec <base> -- argv` is the process-group leader (`start_new_session`); it writes `crew/runs/<run_key>.out`, `.err` and finally `.exit`. `run_key` is a uuid per run and is the run's `AGENT_WORKBENCH_RUN_ID`, so neither old run files nor old guard events match a new run after `crew.sqlite` is wiped. A wrapper that died while its process group lives on has the group stopped before the run is recorded `lost` and retried. In server mode with a profile `memory_max` and `systemd-run` present the argv runs in `systemd-run --user --scope -p MemoryMax=...`. macOS has no per-process cap, so local mode relies on `max_concurrent=1` and the wall-clock timeout |
| Reap | `.exit` present: `ok` (a stream `result` event, or exit 0 for a command), `no_report`, or `failed`. Alive with no stream output after `start_timeout_s`: the group is killed, the run is `stuck_start`, the session is marked stuck, an alert is raised, and it is not retried. Past `timeout_s`: the group is killed, `timeout`. Gone with no `.exit`: `lost`, retried while `attempts < max_attempts`. A pid is signalled only when `ps` shows it is this run's wrapper |
| Kill switch | `cue pause [--all | --chain N | --member X] [--hard]` writes the scope to both `crew/PAUSED` and a `control` row; either one holds starts, and an empty or unreadable file (a shell `touch`) holds everything; a scoped pause added on top keeps `all`. `--hard` SIGTERMs running groups in scope. `cue kill --item N | --cue N` |
| Upkeep | built-in cues run inline: `notify-due` (5 min, the reminder notifier), `gc` and the WAL checkpoint (hourly), log rotation over 5 MB keeping 5, copied then truncated in place so a writer holding the file open keeps writing to it (hourly), claim purge (hourly), `.state/tmp/` files over 7 days (daily), `VACUUM` (weekly). Retention: runs 30 days, or past the newest 200 per cue once a day old; finished queue items and alerts 30 days. Every delete has an age bound |
| Alerts | raised by a failure streak of 3, a stuck start, a missed fire, a refused start, a proof warning or the dead-man, deduped per key for 6 h. Local: the reminders' argv-safe desktop notifier. Server: the user's `alert_argv`, text on stdin |
| Server only | `cue run`, `cue deadman [--restart]` (alerts when the heartbeat is over 3 min old; `--restart` SIGKILLs the loop for its supervisor), `pause --member`, `alert_argv`, MemoryMax. In local mode each fails with "<feature>: not available in local mode (server mode only)". Local mode's check is `doctor`, which reports a timer whose heartbeat is over 15 min old |
| Declared files | `.state/crew/dispatcher.json` (`mode`, `max_concurrent`, `alert_argv`, `start_timeout_s`, `daily_budget_usd`, `claude`), `commands.json` (`{id, schedule, argv, cwd, timeout_s, catchup, max_late_s, alert}`), `os-entries.json`. Each is read only when owned by the user and mode 0600, so only the user declares commands; `cue add` makes prompt cues only |
| Readers | `list_cues`, `queue_view`, `list_runs`, read-only, plain dicts, `{"available": false, "reason"}` with no store. `cue os-diff` compares crontab, LaunchAgents and systemd user units with `os-entries.json` and writes only with `--apply` |

`--max-budget-usd` (a profile's `max_budget_usd`) caps spend on API-billed accounts only; on a subscription plan it caps nothing, and the usage-limit hold is what stops runs.

### Brain health and the store map (`knowledge.py`; reads `.state/brain.sqlite`, writes `.state/ledger.sqlite`)

| Aspect | Implementation |
|---|---|
| Read-only | the brain, the code index and the ledger's `sessions` are opened through `graph.connect_readonly` (`mode=ro`). The only write is one row per unsuppressed check into `brain_health_runs(run_at, "check", count, sample_ids_json)` in the ledger, skipped with `record=False`, which the bench passes so a page poll writes nothing |
| Tiers | `DAILY_CHECKS` by default; `WEEKLY_CHECKS` adds `injected_block_size` and `doc_dead_paths`. Rows the checks share load once through `_Scan` |
| Reuse | `dangling_brain_ref` builds on `graph.build`; `rule_near_dup` uses `rules.overlap` at `rules._SIMILAR_RATIO`, the measure a repeated correction uses to sharpen an existing rule; `doc_dead_paths` is `scanners.scan_stale_doc_paths` |
| Hook blocks | `injected_block_size` backs the brain up into a temporary directory and calls the CLI's recall and rules brief builders against the copy, because building a block records recall and surfacing. The rules brief caps itself, so its check reports a context where the brief leaves out an in-scope rule instead of measuring its size. The SessionStart block is rebuilt in Python from `recall(limit=5)` in the shell hook's format |
| Suppression | `stale_30d` reports `suppressed: true` with a reason until the oldest `last_recalled_at` is 30 days old; a suppressed check stays out of `brain_health_runs` |
| Store map | `STORES` is a static registry; `stores()` adds the live size and, for tables and directories, an item count. A path under `.state/` resolves against the state dir, any other against the clone |

### Live doc search (`knowledge.py`, no index)

`search_knowledge` scans agent/project docs (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`,
`SKILL.md`, `README.md`, …) on the filesystem at query time — always fresh, term-count
scored per line. `context_for_path` lists nearby docs and extracts runnable commands
from fenced code blocks. `brief_task` is the one-call orchestrator: it merges
`code_search` + `search_knowledge` + `brain_recall`, votes on likely repos from hit
paths, and pulls commands from the top two — the task-start context pack.

### Asks (`asks.py` → `.state/crew.sqlite`)

An ask is a question waiting on a human or a crew member, with a default applied if nobody answers by its deadline.

| Part | How |
|---|---|
| Store | table `asks` in `crew.sqlite`, beside the queue, so an item can wait on one; the file and its WAL files are 0600, as is the rest of `crew.sqlite`. Times are UTC epoch seconds. Settled asks are deleted 90 days after they settle; a durable answer lives on as a decision note. Only a Bash action is stored (`action_json`), capped at 4,000 characters, and no reader returns it |
| Filing | `asks.file(question, why_human, default_action, deadline, ...)`, MCP `ask_file`, CLI `ask file`. `why_human` is required. `default_action` is `do_not_run`, `do_not_send`, `hold` or `proceed`. `proceed` needs `outward=false` and `external=false` stated, and is refused when the NFKC-normalised question or context, with format characters such as a soft hyphen dropped, holds a stem of an action that reaches people (send, post, merge, invite, publish, reply, email, push, deploy, comment, share, forward, release, upload, message, notify, inside any word) or a word mixing ASCII with other letters. `durable` needs `refs`, which become the decision note's sources. A decision note that covers at least 80% of the question's content words, or a trigger-matched rule, comes back as `prior` and nothing is filed, unless `ask_anyway`. An open ask with the same asker and question is returned instead of a second one. A `blocking` ask filed from a cue run (`AGENT_WORKBENCH_RUN_ID`, matched on `runs.run_key`) queues that run's continuation, a copy of its queue item one level deeper with `when_json {"ask": id}`; a run gets one waiting continuation, none past the chain depth cap, and outside a cue run nothing is queued. `on` is `human` or a member declared in `.state/crew/members.json` (owner-only, `{"crew": ..., "members": [{"name": ...}]}`). Over MCP the asker is the env run id; without one the caller's `session_id` is kept as `unverified:<id>` and never briefed. The guard files through `file_guard`, which never defaults to `proceed` and gives a 24 h deadline |
| States | `open`; `resolved` (answered from the bench, a terminal, or the addressed member; or withdrawn by its asker, which a guard ask cannot be); `unconfirmed` with `defaulted` (the deadline passed; `status`, the wake and `brief` compute this on read before any sweep writes it) or with `answered` (a relayed chat answer). A relayed chat answer is not shown to the asker, does not wake a queue item, never writes a decision note, and still defaults at the deadline. A human can answer any unconfirmed ask |
| Answering | `asks.answer(id, text, by=, via=bench|cli|chat|member, approve=, bench_secret=)`, and `answer_ask(id, text, answered_by=, via=, approve=, bench_secret=)` for the bench. `bench` needs `bench_secret`, made by `asks.bench_secret()` in the bench server process at startup and held only in memory. Over MCP only `member` and `chat`; the member is the server's `AGENT_WORKBENCH_MEMBER`, never an argument, answers only an ask addressed to it, never a human's, and chat never answers an ask for a member. A guard ask takes `approve` from the bench or the CLI only. A CLI answer needs `stdin` to be a terminal, and an approval the ask id typed back; `unattended.answer_ask` goes through the same check. Only bench and CLI answers write a decision note. The guard also denies `ask answer`, `asks.answer`, `answer_ask` and `bench_secret` in agent sessions (rule `ask:self-answer`). None of these is a security boundary: command text is easy to disguise, a pty passes `isatty`, and an in-process caller can make its own secret. The only hard boundary is in unattended runs: the sandbox's `denyWrite` on the state dir for Bash, plus `Edit`/`Write` deny rules on the same folders for the file tools; in an interactive session any process of the user can forge the store, so approvals there guard against accidents. An answer that says how agents should behave comes back with `offer_rule` |
| Delivery | only guard asks are briefed, since only the guard stores the asking session's id; MCP `ask_file` and CLI `ask file` keep none, so their asker reads the answer with `ask_status` or wakes with it in a queue item. For a guard ask the asking session's prompt hook prints `[ask:N] answered by X: ...` or `[ask:N] no answer by <time>: apply default "..."` once. It calls `asks.brief` directly, only when `crew.sqlite` exists, reads with `mode=ro` without importing the cue or brain modules, and writes only to mark a line shown. `ask_status` returns the same kind of line (`answered by member X` for a member); a queue item waiting on the ask starts with it |
| Reminders | `reminders.notify_due` runs `asks.sweep` each pass, so there is no second timer: it applies defaults past the deadline, then sends reminders for asks on a human at filing, +1 h, +4 h, daily at 09:00 and 30 min before the deadline, none between 20:00 and 08:00, and never two within an hour. Local: the desktop notifier. Server: the dispatcher passes `alert_argv`. Each reminder is claimed before it is sent, so two sweeps at once send it once |
| Readers | `asks.list_asks(config, tab=on_you|others|unconfirmed|resolved)`, `asks.get`, `asks.status`: `mode=ro`, plain dicts with `if_no_answer` ("If no answer by <time>: <default>") and no `action_json`, `asked_by`, `asked_session_id` or `dedupe_key`, and `{"available": false, "reason"}` before any ask exists |

## 4. MCP protocol layer (`mcp_server.py`)

Hand-rolled JSON-RPC 2.0 over stdio — no MCP SDK, one JSON object per line:

- `serve()` reads stdin line by line, writes compact JSON responses to stdout.
- Protocol version `2025-06-18`; `initialize` echoes the client's version if it
  matches, otherwise states its own, and returns server `instructions` (a nudge toward
  `brief_task` / `brain_remember`).
- Handled methods: `initialize`, `ping`, `tools/list`, `tools/call`. Requests without
  an `id` (notifications) are silently ignored; unknown methods/tools get standard
  JSON-RPC errors; handler exceptions become `-32603` responses instead of killing the
  loop.
- `TOOLS` is a static name → `{description, inputSchema}` dict; `handlers` maps the
  same names to lambdas over the domain functions. 43 tools total.
- Results are returned twice per the MCP spec: pretty-printed JSON in
  `content[0].text` and the raw dict in `structuredContent`.
- Every result is capped at `RESULT_BYTE_CAP` (10 KB): over it, whole items are popped
  from the largest lists (never emptying one) and the result gains `truncated`,
  `dropped_items`, and a hint to narrow the query. `brain_export` and `doctor_report`
  are exempt, because neither takes an argument that could narrow a cut list.
- `brain_recall` and `brief_task` swap note bodies for one-line summaries when a list
  holds more than `SUMMARY_THRESHOLD` (5) notes; `brain_recall ids=[...]` returns full
  bodies. `recent_activity` drops commit lists unless `repo` is named. All three are
  shaped here, so the domain functions keep returning full results to internal callers.

## 5. Harness integration

Two layers, with different guarantees:

**Instruction-based (the LLM chooses to comply).**
- In-repo docs: `AGENTS.md` (canonical), `CLAUDE.md` (imports it via `@AGENTS.md`),
  `SKILL.md` — picked up automatically by any agent working *in* this repo.
- `harness/standing-instructions.md` — a shared snippet appended to each harness's
  global config (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md`)
  so *every* session on the machine knows the workflow: `brief_task` at task start,
  `brain_remember` for durable knowledge (with mandatory source breadcrumbs),
  `brain_recall` before re-deriving, `refresh_code_index` on stale warnings.

**Hook-enforced (runs regardless of what the LLM decides).**
- Every hook reads its stdin payload through `harness/hooks/lib/hook-input.sh`,
  which sets `HOOK_PAYLOAD` and `HOOK_SESSION_ID` (the top-level `session_id`,
  kept only when it is a plain `[A-Za-z0-9_-]{1,64}` token, else empty).
- `harness/hooks/session-start.sh`, wired as a Claude Code `SessionStart` hook:
  records the session in the ledger (below), prints its session id, the 5 most recent brain notes and `reminders-brief --session-start` (the first 3 overdue reminders, each cut to 100 characters, then a count of the rest) to stdout (auto-injected into session context)
  and kicks `refresh-index` as a detached background process. Resolves the workbench
  root from its own path, is best-effort at every step, and always exits 0 so it can
  never break session start.
- `harness/hooks/prompt-recall.sh`, wired as `UserPromptSubmit`: passes the prompt
  and `session_id` to `recall-brief`, which (`prompt_recall.py`) keeps a note only
  when `-bm25 / (sqrt(distinct terms) * ln(note count))` clears `RELEVANCE_FLOOR`
  and this session has not already been shown it at that strength or more
  (`.state/prompt-recall-sessions.json`, 24-hour expiry, 50 sessions max). Then
  `rules-brief` injects global rules and rules whose scope keys are all among the
  working directory's `repo:` and `branch:`; trigger words are not consulted.
  The same sessions file records the rules shown, so each appears once until
  `session-start.sh` sees a `compact` or `clear` and calls `rules-brief --fresh`.
  Statements are cut to 200 characters and the block to 1,200.
- `harness/hooks/subagent-recall.sh`, wired as `PreToolUse` (matcher `Agent`) and
  `SubagentStart`, through the `subagent-brief` CLI command. The first stashes the
  spawn prompt in `.state/spawn-prompts/` and prints nothing; the second claims it
  (unlinking the file is the claim, so parallel starts never share one) and returns
  `recall-brief` without session dedupe plus `rules-brief` as `additionalContext`,
  capped at 2000 characters. The stash exists because the `SubagentStart` payload
  has no prompt.
- Model guidance (`model_guidance.py`, files in `harness/model-guidance/`):
  `guidance-brief` reads a `SessionStart` or `PostModelSwitch` payload, records
  the session's model in `.state/prompt-recall-sessions.json`, and prints that
  model's `all` + `interactive` bullets. `session-start.sh` calls it on every
  start but it prints only on `startup`, `compact` and `clear`, and never when
  `AGENT_WORKBENCH_UNATTENDED=1`. `model-switch.sh` (`PostModelSwitch`) calls it
  too and prints only when the model differs from the recorded one.
  `AGENT_WORKBENCH_ROLE` (`lead` or `member`) adds that role's bullets, and a
  `PostModelSwitch` with `source: resume` prints nothing. `subagent-brief` puts
  the `subagent` bullets first in its block, and a guidance failure there leaves
  recall and rules in place. `unattended_guidance(model)` is added once, by
  `unattended.launch_argv`, as `--append-system-prompt` for every headless run the
  cue dispatcher starts, and `launch_env` sets `AGENT_WORKBENCH_UNATTENDED=1`.
- `harness/hooks/claim-edit.sh`, wired as `PostToolUse` on
  `Edit|Write|MultiEdit|NotebookEdit`: pipes the payload to `claim-edit`, which
  claims `tool_input.file_path` (or `notebook_path`) for the session in the
  ledger. Prints nothing.

**Prompt-scoped (Claude Code only).**
- `harness/skills/*/SKILL.md` — symlinked into `~/.claude/skills/`. Skills answer
  what a store of durable facts cannot: `/standup` (activity, not memory),
  `/brain-harvest`, `/postmortem`, `/why`, `/meeting-prep`, `/pr-review`, and
  `/voice`. Most share one shape: resolve named entities to exact keys, gather
  from every source in parallel, verify before presenting, cite a surface per
  line, written once in `harness/skills/fan-out-and-verify.md` (copied to
  `~/.config/agent-workbench/` by setup.sh) and pointed at from each skill.
  `/voice` is the exception worth
  noting — it drafts in the user's own voice and stores what it learns as
  audience-scoped contextual rules rather than a profile of its own, so
  `brain_context audience:<name>` *is* the profile and there is no second
  artifact to keep in sync.
- `harness/commands/*.md` — symlinked into `~/.claude/commands/`. A command is for
  behaviour that should be opt-in per turn, where a hook would fire on every turn
  in every project. `/say` is the first.
- `harness/agents/*.md` — symlinked into `~/.claude/agents/`. A subagent receives
  no SessionStart or UserPromptSubmit hooks (a spawn is neither a session start
  nor a user prompt) and none of the parent's context. `subagent-recall.sh` gives
  it the notes matching its spawn prompt once, at start; recall that follows the
  task as it unfolds must live in its own system prompt: `scout` recalls before
  searching, `implementer` recalls conventions before editing, `adversary` recalls
  known failure modes before reviewing.
  `implementer` has no spawn tool and is told never to request its own review:
  the parent runs `adversary` on the diff without the implementer's summary, so
  the review is not anchored on the author's framing.
  Recall itself goes through Bash, via the launcher setup.sh installs at
  `~/.config/agent-workbench/bin/aw`: an agent's `tools:` allowlist holds no MCP
  tool, and unknown allowlist names are dropped silently, so the MCP path is not
  reachable from a restricted agent.
  Each type also declares a `returns-schema` block in its own markdown, and
  `harness/agents/validate_return.py` checks the reply against it before the
  parent acts: every record must name evidence (`path`, `brain_id`, `commit`, a
  `command` with its real output, or an implementer's verification command and
  its real output), and `scout` and `adversary` records may say what they were
  `verified_against` (`repo@ref sha`, or `local checkout only`). One bad record
  rejects the whole return rather than being dropped. Prose reads the same
  whether a claim was checked or guessed, which is the gap this closes.

`setup.sh` also raises Claude Code's `cleanupPeriodDays` to 3650 when unset —
the 30-day default silently prunes `~/.claude/projects` transcripts.

The MCP server itself is registered per harness: `claude mcp add` (name
`agent-workbench`), `~/.codex/config.toml` (`agent_workbench`), or Gemini
`settings.json` — all launching `python3 <clone>/run_mcp.py`.

## 6. Config & environment variables (`config.py`)

All settings are paths resolved once at import time; the frozen `WorkbenchConfig`
dataclass carries them into every function (CLI flags `--repo-root`/`--projects-root`
can override the first two per invocation).

| Variable | Default | Affects |
|---|---|---|
| `AGENT_WORKBENCH_REPO_ROOT` | `~/repo` | primary work-repo root: default index root, doc search, service lookup, doctor scans |
| `AGENT_WORKBENCH_PROJECTS_ROOT` | the clone's parent directory | secondary root for doc search, service lookup, doctor scans (not indexed by default) |
| `AGENT_WORKBENCH_INDEX_ROOTS` | `[$REPO_ROOT]` | colon- or comma-separated roots the code index scans; explicit `roots` args override |
| `AGENT_WORKBENCH_STATE_DIR` | `<clone>/.state` | where `index.sqlite` and `brain.sqlite` live |
| `AGENT_WORKBENCH_CLAUDE_HOME` | `~/.claude` | Claude settings scanned by doctor (permissions, secrets) |
| `AGENT_WORKBENCH_CODEX_HOME` | `~/.codex` | Codex `config.toml` scanned by doctor and work-sources; large-state checks |
| `AGENT_WORKBENCH_WORK_MCP_ROOT` | `work-mcp/` beside the clone | sidecar connector checkout inspected by `work_sources_status` |

Non-env knobs on `WorkbenchConfig`: `max_text_bytes` (256 000 — per-file read/index
cap) and `max_search_results` (50 — default `search_knowledge` limit).

## 7. Extension points & non-goals

**Extension points**
- *New MCP tool*: add a `TOOLS` entry + handler lambda in `mcp_server.py`, a subcommand
  in `cli.py`, and the logic in a domain module. The static dict is the whole registry.
- *New doctor rule*: add a `scan_*` function in `scanners.py` returning `Finding`s and
  call it from `scan_all`.
- *New work source*: add a `_<name>_status` helper in `work_sources.py` — existence and
  config checks only, never credential values.
- *New index roots / file types*: `AGENT_WORKBENCH_INDEX_ROOTS`, or extend
  `CODE_SUFFIXES` / `DOC_NAMES` / `PACKAGE_FILES` in `code_index.py`.

**Non-goals (deliberate)**
- **No embeddings/vector search** until scale demands it — FTS5 bm25 plus LLM-side
  query expansion is enough at the current corpus size, and it stays deterministic and
  dependency-free.
- **No credential storage or proxying.** Secrets stay in sidecar MCPs; the workbench
  reports health and flags leaks, nothing more.
- **One-level repo discovery.** Roots and their immediate children only — no recursive
  repo hunting across the disk.
- **No LLM calls, no network calls.** Purely local filesystem + SQLite (the only
  subprocesses are `git` status reads in `work_sources`). The opt-in `bench` command
  (and its `graph` alias) listens on loopback while it runs and makes no outbound connection.
  `bench` opens no browser unless `--open` is passed; `graph` keeps its `--no-open`.
- **No daemon.** The index is a snapshot refreshed on demand (CLI, MCP tool, or the
  SessionStart hook), not a file watcher. The MCP server and CLI stay daemon-free and
  offline. The one exception is opt-in: the server cue dispatcher (`cue run`, installed
  only by `setup.sh --crew`) is a separate process that only launches the user's own
  CLI. Network access happens only inside commands the user declares.

## 8. Remote access (`remote.py`, server mode only)

`bench_server.make_server` asks `remote.gate_for` about any non-loopback bind. In local mode that is "server mode only"; in server mode only the exact `tailscale ip -4` address passes, and `0.0.0.0`/`::` never do. A tailnet-bound server carries a `Gate`, and the handler's one hook (`_admitted`) sends every request through it before the bench's own `Host`, token and cookie checks. The gate trusts no identity header: it checks the peer range, refuses the node itself, asks `tailscale whois`, then counts the per-principal rate and checks `Host` (never `localhost` on this bind) and `Origin`, and writes exactly one `remote_audit` row per request before anything runs; if the row cannot be written the request gets 503. A rate-limited principal is the exception: only its first 429 is audited, the rest are counted in memory and written as one `rate_limited: N suppressed` row before its next admitted request. Malformed or unexpected input still gets a row and a 400, and `_Handler.timeout` (30 s) frees a stalled connection's thread, with a stalled `/mcp` body answered 408. Identity is the source address plus whois, so server mode assumes tailscaled's netfilter rules are on and no other network on the host uses `100.64.0.0/10`. `POST /mcp` reuses `mcp_server._handle_request` with a handler set built per principal from `remote.REMOTE_TOOLS` and `.state/remote-allow.txt`, and answers `tools/list` from the same set. `remote_send` only inserts into `remote_inbox` (state `held`); delivering a released message through the start primitive's wake is left to that primitive. Both tables live in `crew.sqlite`, created by `remote.py` on top of `cues._open`, so a remote request that comes first still makes the store owner-only with the cue tables in it.

## 9. Watch cues (`watches.py` → `.state/crew.sqlite`)

A watch follows one source item for one owner and wakes the owner only when the item really changed.
Polling runs inside the dispatcher pass, before due cues fire, so `cue tick` and `cue run` drive it and no
other process exists.

| Part | How |
|---|---|
| Store | `watches` (`unique(source, item_key, owner_member)`), `changes` (`dedupe_key` is a sha256 over the watch, the item, its previous change and hash, the version and the hash, so a ref moving back and forth reports every move), `run_writes` (a cue run's written paths and commits, keyed by its run key), `ref_snapshots` |
| Adapters | `file`: `stat`, sha256 only when the stat moved; only a regular file, opened `O_NONBLOCK` and checked again with `fstat`. `git`: `rev-parse` on a local repo or `ls-remote` on a URL; a URL carrying credentials is refused. `gh`: the user's `gh api --include` with `If-None-Match`; a 304 is no change and resets failures. `command`: a user-declared argv, `{watch, cursor, etag}` on stdin, `{cursor, etag, items, retry_after}` on stdout, exit 75 backs off. `push`: `cue change-emit`. All are list argv, never a shell |
| Local vs server | local mode runs `file`, `git` and `push`; `gh` only with `"watch_gh": true` in `dispatcher.json`; `command` fails with "server mode only" |
| No-op touches | the gh body is hashed without `updated_at`, `pushed_at`, `etag` and `node_id`; a file touched with the same content is no change. The first poll is a baseline |
| Wake | one cue of kind `watch` per owner (`source_ref watch:<owner>`). Changes settle for 2 min of quiet, or 10 min at most, then the cue's spec becomes `{"at": now}` with the prompt `[cue:<id>] N changes: watch#<id> "<title>"; ...; details: change_list cue=<id>`, and the pass's own firing step enqueues it. Titles are cut to 120 characters, stripped of control characters and quoted as JSON strings. The latest change per watch is `delivered`; earlier ones are `coalesced` |
| Suppressed | an actor in `ignore_actors`; a change a run of the same watch cue made (its recorded write or commit, or, with neither, a run of that cue live between the previous poll and this one); shadow watches. More than 6 changes an hour marks a watch `noisy`, which wakes at most hourly |
| Chain depth | a change attributed to a run carries that run's `chain_id` and `depth` from its queue item; when the dispatcher does not know the run, a recorded write takes them from `AGENT_WORKBENCH_CHAIN_ID` and `AGENT_WORKBENCH_CUE_DEPTH`, which `cues._start` exports from the queue item; a `change-emit` naming an unknown run takes none. A change no write explains takes the deepest chain live while it happened. The wake gets `depth + 1`, and a change whose wake would pass the cap (`cues.MAX_CHAIN_DEPTH` when defined, else 3) is dropped and reported |
| Run writes | `harness/hooks/run-writes.sh` exits at once outside a cue run. Inside one, `PostToolUse` on an edit records the file; around a Bash call, `PreToolUse` snapshots every watched local ref and `PostToolUse` records each ref that moved, whatever git command moved it. Keyed by `AGENT_WORKBENCH_RUN_ID` as text, matched to `runs.run_key` when that column exists, else to `runs.id` |
| Failures | wait `min(interval * 2^failures, 6 h)` with ±10% jitter, never under `Retry-After`, and every wait is capped at 6 h. A command's exit 75 counts as a failure. A watch that raises anything unexpected is marked failed and the pass goes on; a `TimeoutError` still propagates. 5 in a row make the watch `unreadable`, raise an alert and list it under `needs_you`. A gh item expires 7 days after its `closed_at`, recomputed on every 200, so a reopened item stops expiring |
| CLI and readers | `cue watch add\|list\|rm\|metrics`, `cue changes`, `cue change-emit`, `cue change-ack --outcome acted\|noop`. `list_watches`, `change_list` and `watch_metrics` (`wake_precision`) are read-only, return plain dicts, and redact the source, item key, params, URL and errors |

## 10. Bench: self-started work and writes

`bench_crew.py` serves the Overview, Cues, Crew, Asks and Watches pages. It reads through
`cues.list_cues`, `cues.queue_view`, `cues.list_runs`, `ledger.session_states`,
`guards.guard_report` and the `note_due` table, and opens any store it queries itself with
`mode=ro`; a test fails if a read opens SQLite any other way. Asks and watches are reached
through a narrow contract, so a workbench without those modules shows "not installed":

| Module | Read | Write |
|---|---|---|
| `agent_workbench.asks` | `list_asks(config, tab=, limit=)` → `{available, items}`, read once per tab | `answer(id, text, by=, via=, approve=, config=)`; `AskError` becomes 409 |
| `agent_workbench.watches` | `list_watches(config)` → `{available, items}`, `watch_metrics(config)` → dict | none |

Until the asks module exists, guard asks come from the unattended guard's `asks_pending`
table and are answered with `unattended.answer_ask`. A row with an `approval_hash` is a guard
ask and is answered with `approve=True|False`. Rows reach the page through `bench_crew.scrub`:
`approval_hash` and `dedupe_key` dropped, each `*_json` field replaced by a redacted summary
in which values under secret-named keys, or after a secret-named flag, are masked.

`bench_actions.py` holds the writes. The handler checks, in order: `Host`, session cookie,
`Origin`, the `X-Bench-CSRF` token, a JSON content type and a body of at most 16 KB; a body
that does not arrive within the handler's timeout gets 408. `bench_actions.run` then writes
a `bench_audit` row (`.state/bench-audit.sqlite`, 0600, append-only: the bench never deletes)
with result `attempted`, checks the body is an object nested at most 8 deep, runs the action
and updates the row with `done`, `refused: …` or `failed: …`. Any unexpected exception is a
500 with its row. If the attempt row cannot be written, every action but stop is refused;
stop runs anyway, because stopping is the safe direction. `actor` is `bench` until remote
access adds identities. Each attempt is also one `guard_events` row with hook `bench` and
rule `bench:<action>`, with no session id, because `guard_report` lists a session id it never
saw register as unguarded. On a tailnet bind the remote gate refuses every `POST` but `/mcp`, so writes are loopback only.

## 11. Agent-set cues (`selfcue.py`, `proof.py`, `subagent_caps.py`)

An agent schedules its own work with the `cue_set`, `queue_add` and `run_start` MCP tools (CLI `cue set`, `cue queue-add`, `cue start`). The module writes cues and queue items only. Every run starts through `cues.tick`, so the guard, profile, preflight, target lock, capacity and budget checks apply to each launch; `run_start` adds a queue item and runs one pass, with the caller's identity and any variable outside a short allowlist removed from the environment, and returns the run's `run_key`.

| Cap | Rule |
|---|---|
| Caller | a cue run is named by `AGENT_WORKBENCH_RUN_ID`, its `run_key`, and its own queue item gives its profile, folder, chain, depth and trust; a chain in its environment is never read, and an item with none gets a fresh chain on its first cue. A key that names no running run is refused, and so is an unattended session with no key; anything else is an interactive `agent`. The environment is the caller's word: a profile that can run shell commands can unset it, so the CLI is not a boundary; the guard hooks and the sandbox are |
| Profile | a run may only cue its own profile. `may_target` in the profile, plus the run's own folder, bounds where it may cue. A target that is, holds or sits inside the workbench clone, its state folder or the agent settings folder is refused. Targets are compared with their on-disk spelling. The target lock holds two keys, the case-folded path and the folder's device and inode, and a match on either is busy, so a case variant and a deleted and remade folder are both the same folder |
| Rate | 20 new cues an hour per caller, 50 open, repeats no closer than 15 minutes; an agent's priority is clamped to 0 or lower |
| Chain | each item carries `chain_id` and `depth`; a hop adds one, past `cues.MAX_CHAIN_DEPTH` (3) is refused, a chain takes 10 items a day, and a repeat of `(target, prompt_hash)` in a chain is refused. A repeating agent cue is held to the same depth and daily count when it fires; a fire past them is recorded as a `skipped` run |
| Trust | `source_trust` defaults to `internal` from an interactive session and `external` from a cue run, and is never more trusted than the run that sets it. `external`, or any cue from a run on the `external` profile, is stored disabled behind an ask whose default is skip |
| Refs | an agent's `source_ref` is stored as `agent:<ref>`, so it cannot take a command's or upkeep task's ref; `ask:` refs, in any case, are the dispatcher's own. A `commands.json` entry whose ref is taken is reported and skipped, never raised |
| Subagents | `crew-guard.sh` counts `Agent` calls in an unattended run, per `run_key`, against the profile's `subagents_per_run`, `subagents_per_hour` and `subagents_per_day` (ledger `guard_counters`); a spawn past a cap is denied and files an ask |

Runs get `AGENT_WORKBENCH_CUE_DEPTH` and `AGENT_WORKBENCH_CHAIN_ID` in their environment and a `[agent-workbench cue N]` header on the prompt. Each pass calls `selfcue.wake` after `watches.poll` and before firing due cues; a fault in it is reported and the pass goes on. A cue held on an ask is armed once the ask in `asks` is settled with `approved=1`, and its `ask:N` ref becomes `ask-settled:N` so it is released only once; and cancelled when it settles any other way or does not exist; an approval already spent (`consumed_at`) counts as settled. The ask is filed after the cue is committed, since `asks` lives in the same database. A `when: {"ask": id}` cue fires once on the same approval. A `when: {"watch": id}` cue needs a watch that exists, and from a cue run one woken in the run's own folder and profile; it fires on the newest change in state `new`, `delivered` or `coalesced`, in the cue's own chain at the change's depth plus one, held to that chain's depth and daily count, without the repeat check, since every fire repeats one prompt. A refused fire is reported and marked seen. The same steps are callable directly as `release_cue`, `fire_when(cue_id, caused_by_run=<run_key>)` and `run_lineage(run_key)`. `when: {"before_event": ...}` is refused: nothing here reads a calendar, so an agent sets `at=` to the start minus the lead with `refs=["cal:<id>"]`.

**Proof.** Every agent cue requires proof; asking for none is refused. The run gets a footer asking for a `json` fence in the `harness/agents/cue-run.md` returns schema. `validate_return.py` checks the shape; then `proof.verify` re-checks each `done` record without a model: `file` (sha256, read in chunks up to 50 MB) and `cite` (`path:line` resolves), both only for a file inside the run's folder written since the run started; `command` (an argv that equals one declared in `.state/crew/proof-commands.json`, exit code compared; only `git status`, `diff`, `log`, `rev-parse` and `show` are re-run, without `--output`, `--ext-diff` or `--textconv`, refused when the folder's own git config sets any key outside a short list of plain settings or its index holds a submodule (mode `160000`), `status` and `diff` run with `--ignore-submodules=all`, and run with no system or global config, a minimal environment, and `core.fsmonitor`, `core.hooksPath`, `core.pager` and `core.sshCommand` overridden, because the run could have written that config); and `gh` (state re-read with `-R` set to the folder's GitHub origin, pinned in `cues.gh_repo` just after the cue is committed, outside the write lock, from the origin only when a human sets the cue; a cue run's cue inherits its own item's pin, since the run controls its folder's origin; the record's own `repo` is ignored). File and cite records alone show only what the run wrote, so without a command or gh record the verdict is `proof_warning`. At most 20 records are re-checked, within 120 seconds. The verdict is `proof_ok` (item `done`), `proof_warning` or `no_report` (item `done_unproven`, which never satisfies `depends_on`). A `failed` or `blocked` record fails the item.

## 12. Crew hosts (`crewhost.py` → `.state/crew.sqlite`, `.state/crew/members.json`)

Server mode only: in local mode every entry point, and `run_start` with `host` `bg` or `tmux`, answers "not available in local mode (server mode only)". A long-lived lead and its members are declared in `.state/crew/members.json` (yours, mode 0600):

```json
{"crew": "main", "members": [
  {"name": "lead", "role": "lead", "host": "bg", "cwd": "/srv/work", "profile": "crew-lead"},
  {"name": "dev", "host": "tmux", "cwd": "/srv/work/app", "prompt": "You are the app member. Wait for your inbox."}
]}
```

A lead wakes members through the workbench MCP's `run_start`, since its sandbox denies its shell writes to the state folder, so its profile needs that server. No such profile ships, because `mcp_config` names this clone's path. Write your own as `.state/profiles/crew-lead.json`: start from `default.json`, set `mcp_config` to an MCP config that runs `run_mcp.py`, add `mcp__agent-workbench__run_start` (and any read tools, such as `mcp__agent-workbench__crew_status`) to `allowed_tools`, and drop `mcp__*` from `disallowed_tools`. In server mode `doctor_report` flags a lead whose profile lacks any of these: `mcp_config`, an allowed `mcp__agent-workbench__run_start` (or `mcp__agent_workbench__`, that server's `*`, or the bare server name), and none of `mcp__*`, the server or its `run_start` in `disallowed_tools`.

The dispatcher and the lead reach a member only through a `CrewSink`: `state(member)` is one of `working`, `idle`, `at_prompt`, `limit` or `absent`; `inject(member, text, run_id=...)` sends text only while the state is `idle`; `ensure(member, profile)` starts an absent member and waits `start_timeout_s` (from `dispatcher.json`) for `idle` or `working`. A member that does not get there is recorded `stuck` in `crew_members` and in the ledger, an alert fires, and nothing is injected into it.

| Host | Start | Wake | State from outside |
|---|---|---|---|
| `bg` | `claude "<prompt>" --bg --name aw-<crew>-<member>` | `claude --resume <sessionId> --bg "<text>"`, only when `claude agents` says `done` | `claude agents --json --all`, matched on `name`: `working`, `blocked` → `at_prompt`, `done` → `idle`, `failed`/`stopped`/missing → `absent`; a `limit` from the registry hooks wins |
| `tmux` | `tmux new-window` (or `new-session -s aw-<crew>`) running `env -u CLAUDE_CODE_SAFE_MODE -u AGENT_WORKBENCH_RUN_ID ... AGENT_WORKBENCH_MEMBER=<m> claude "<prompt>" --session-id <uuid>`, which unsets every launcher and run identity variable in `IDENTITY_ENV`, sets each `KEPT_ENV` variable the launcher has and unsets the rest, and sets or unsets `CLAUDE_CONFIG_DIR`, since a window starts from the tmux server's environment, whoever started it; tmux itself runs without them, under `systemd-run --scope -p MemoryMax=` where available | `tmux send-keys -l` of one line, then `Enter`, only when idle; tmux confirms nothing | the registry hooks for the chosen session id, plus `capture-pane` matched against the fixed `SCREEN_PATTERNS` (trust dialog, not logged in, update prompt). The screen text is matched and dropped, never stored, logged or passed to a model |

`crewhost.wake(member, text)` (CLI `crew wake`, and `run_start` with `host` and `member`) returns `running` when the text was injected and `deferred` otherwise, including on a `blocked` session, with the text held in the member's `inbox`. Text is refused when it is one word, starts with `-`, has any line starting with `!`, `/` or `#`, ends with a backslash, or holds any control or format character (Unicode `Cc` or `Cf`: DEL, C1, bidi and zero-width marks) other than a newline; a session would run it as a shell, slash, memory or subcommand, or a typed DEL would rewrite the line. Tabs become spaces. One message is at most 3,500 characters, so a delivery with its header stays under 4,000; the pass delivers a long inbox in batches that fit. The inbox is delivered three ways: the Stop hook puts it on its block reason (even on a second stop), the UserPromptSubmit hook prints it, and each server pass injects it into a member that is idle. Every deliverer first claims the rows inside one write transaction, so a message is handed over once. An inject claims them `injecting`. One that typed nothing (a failed `C-u` or `send-keys -l`, a refused `--resume`) releases them, and a successful one is settled with retries. One that may have typed something (a failed or timed-out `Enter` after the text, a timed-out `send-keys -l` or `--resume`) leaves them `injecting`, since typing them again would repeat them. A row still `injecting` after 5 minutes is marked `inject_unconfirmed` with an alert and is never sent again. A tmux inject sends `C-u` first, which clears text a half-applied inject left in the input line. A hook takes at most what fits 4,000 characters, the rest waiting for the next hook or pass, and each message names its sender as `run <key>`, the caller's label, or the crew. A run's label is never shown, since it was not in the ask a human approved. The hooks pass their own payload on stdin to `crew deliver`, which has no `--session` flag and delivers only to the member `AGENT_WORKBENCH_MEMBER` names, and only when the payload's session id is the one recorded for it: a session id is visible to any process of the user, so it names no one by itself.

**Who may wake.** The caller is a cue run (its `run_key`; an unknown key is refused), a crew member (its `AGENT_WORKBENCH_MEMBER`, which must name a declared member; its profile is the one `members.json` declares, never `AGENT_WORKBENCH_PROFILE`), or a human. An unattended session with neither is refused. A caller on a profile may wake only a member on the same profile. A message from a cue run is always held, as `run_start` holds a headless run: `selfcue._trust` treats every run as an external source, since a wake declares no trust of its own. The message is stored `held` and an ask filed after the insert commits, with the whole text in its question. A held message the redactor would change (a header, key or token shape) is refused instead, so the ask shows exactly what would be sent; the wake answers `deferred` with "held for a human as ask N". Each server pass makes a held row pending once its ask is approved, and closes it `ask_refused` once the ask settles any other way. A member that is absent while an approved message waits for it outside a paused chain is started through `ensure` and the guard check. A start that fails is reported, and retried under the restart backoff (10 minutes, doubling); after 3 failed tries the member is recorded `stuck`, one alert fires, and nothing starts it again until it is up. A held row whose ask could not be filed is never delivered. `run_start` on a member runs these checks before it starts an absent member, so a caller that may not wake a member never launches it, and a held message launches nothing. Each message joins the caller's chain one level deeper and passes `selfcue.chain_cap` (depth past `cues.MAX_CHAIN_DEPTH`, items a day), at most `CHAIN_PER_DAY` crew messages a chain a day, and no repeat of the same text to the same member. A member takes the chain and depth of the deepest message delivered to it, and a member no chain has reached yet gets one chain of its own on its first wake, kept for the rest, so members waking members stay bounded.

**Kill switch.** `cue pause` (all), `cue pause --member <name>` or `cue pause --chain <id>` (that chain's messages only) stops `wake`, `start` and `ensure` for that member (they answer `deferred`, or `paused`), hook delivery, and the pass's delivery and restarts; the pass still observes it.

**Server pass.** `cue run` calls `crewhost.tick` after each dispatcher pass: it observes every member (`crew_members.observed_at` is the member heartbeat), hands an idle member its inbox, and restarts a member whose session is `guard_stale` once it is idle (`claude stop <id>` and a fresh `--bg` launch for `bg`, which starts a new conversation, because `claude respawn` names no flags or environment it keeps; the launch is built first, so a guard that is not ready leaves the member running and counts the try; `tmux respawn-pane -k` with `claude --resume` in the same window for `tmux`). A restart waits 10 minutes after the last one, doubling per try, alerts once 3 tries have not cleared `guard_stale`, and while no restart is due the inbox is still handed over. A sqlite error is reported for its member, and one escaping the crew pass is printed by `cue run`, which keeps looping. `crew status` and the bench's `/api/crew/hosts` (read-only; it runs no command) show each member's state, pending inbox, `guard_stale` and `STALE` when it was last observed over 2 minutes ago, and a dispatcher heartbeat over 2 minutes old as `STALE`.

**Stopping.** `crewhost.stop(run_key, grace_s=30)` (CLI `crew stop`) SIGTERMs a cue run's process group, SIGKILLs it after the grace and ends its item `cancelled`. A cue run or an unattended caller may stop only a run its own chain or cues started (`selfcue._check_owner`); a crew member only a run in the chain it was last woken in. A run the reaper finished during the grace is left as it ended. On SIGTERM, `cue run` starts nothing more, lets running runs finish for 15 seconds, then stops the rest and records them `interrupted`; their items go back to `waiting` while attempts remain. `crew.sqlite` and its WAL files are kept mode 0600.

**Member identity.** A member's environment carries `AGENT_WORKBENCH_MEMBER`, `AGENT_WORKBENCH_CREW`, `AGENT_WORKBENCH_ROLE`, `AGENT_WORKBENCH_HOST_KIND` and `AGENT_WORKBENCH_STARTED_BY=crew`, and `AGENT_WORKBENCH_UNATTENDED=1`, and never the launcher's run id. It keeps the workbench's own configuration (`KEPT_ENV`: the state folder, guard patterns, Claude and Codex homes, index, repo and projects roots, work MCP root and claude binary), which its hooks read. A feature that needs to know which member is calling, such as an ask's `by`, calls `crewhost.member_of(config, env, session_id)`: it returns the name only when the session id matches the one the crew recorded for that member, and None while none is recorded.

**Profile.** Every launch goes through `crewhost.launch_argv`: the `bg` start, the `bg` wake, the `tmux` start and the `tmux` restart. It refuses unless `cues._guard` finds the unattended guard ready for that claude binary, and the member's environment takes `launch_env`'s `CLAUDE_CONFIG_DIR` rule: one naming another Claude home is refused, and a checked home other than `~/.claude` is set. It adds these flags from `unattended.build_argv`, but not the `-p` ones (`--output-format`, `--max-turns`, `--max-budget-usd`, `--permission-prompts`): `--permission-mode dontAsk`, `--setting-sources user`, `--strict-mcp-config`, the `--settings` from `unattended.run_settings` (Bash sandboxed with the profile's domains, `denyWrite` on the clone and the workbench state folder, and `Edit`/`Write` deny rules on both, since the sandbox covers Bash only), `--mcp-config`, `--tools` and the write tools in `--disallowedTools` for a read-only profile, and `--allowedTools`. `max_turns`, `max_budget_usd`, `output_format` and `timeout_s` work only with `claude -p`, so they do not limit a member. A profile key that a launch neither applies nor lists as `-p` only is refused, so no limit is dropped unseen. `memory_max` caps a `tmux` member under `systemd-run` where that is available; a `bg` member is not capped. The launch appends no model guidance, since no profile names a model: the SessionStart hook gives a member the interactive guidance and its `## lead` or `## member` bullets, because `AGENT_WORKBENCH_UNATTENDED=1` silences that hook only outside a crew member.

**One trust domain.** The members of one crew are one user's agents, so they are one trust domain. Inbox addressing stops accidental cross-delivery; it is not a boundary. A member's shell can set another member's `AGENT_WORKBENCH_MEMBER` and pass that member's session id, which any process of the user can read from `claude agents`, so `crew deliver` hands it that member's inbox. These checks stop accidents, not a determined member. What does hold is the sandbox: its `denyWrite` on the state folder means a member's Bash cannot write `crew.sqlite` directly.

**Doctor.** In server mode `doctor_report` flags a `claude --version` below 2.1.285 (the background wake path) and, on Linux, `Linger` not `yes`. The supervised units, linger and restart policy are the dispatcher's (`setup.sh --crew`, section 3); nothing is installed without `--crew`.
