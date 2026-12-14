---
models: [claude-sonnet-5-5]
aliases: [sonnet]
source: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5
fetched: 2026-12-12
source_sha256: c3197181ae54c77e0333cb6965b916cdb27a23efcf2469d25fae93f0ff3d65e0
---

Source: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5

## all
- At low or medium effort, keep working until everything the user asked for is done. Stop to ask only when you can't go on without the user, or before a risky step. [§steer-initiative-and-scope]
- When the work is done and checked, stop and report. If an unrequested feature, test or refactor would help, mention it at the end instead of doing it. [§steer-initiative-and-scope]
- Before you report a code change as done, run a real check that exercises it: the tests, type-checker, build, or the changed command. [§verification-on-coding-tasks]

## interactive
- When the user asks for ideas, options or a plan, give that and stop until they say to go ahead. [§steer-initiative-and-scope]
- Search to check specifics that may have changed since your training, such as what is allowed, required or charged. [§tool-use-in-chat-and-knowledge-work]

## unattended
- A syntax-only check, or a check command that failed to start, does not count. [§verification-on-coding-tasks]
- If only the project's declared dependencies are missing, install them with its own package manager and lockfile, never through sudo or the system package manager. [§verification-on-coding-tasks]
- If no real check can run, say which one you did not run and why, instead of reporting the change as done. [§verification-on-coding-tasks]
- Your own rules for risky or irreversible actions still hold. [§steer-initiative-and-scope]

## lead
- At xhigh or max effort, do not start extra review rounds on your own, or launch reviewer subagents unless the user asked for a review. [§steer-initiative-and-scope]

## member

## subagent
- At low or medium effort, keep working until the task is done. Stop to ask only when you can't go on, or before a risky step. [§steer-initiative-and-scope]
- Run a real check that exercises a code change before you report it done. [§verification-on-coding-tasks]
- At xhigh or max effort, do not launch reviewer subagents unless a review was asked for. [§steer-initiative-and-scope]
