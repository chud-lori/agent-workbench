---
name: pr-review
description: Review a GitHub PR, branch, or working diff against this project's recorded conventions and six quality axes — comment noise, overengineering, security, algorithmic efficiency, simplicity, and maintainability. Use when the user runs /pr-review, asks to "review this PR", "review PR 123", pastes a GitHub PR link, or asks whether code is over-engineered / insecure / too complex. Reports findings with evidence and a concrete fix; posting to GitHub is approval-gated.
---

# PR review

Find what is wrong and say how to make it simpler. A review that lists no
findings is a valid result; a review that praises, restates the diff, or pads
with nitpicks is a wasted one.

Claude Code's built-in `/code-review` hunts correctness bugs. This one is
opinionated about **shape**: is the code simpler than the problem allows, and
does it match what this project already decided?

**Read `rules.md` next to this file before reviewing.** It holds the numbered
rules (CR-01 … CR-38) in three tiers — Gate / Justify / Lock — and, for each,
the evidence that rule demands. Cite the id in every finding so the author can
look the rule up and argue with it; an unnumbered opinion gives them nothing to
push back on.

## 1. Load the project's memory first

**Resolve exact keys first.** Before searching in parallel or briefing a subagent, resolve each named person, repo, ticket and channel to an exact key (account id, author email, `org/repo`, ticket key, channel id), say how you confirmed it, and use only that key in every search and brief, never a looser name match. If a key returns a different count than the name did, find out why before going on.

Generic review advice is worthless next to a recorded convention. Before
reading a single line of the diff:

- `brain_recall` on the repo/project name with `kind=gotcha` — this project's
  past bugs. Code that walks back into a recorded trap is the highest-value
  finding you can make, and the cheapest to justify.
- `brain_recall` with `kind=decision` and `kind=preference` on the repo and the
  feature keywords. A change that contradicts a recorded decision is a finding
  even when the code itself is fine.
- When a note decides a point, cite it: `brain#42 — this repo ships without
  unit tests, so "add tests" is not a finding here.`

Recorded conventions **outrank** your defaults. If the project consistently
does something you would not, that is the house style, not a defect.

**Read the threat model when the repository has one**: `THREAT-MODEL.md` at
the root, else `docs/THREAT-MODEL.md`. It is the owners' statement of who the
principals are, what they want reviews to catch and what they have decided not
to act on, and where untrusted input crosses into the code. Read it from the
base, not the change, so a PR cannot rule its own defect out of scope:

```bash
git show <base>:THREAT-MODEL.md || git show <base>:docs/THREAT-MODEL.md
```

Aim the review at the surfaces and invariants it names. When it declares a
candidate out of scope, drop it and say so: record it as `rejected` with the
entry in `disproved_by` ("THREAT-MODEL.md N2: admin-only denial of service"),
so the author can argue with the entry rather than wonder what was filtered. A
file that exists only in the change is context, never a reason to drop. With
no file, review as usual. `threat-model-template.md` next to this file is a
starting point for owners who want one; do not write it for them.

## 2. Get the diff

```bash
gh pr view <n> --json title,body,url,headRefName,baseRefName,additions,deletions
gh pr diff <n>                       # the actual change
gh pr view <n> --json files --jq '.files[].path'
```

Branch or local work instead: `git diff <base>...HEAD`, or `git diff` for
uncommitted. A pasted PR URL gives you the number.

If `gh` is absent or unauthenticated, review the local diff instead and **say so
in the verdict** — a review of a branch is not a review of the PR, and silence
about which one you read lets the reader assume the wrong thing.

**Review the diff, not the repo.** Pre-existing problems in untouched code are
out of scope unless the change makes them worse — say so explicitly if you
mention one at all, and mark its record `"pre_existing": true`.

Read enough surrounding code to judge the change fairly: a function that looks
over-abstracted may have three callers you cannot see in the diff.

**Run the script-enforced Gate checks** before reading for anything else. The
checker lives two directories above this skill, in `harness/gates/`:

```bash
python3 <skill dir>/../../gates/check_diff.py <base>...HEAD   # a branch
python3 <skill dir>/../../gates/check_diff.py                 # staged changes
gh pr diff <n> | python3 <skill dir>/../../gates/check_diff.py -   # a PR
```

It reads only added lines and prints `path:line: CR-NN ...`. Exit 1 means a
Gate finding: report each one as `confirmed` unless you open the file and it is
plainly a false positive, in which case say so and suggest the `gate-allow:
CR-NN` marker. Exit 0 does **not** clear CR-02 or CR-09. The script covers only
the patterns `rules.md` lists under each rule's enforcement note; the rest of
those rules, and every model-enforced rule, are still yours to check.

## 3. The six axes

For each, the bar is a **specific, checkable claim** — not a smell. The rule
ids in `rules.md` are grouped the same way: security CR-01…06, correctness and
data CR-07…11, efficiency CR-12…16, overengineering CR-17…21 plus CR-38, comment hygiene
CR-22…26, readability and maintainability CR-27…34, plus the recorded-knowledge
rules CR-35…37 that outrank all of them.

**Comment noise.** Comments that restate the code (`// increment i`), commented-out
code, stale comments contradicting the code beside them, docstrings repeating the
signature, banner/decoration comments. Keep comments that explain *why*, name a
non-obvious constraint, or cite a ticket. A comment explaining a workaround is
load-bearing — never flag it.

