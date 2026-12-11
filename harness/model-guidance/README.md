# Model guidance

Each `claude-*.md` file here holds the prompting guidance from one model's page in Anthropic's prompt-engineering docs. The hooks add it to sessions that run that model. The best-practices page says to read the model's own page first: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices

## File format

- Frontmatter: `models` (exact ids), `aliases` (such as `opus`), `source` (the page URL), `fetched` (YYYY-MM-DD), `source_sha256` (sha256 of the fetched page).
- Sections: `## all`, `## interactive`, `## unattended`, `## lead`, `## member`, `## subagent`, with at most six bullets each. `all` and `subagent` must not be empty. A role section stays empty when the page says nothing for that role.
- Each bullet quotes or closely paraphrases the page, and ends with `[§anchor]`, the anchor of the section it came from. Only prompt-level guidance goes in. API parameters and harness changes stay out.

## Where each block goes

| Block | Sections | Budget (chars) | Delivered by |
|---|---|---|---|
| Interactive | all + interactive, plus lead or member when `AGENT_WORKBENCH_ROLE` is set | 900 | SessionStart on startup, compact and clear; PostModelSwitch, except when it restores a model on resume |
| Subagent | subagent | 400 | SubagentStart, inside the 2,000-char subagent block |
| Unattended | all + unattended | 2,000 | `model_guidance.unattended_guidance(model)`, to be called by the cue dispatcher (#58) and passed with `claude -p --append-system-prompt`. Nothing calls it yet |

When `AGENT_WORKBENCH_UNATTENDED=1` is set, the SessionStart hook prints no block. The dispatcher is expected to set it whenever it passes the unattended block, so the run gets one copy.

Known gap: when the SessionStart payload has no `model` and this session id has no recorded model, nothing is injected. This can happen after `/clear` if Claude Code starts a new session id without a `model`. The hook does not guess a model. The next model switch injects the block.

Lookup tries the exact id or alias, then the id without a `[1m]` or date suffix, then the family (the id without its version numbers, such as `claude-opus`). A model that matches none of these gets no guidance.

## Checks

- `python3 harness/model-guidance/validate.py` checks the frontmatter, the anchors and the budgets. The test suite runs it.
- `run_cli.py guidance-status` works offline. It lists files fetched more than 30 days ago, and models seen in recent sessions that have no file.
- `run_cli.py brain-health --weekly` reports any block over budget under `injected_block_size`.

## Refresh

The workbench makes no network calls, so the refresh is a job for an agent with web access:

1. For each file, fetch its `source` as markdown (append `.md` to the URL) and save it.
2. Run `run_cli.py guidance-source-check <model> <saved page>`. When `changed` is false, skip that file.
3. Otherwise rewrite the bullets by quoting or paraphrasing the new page only. Update `fetched` and `source_sha256`, and fix any `missing_anchors`.
4. Check the model table on the best-practices page for a model with no file, and add one.
5. Run `validate.py`, then open a PR for a human to merge. If every file was skipped, open no PR.
