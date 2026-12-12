# cue-run: the proof a cue run hands back

Not an agent type. A run started by a cue that requires proof gets a footer asking it to end its final reply
with a ```json fence in this shape. The dispatcher validates the fence with `validate_return.py cue-run -`,
then re-checks every `done` record itself, without a model. Free text saying "done" is never read.

Each record makes one claim and names one typed piece of evidence:

| type | fields | what the dispatcher re-checks |
|---|---|---|
| `file` | `path`, `sha256` | the file exists inside the run's folder, was written during the run, and its sha256 matches |
| `cite` | `cite` as `path:line` | the file exists inside the run's folder, was written during the run, and has that line |
| `command` | `command`, optional `exit_code` (default 0) | the command is, word for word, an argv the human listed in `.state/crew/proof-commands.json`, and a `git status`, `diff`, `log`, `rev-parse` or `show`; it is re-run in the run's folder with the folder's git config disarmed and must exit with `exit_code` |
| `gh` | `gh` as `pr:<n>`, `issue:<n>` or `run:<id>`, `state` | `gh` re-reads the state (a run's conclusion) in the folder's GitHub repository, pinned when the item was queued; `repo` in the record is ignored |
| `ref` | `url`, `note_id` or `run_id` | nothing can re-check it, so a `done` record of this type leaves the item unproven |

`status` is `done`, `failed` or `blocked`. A `failed` or `blocked` record fails the item. A `done` record that
does not re-check leaves the item `done_unproven`, and so do `file` and `cite` records with no `command` or `gh` record beside them. At most 20 records are re-checked, within two minutes, which never satisfies another item's `depends_on`.

```returns-schema
{
  "record": "proof",
  "required": [
    "claim",
    "status",
    "type"
  ],
  "enums": {
    "status": [
      "done",
      "failed",
      "blocked"
    ],
    "type": [
      "file",
      "cite",
      "command",
      "gh",
      "ref"
    ]
  },
  "evidence_any_of": [
    "path",
    "cite",
    "command",
    "gh",
    "url",
    "note_id",
    "run_id"
  ],
  "optional": [
    "sha256",
    "exit_code",
    "state",
    "repo",
    "detail"
  ],
  "allow_empty": false
}
```

```json
{"records": [
  {"claim": "release notes drafted", "status": "done", "type": "file", "path": "docs/release-notes.md", "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"},
  {"claim": "the parser handles empty input", "status": "done", "type": "cite", "cite": "src/parse.py:42"},
  {"claim": "tests pass", "status": "done", "type": "command", "command": "python3 -m unittest -q", "exit_code": 0}
]}
```