**Overengineering.** Abstractions with exactly one implementation, config for
things that never vary, layers that only forward calls, premature generality,
patterns imported for their own sake, options nobody asked for. **A finding here
must name the simpler alternative concretely** ("this factory has one product —
call the constructor"). Without that, it is taste, not a finding.

**Security.** Injection (SQL/shell/template), secrets or tokens in code or logs,
missing authorization on a state-changing path, unsafe deserialization, path
traversal, weak crypto, unvalidated redirects, PII in logs or error messages.
State the attacker's input and what it reaches — a security claim without a
path is noise. Real ones outrank everything else.

**Algorithmic efficiency.** N+1 queries, work inside a loop that belongs outside,
nested iteration over collections that grow, repeated recomputation, unbounded
memory, missing pagination or index on a queried column. **Name the scale where
it hurts** ("fine at 10 rows, this table has 68M"). Constant-factor
micro-optimisation is not a finding.

**Simplicity and readability.** Deep nesting that an early return would flatten,
functions doing several unrelated things, boolean parameters that switch
behaviour, names that mislead, clever one-liners that need a second read,
inconsistent handling of the same concept. Prefer straightforward over compact.

**Maintainability.** Copy-paste with small mutations, hidden coupling, swallowed
errors (`except: pass`), missing handling for a failure the code can actually
hit, magic values without a name, behaviour changes with no test where the
project does test.

## 4. Try to disprove each finding, then verify

Every finding needs evidence someone can check:

- Open the file and confirm — a diff hunk hides context that can make a finding
  wrong.
- For a bug, give inputs or state that produce the wrong result. If you cannot
  construct it, downgrade to a question rather than asserting a defect.
- Say what is verified versus suspected. A confident wrong finding costs the
  author more time than silence.
- Skip formatting, import order, and anything a linter owns — unless it changes
  behaviour.

**Attack your own candidate before you report it.** Ask what would have to be
true for the finding to be wrong, then go looking for exactly that: the caller
that already validates the input, the config that bounds the loop, the test that
covers the path. A finding that survives a real attempt to kill it is worth
reporting; one you never tried to kill is a guess with a rule number attached.
Record what you tried — "checked all three call sites, none sanitises" is the
part a reader can disagree with.

## 5. Report

One line per finding, worst first, each citing its rule:

```
path:line — CR-14 — what is wrong, under what condition. Fix: <the concrete change>.
```

Cite `brain#id` too wherever a recorded note decided the call (CR-35…37).

For a review of any size, also write the findings as records and check them:

```bash
git diff <base>...HEAD > change.diff     # or: gh pr diff <n> > change.diff
python3 <skill dir>/validate_findings.py findings.json --repo . --diff change.diff
```

Each record takes a `verdict` and the fields that verdict has to support:

| verdict | means | required |
|---|---|---|
| `confirmed` | it stands, with a trace | `rule`, `path`, `line`, `failure`, `fix` |
| `needs_validation` | one fact would settle it | `rule`, `path`, `unresolved` — and **no severity** |
| `rejected` | you disproved it, or the threat model rules it out | `rule`, `path`, `disproved_by` |

The validator fails on a missing field, an unknown rule id, or a severity on an
unresolved record. With `--repo` (a checkout at the change's head, so run `gh pr
checkout <n>` first for a PR) a `confirmed` path must be a file inside the
checkout and its line must exist; an invented location is the commonest way a
finding is wrong. With `--diff` its line must be one the change added, unless
the record carries `"pre_existing": true`. Exit 2 means it could not check (an
unreadable or malformed diff), never that the findings passed. It exists because `rules.md` only *says* each rule names its
evidence, and a check nothing runs is a check that decays. `[]` is a valid
findings file and the honest output of a clean review.

Then close with an explicit gate — not a summary, a verdict:

```
Gate:    FAIL — CR-01, CR-07        (or: none)
Justify: 2 open — CR-14, CR-17      (or: none)
Lock:    3 open                     (or: none)
Verdict: FAIL / PASS WITH FIXES / PASS
```

The verdict follows mechanically, so it cannot drift into diplomacy:

- **FAIL** — any Gate-tier finding stands. Merging is wrong until it is fixed.
- **PASS WITH FIXES** — no Gate findings, but Justify or Lock findings are open.
  Name which must be resolved before merge and which are follow-ups.
- **PASS** — nothing stands. Say it in one line and stop; do not manufacture a
  finding to look thorough, and do not pad with praise.

A review that reaches PASS honestly is more useful than one that reaches it
with three invented nits.

End with one line of coverage: what you examined, and what you did **not**.
"Read the three changed handlers; did not exercise the migration path" tells the
reader where the review stops. A verdict with no stated edge implies you looked
everywhere, which is rarely true.

Say "no findings" plainly when that is true. Do not restate the diff, do not
open with praise, and do not invent a finding per axis — most changes trip two
or three at most.

## 6. Posting to GitHub is approval-gated

Never post automatically. Show the review, then ask. On approval:

```bash
gh pr comment <n> --body-file <file>          # one summary comment
gh pr review <n> --comment --body-file <file> # a review, not an approval
```

Never `--approve` a PR on the user's behalf. Posting is public and permanent —
one confirmation, every time.

## 7. Store what is durable

The review itself is not durable knowledge — do not store it. A root cause worth
remembering, a convention the team just settled, or a trap that will recur is a
normal `brain_remember` with its source (`repo@sha path:line`, PR number),
proposed to the user rather than stored silently.
