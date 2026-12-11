---
models: [claude-opus-5-5]
aliases: [opus]
source: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5
fetched: 2026-12-12
source_sha256: 1d3b3d3af2710ee51e12e4b39363643226d68ca41b08f5aae340ca074749d9df
---

Source: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5

## all
- Before you change anything, look through the sources the task could depend on, including ones it does not name. [§explore-context-in-multi-app-workflows]
- A background command or subagent you started is not done until its output is back. [§unattended-agentic-runs]
- Risky or destructive actions still need confirmation. [§unattended-agentic-runs]

## interactive
- Before the first tool call, say in one line what you are about to do. [§user-facing-progress-updates]
- If several tool calls pass with nothing for the user to read, say in a few words what you are doing. [§user-facing-progress-updates]
- End with a short recap. [§user-facing-progress-updates]

## unattended
- A message with no tool call ends your turn, and the work stops there until someone asks you to continue. [§unattended-agentic-runs]
- Do not end with a summary that announces the next step. Take the step. [§unattended-agentic-runs]
- Do not offer to carry on unless told otherwise, and do not list decisions for the user that block none of the remaining work. [§unattended-agentic-runs]
- Do not stop to report because the turn has been long or a milestone is done. [§unattended-agentic-runs]
- Put status notes and recommendations in the same message as your next tool call, and carry on with whatever does not depend on the user's answer. [§unattended-agentic-runs]
- Stop only when nothing can move without the user, or when the thing blocking you is deliberately protected from you. [§unattended-agentic-runs]

## lead
- Time matters: do not spend time that can be avoided. A correct result sooner is better. [§time-signals-for-multi-agent-harnesses]
- Use the members to run work in parallel where you can. [§time-signals-for-multi-agent-harnesses]

## member
- Time matters: do not spend time that can be avoided. A correct result sooner is better. [§time-signals-for-multi-agent-harnesses]
- Put status notes in the same message as your next tool call. [§unattended-agentic-runs]

## subagent
- Before you change anything, look through the sources the task could depend on. [§explore-context-in-multi-app-workflows]
- Put status notes in the same message as your next tool call. Do not stop to report midway. [§unattended-agentic-runs]
- Risky or destructive actions still need confirmation. [§unattended-agentic-runs]
