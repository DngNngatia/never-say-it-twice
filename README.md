# never-say-it-twice

A Claude Code plugin that gives a project a memory with provenance.

It keeps what you agreed and **why**, applies each rule **only where it belongs**,
retires rules when their condition passes, learns from commands that failed, keeps
`CLAUDE.md` short and duplicate-free, and **blocks** a rule that keeps being broken.

Everything is local files. There are **no network calls** and no database.

```
$ claude
> leave the checkout page alone until the redesign is merged, because the new flow replaces it

  Project memory updated:
  - RUL-0011 created: Leave the checkout page alone until the redesign is merged.

> (later, in a new session, editing src/pages/checkout/index.tsx)

  Blocked by project rule RUL-0011: Leave the checkout page alone until the redesign is merged.
  Why: because the new flow replaces it.
  Agreed by user on 2026-12-05 — user prompt · "leave the checkout page alone…"
```

## The six jobs

| Job | How the plugin does it |
| --- | --- |
| **Remember what was agreed, and why** | `UserPromptSubmit` extracts explicit decisions and rules from the user's words. Every card stores statement, reason, who, when, source quote, scope and confidence. One-off task instructions ("run exactly this, do not chain") are ignored rather than stored as project rules. `SessionStart` injects a compact digest, and each prompt recalls only what matches. |
| **Know when a rule stops applying** | Rules can carry an expiry condition: a date, a branch merge, a release tag, a deleted path, or a manual note. At `SessionStart` the engine checks conditions with git and the filesystem, then retires the card and removes it from `CLAUDE.md` and `.claude/rules/`. A rule whose path glob matches nothing is retired too. |
| **Apply a rule only where it belongs** | Scope is inferred from the sentence (or passed explicitly): path globs, command regexes, a branch, keywords. Path rules become `.claude/rules/nsit-*.md` files with `paths:` frontmatter and are enforced only on matching files. Command rules are checked only for matching Bash commands. Everything else stays out of the way. |
| **Learn from what went wrong** | `PostToolUseFailure` stores the failed command, the real error and a signature. A later successful command in the same family — or a user correction — becomes the `fix` on the lesson; diagnostic detours such as `ls` or `cat package.json` are never mistaken for the fix. Before a matching command runs again, the lesson and its fix are injected. A retired lesson does not swallow a new identical failure. |
| **Keep the instructions clean** | Exact duplicate instruction lines are removed (with a backup), and two instruction lines that look like opposite rules are both marked `needs-review` so neither is silently enforced. Rules that apply everywhere are projected into one marked, generated block in `CLAUDE.md` (deduplicated, capped at 20). Path rules are generated per rule under `.claude/rules/`. When a rule changes, the old card is `superseded` and its line is replaced, not appended. A rule removed from an instruction file is retired. Edits keep a backup. |
| **Stop a rule being broken again** | Explicit rules (`never`, `don't touch`, `leave … alone`) block on the first attempt. Softer rules remind twice and then become a block. The block message carries the rule id, the reason, who agreed it and when, and how to retire it. |

## Install

Requirements: Claude Code 2.x and Python 3.10+ (`python3` on `PATH`). No packages
to install; only the Python standard library is used.

From this repository:

```bash
claude plugin marketplace add .          # or add the public GitHub repo
claude plugin install never-say-it-twice@never-say-it-twice
```

Or load it for one session while developing:

```bash
claude --plugin-dir ./solution
```

The challenge's `./try-plugin <folder>` uses the same mechanism: it copies the
plugin into another project and starts Claude Code with only project/local
settings, so the plugin is tested on its own.

## What it writes, and where

The plugin writes inside the *project it is used in*, never inside the plugin
directory:

```
.claude/project-memory/
  README.md                 what the folder is
  index.md                  generated overview of active and retired memory
  records/
    dec-0001-use-postgres.md
    rul-0011-checkout-freeze.md
    les-0003-vitest-config.md
  state.json                violation counters, session cursor, pending failure
  backups/                  previous CLAUDE.md / rule files before an edit
.claude/rules/
  nsit-rul-0011.md          generated path-scoped view (paths: frontmatter)
CLAUDE.md                   one marked "Project rules" block, regenerated
```

