---
name: remember
description: Record a project decision, rule, or lesson so it survives future sessions. Use when the user states a rule, agrees or changes a decision, says "remember", "from now on", "until", "leave X alone", or corrects a mistake that should change future work.
argument-hint: "[what to remember]"
---

# Remember something for the project

Turn the user's statement into a durable memory card with provenance. The card
must say **what** was agreed, **why**, **who** said it, **when**, and **where it
applies**. A sentence without a reason is a worse memory: if the reason is
missing and matters, ask for it.

## Run the engine

Use the bundled engine (it is local; it makes no network calls):

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" remember \
  --kind rule \
  --statement "Use pnpm, not npm" \
  --why "CI cache and lockfile are keyed to pnpm-lock.yaml" \
  --paths "src/**" \
  --commands "\\bnpm\\b" \
  --enforcement block \
  --who user \
  --quote "we use pnpm now, npm breaks CI"
```

Fields:

- `--kind decision|rule|lesson|preference`
  - `decision` — a choice the project made ("we are going with Postgres").
  - `rule` — an instruction to follow ("never commit to main").
  - `lesson` — something that failed and how the project really works.
  - `preference` — a softer personal preference.
- `--statement` — one imperative line. No preamble.
- `--why` — the reason. Always pass it; use the user's words when possible.
- `--paths` — path globs (`src/pages/checkout/**`). Only when the rule belongs
  to a folder. Repeat the flag or pass a JSON list.
- `--commands` — regexes for commands the rule is about (`\\bnpm\\b`,
  `\\bgit\\s+commit\\b`). Only when the rule belongs to a command.
- `--branch` — a branch the rule is limited to (`main`).
- `--until` — the condition that ends the rule ("the redesign is merged",
  "v2.0 ships", "2026-12-20"). The engine retires it automatically when it can.
- `--check` — optional JSON expiry check, e.g.
  `{"type":"branch_merged","value":"release/2.0"}`.
- `--enforcement block|remind` — use `block` when the user is explicit
  ("never", "don't touch", "leave it alone"); use `remind` for softer guidance.
  A `remind` rule becomes a block after it keeps being broken.
- `--quote` — the user's exact words, so the card keeps its source.
- `--supersedes RUL-0004` — when this replaces an older rule. The engine
  retires the old card and replaces its line in `CLAUDE.md` instead of adding
  a contradictory one.
- `--json` — machine-readable result.

## Rules

1. Never pass a secret, token, `.env` value, email address or personal path.
   The engine redacts them, but do not put them in the command line.
2. Prefer one card per idea. If the engine reports `updated` or `superseded`,
   that is what should happen; do not create a second card to be safe.
3. When the user changes an existing rule, find the old id first with
   `recall` and pass `--supersedes`.
4. Tell the user the id and one-line statement after it is stored. Do not dump
   the whole card.

## Finding an old id

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" recall "<topic>"
```
