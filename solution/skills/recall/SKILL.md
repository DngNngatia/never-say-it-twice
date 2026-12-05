---
name: recall
description: Look up what this project already decided, which rules apply, and what went wrong before. Use when the user asks "why do we...", "what did we decide", "is there a rule about", or before changing an area with past decisions.
argument-hint: "[topic, folder, or command]"
---

# Recall project memory

Search the project's memory and show only what is relevant, with provenance.

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" recall "$ARGUMENTS"
```

If the user asks about retired or changed decisions, include history:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/memory.py" recall "$ARGUMENTS" --all
```

When you answer:

- Lead with the decision or rule, then its reason.
- Say who agreed it and when, and where it applies (paths, command, or everywhere).
- If a rule is marked `needs-review`, say that the code may have moved and offer
  to retire or update it.
- Never present a retired or superseded rule as current.
- Do not paste secrets; the store is already redacted, but keep answers short.

If nothing matches, say so and do not invent a rule.
