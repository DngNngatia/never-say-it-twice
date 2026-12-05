---
name: forget
description: Retire a project rule, decision or lesson that no longer applies. Use when the user says a rule is over, a condition has passed, or an agreement has changed and should stop affecting future work.
argument-hint: "[record id, e.g. RUL-0011, and why]"
---

# Forget something for the project

Retiring is not deleting: the card stays in `.claude/project-memory/records/`
with `status: retired` and the reason, so the history and provenance survive.
The rule is removed from `CLAUDE.md`, from `.claude/rules/`, and from future
recall and enforcement.

## Find the id

If the user names the rule rather than its id, search first:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" recall "<what the user said>"
```

Pick the one whose scope matches. If two rules could match, ask which one.

## Retire it

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" forget RUL-0011 \
  --reason "The checkout redesign merged on 2026-12-08; the page is live again."
```

- `--reason` should say **why it stopped applying**, not just "user asked".
- If the user is replacing it with a different rule, do not just forget it:
  record the new one with `--supersedes RUL-0011` (see the `remember` skill).
  That retires the old card and replaces its line instead of leaving a gap.
- If an instruction file line was the source, the engine removes that line too.
  Check `git diff` before you tell the user it is done.
- After running, tell the user the id, the reason, and what was removed.
