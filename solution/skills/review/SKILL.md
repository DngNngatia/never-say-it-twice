---
name: review
description: Audit the project's memory and instructions. Use when the user asks to clean up CLAUDE.md, retire stale rules, remove duplicates, or review what the project has learned.
argument-hint: "[optional focus]"
---

# Review and clean the project's memory

Run the engine's audit first. It ingests instruction files, retires rules whose
condition has passed or whose paths no longer exist, merges duplicates, and
regenerates `CLAUDE.md` and `.claude/rules/`:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" review
```

Then act on the report:

1. **Needs review** — read the code or run the command the rule mentions.
   - If it is still true, update the card with `remember ... --supersedes <id>`.
   - If it is false, retire it with `forget <id> --reason "..."`.
2. **Duplicates** — the engine merges exact duplicates. If two active rules
   still contradict, keep the newer one and pass `--supersedes` with the old id.
3. **Instruction files** — the managed block in `CLAUDE.md` is regenerated
   from active global rules. Do not add a second copy by hand. Path-scoped
   rules live in `.claude/rules/nsit-*.md` and are generated too.
4. **Keep it short** — if the managed block is long, retire rules that no
   longer matter instead of rewording them.

Finally, show the user:

- what changed (ids and one-line reasons),
- what you retired and why,
- anything you could not resolve.

Do not edit files under `.claude/project-memory/records/` by hand; use the
engine so provenance and projections stay consistent.