A record is a readable Markdown card:

```markdown
# RUL-0011 — Leave the checkout page alone until the redesign is merged.

- kind: rule
- status: active
- statement: Leave the checkout page alone until the redesign is merged.
- why: The new flow replaces that page.
- who: user
- when: 2026-12-05T14:03:00Z
- source: user prompt · "leave the checkout page alone until the redesign is merged"
- confidence: high
- applies.paths: ["src/pages/checkout/**"]
- expires.when: the redesign is merged
- expires.check: {"type": "branch_merged", "value": "redesign"}
- enforcement: block
- violations: 0
```

The records are the source of truth. `index.md`, `CLAUDE.md` and `.claude/rules/`
are generated views; editing them by hand is overwritten on the next sync.

## Hooks

| Event | What runs |
| --- | --- |
| `SessionStart` | Ingest `CLAUDE.md` / `.claude/rules`, check expiries, retire stale cards, regenerate views, inject the digest. |
| `UserPromptSubmit` | Capture decisions/rules/corrections from the prompt, pair a failure with its fix, recall matching memory. |
| `PreToolUse` (`Bash`, `Edit`, `Write`, `MultiEdit`, `NotebookEdit`) | Match the attempted path/command against rule scope; inject a reminder or deny. |
| `PostToolUse` | Record violations that escaped `PreToolUse`, pair the last failure with a successful retry. |
| `PostToolUseFailure` | Store a lesson with the error, command and a signature. |
| `Stop` / `SessionEnd` | Flush state and clear a stale pending failure. |

Hooks are deterministic and fast: local JSON/Markdown only, no transcript parsing
on the hot path, injected context is capped. If the engine errors it exits 0, so a
memory bug can never break a Claude Code session.

## Skills

- `/never-say-it-twice:remember` — record a nuanced decision with reason, scope and expiry.
- `/never-say-it-twice:recall` — ask what the project already decided, with provenance.
- `/never-say-it-twice:forget` — retire a rule that no longer applies, keeping its history.
- `/never-say-it-twice:review` — audit, deduplicate, retire stale rules, rewrite instructions.

The hooks do the reliable work. The skills exist so the model can add better
wording and scope when it recognises a decision that regexes would miss.

## What it will not store

A stored secret scores zero, so every field passes through a redactor before it
is written: API keys, cloud keys, GitHub/npm/Slack tokens, bearer tokens,
private-key blocks, credentials in URLs, `.env`-style assignments, emails,
home-directory paths and long high-entropy strings. Raw transcripts, file
contents and `.env` values are never stored — only statements, paths, error
signatures and short quotes.

## Simulation tests

The hook engine is tested without Claude Code:

```bash
python3 solution/scripts/test_engine.py
```

The suite builds temporary projects, feeds the same JSON the hooks receive, and
asserts the six jobs plus secret redaction, plugin shape, digest size and that no
transcript is copied. It is the fastest way to see the behaviour end to end.

## Layout

```
solution/
  .claude-plugin/plugin.json
  hooks/hooks.json
  scripts/memory.py        hook entrypoints and CLI
  scripts/scrub.py         secret/PII redaction
  scripts/test_engine.py   scenario tests
  skills/{remember,recall,forget,review}/SKILL.md
```

## Limits

- Capture is biased towards explicit signals ("remember", "we decided", "never",
  "until", "because"). A vague preference may need the `remember` skill.
- Path inference from a named area is a heuristic; pass `--paths` to be exact.
- A `until` condition that the plugin cannot check (a product launch, a human
  decision) stays `active` until the user retires it or `/review` asks.
- The plugin edits `CLAUDE.md` only inside its marked block and backs up the file
  first. Hand-written text is never rewritten unless it is the exact source line
  of a rule that changed or was removed.
