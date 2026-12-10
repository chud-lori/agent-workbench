# Threat model: <system name>

Copy this to `THREAT-MODEL.md` (or `docs/THREAT-MODEL.md`) and fill it in.
`/pr-review` reads it from the base branch on every review. Keep it short: a
reviewer reads all of it each time. Number entries and never reuse a number,
so a review can cite `N2` or `I3`.

## System

What it is, how it runs (service, library, CLI, plugin), who operates it, and
which parts of the repository do not ship (tests, examples, tooling).

## Principals

Everyone whose input reaches the code, least trusted first.

- P1 <who>: controls <the inputs they choose>. Trusted to <what, or "nothing">.

## Assets

- A1 <what is worth protecting>: <what is lost if it leaks or breaks>.

## Wanted

Defects you want reviews to catch, most important first, each tied to a surface.

- W1 <a specific defect, e.g. "one tenant reads another tenant's rows through the export endpoint">. Surface: S1.

## Not wanted

Findings you have decided not to act on. A review drops these and says so.

- N1 <a class of finding>. Reason: <accepted risk, trusted principal, handled elsewhere, does not ship>.

## Surfaces

The trust boundaries: each place where a principal's input enters the code.

- S1 <name>: paths `src/api/**`. Reached by P1. Input: <what the principal controls here>. Harmful operations: <queries, file writes, shell calls>.

## Invariants

Properties a change must not break, each with where it is enforced.

- I1 <a testable statement, e.g. "every handler under /admin checks the admin role before reading the body">. Enforced in `path/to/file` `function`.
