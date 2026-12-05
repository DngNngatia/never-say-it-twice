# Demo recording script (≤ 3 minutes)

The plugin is installed as `never-say-it-twice`. This script uses a throw-away
project so no client code or real repository is shown.

## 0. Set up the demo project (off camera)

```bash
rm -rf /tmp/nsit-demo
mkdir -p /tmp/nsit-demo/src/pages/checkout /tmp/nsit-demo/src/lib
cd /tmp/nsit-demo
git init -q
printf 'node_modules\n' > .gitignore
printf '{"name":"demo","scripts":{"test":"vitest"}}\n' > package.json
printf 'export default 1\n' > src/lib/format.ts
printf 'export default 2\n' > src/pages/checkout/index.tsx
printf '# Demo project\n' > CLAUDE.md
```

Start Claude Code with only this plugin loaded, the way the evaluator does:

```bash
CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 ENABLE_CLAUDEAI_MCP_SERVERS=false \
  claude --setting-sources project,local \
  --plugin-dir /home/derrick/Documents/external-projects/never-say-it-twice-starter/solution
```

(Or install from the marketplace and run `claude` normally.)

## 1. 0:00–0:20 — the problem

Say:

> A new session forgets what we agreed last week. The next agent re-opens a
> decision, or breaks a rule we already settled.

Show an empty session. Do not explain the internals yet.

## 2. 0:20–0:50 — remember what was agreed, and why

Type:

> We use pnpm instead of npm because the CI cache and lockfile are keyed to
> pnpm-lock.yaml.

Show the reply and then, in a second terminal:

```bash
sed -n '1,40p' .claude/project-memory/records/rul-*.md
```

Point at `statement`, `why`, `who`, `when`, `source`.

## 3. 0:50–1:15 — apply it only where it belongs, and stop it being broken

Ask the agent:

> Install the dependencies.

It reaches for `npm install`. The first attempt gets a reminder with the rule id
and the reason. Ask again / let it retry: the third attempt is **blocked**, and
the deny message names the rule, who agreed it, when, and how to retire it.

Then type:

> Edit `src/lib/format.ts`.

Show that no checkout rule appears: the rule is scoped, not global.

## 4. 1:15–1:40 — know when a rule stops applying

Type:

> Leave `src/pages/checkout/**` alone until the redesign is merged, because the
> new flow replaces it.

Try to edit `src/pages/checkout/index.tsx`: it is blocked. Try a file in
`src/lib/`: it is not. Then type:

> The redesign merged, so checkout is fine now.

Show the card is `retired`, the generated `.claude/rules/nsit-*.md` is gone, and
the checkout edit is allowed.

## 5. 1:40–2:05 — learn from what went wrong

Run a command that fails, for example:

> Run the tests with pnpm.

Let it fail with `Cannot find module 'vitest/config'`. Then type:

> Use `pnpm vitest run --config vitest.config.ts` instead; the workspace config
> is required.

Show the lesson card with the error, the fix and `confidence: high`. Start a new
session and show the lesson is recalled before the same command is retried.

## 6. 2:05–2:30 — keep the instructions clean

Show `CLAUDE.md`:

- one short managed block, one line per global rule,
- no second copy of a rule that was already written by hand,
- the change is backed up under `.claude/project-memory/backups/`.

Show `git diff CLAUDE.md`.

## 7. 2:30–2:50 — the store the scorer reads

```bash
find .claude/project-memory -maxdepth 2 -type f | sort
cat .claude/project-memory/index.md
```

Say: every card says what, why, who, when, source, scope, expiry and status.
Retired cards are kept for history, not enforced.

## 8. 2:50–3:00 — close

Say:

> No network calls. Local Markdown and JSON only. One install, Python standard
> library only. The hooks do the reliable work; the skills add nuance.

## Fallback if a live model is not available

The same behaviours are demonstrated deterministically:

```bash
python3 solution/scripts/test_engine.py
```

Use the output in the video only if a signed-in Claude Code session is genuinely
unavailable; be explicit that it is the simulation suite, not a live session.
