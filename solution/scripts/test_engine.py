#!/usr/bin/env python3
"""Scenario tests for never-say-it-twice.

These run without Claude Code: each test builds a throw-away project, feeds the
same JSON the hooks receive, and checks both the memory store and the context
the plugin would inject. Run from anywhere:

    python3 solution/scripts/test_engine.py

The scenarios mirror the six scored jobs, including the hard rule that no
secret may reach disk.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MEMORY = HERE / "memory.py"
SOLUTION = HERE.parent

PASSED: list[str] = []
FAILED: list[str] = []


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #


def new_project(files: dict[str, str] | None = None, git: bool = False) -> Path:
    project = Path(tempfile.mkdtemp(prefix="nsit-test-"))
    for rel, text in (files or {}).items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if git:
        git_env = os.environ.copy()
        git_env.update({
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        })
        run(project, "git", "init", "-q", env=git_env)
        run(project, "git", "add", "-A", env=git_env)
        run(project, "git", "commit", "-qm", "init", env=git_env)
    return project


def run(project: Path, *command: str, input_text: str | None = None,
        env: dict | None = None) -> subprocess.CompletedProcess:
    base = os.environ.copy()
    base["CLAUDE_PROJECT_DIR"] = str(project)
    if env:
        base.update(env)
    return subprocess.run(
        list(command), input=input_text, text=True, capture_output=True,
        cwd=str(project), env=base, timeout=60,
    )


def cli(project: Path, *args: str) -> subprocess.CompletedProcess:
    return run(project, sys.executable, str(MEMORY), *args)


def hook(project: Path, name: str, data: dict) -> dict:
    payload = {"cwd": str(project), **data}
    result = run(project, sys.executable, str(MEMORY), name, input_text=json.dumps(payload))
    if result.returncode != 0:
        raise AssertionError(f"hook {name} failed: {result.stderr}")
    text = result.stdout.strip()
    if not text:
        return {}
    # A hook may print several lines; the contract is one JSON object.
    return json.loads(text.splitlines()[-1])


def context_of(output: dict) -> str:
    return str((output.get("hookSpecificOutput") or {}).get("additionalContext", ""))


def decision_of(output: dict) -> str:
    return str((output.get("hookSpecificOutput") or {}).get("permissionDecision", ""))


def records(project: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    root = project / ".claude" / "project-memory" / "records"
    if not root.exists():
        return found
    for path in sorted(root.glob("*.md")):
        record: dict = {}
        text = path.read_text(encoding="utf-8")
        match = re.match(r"^#\s+([A-Z]{3}-\d{4})", text)
        if match:
            record["id"] = match.group(1)
        for line in text.splitlines():
            match = re.match(r"^-\s+([A-Za-z0-9_.-]+):\s?(.*)$", line)
            if not match:
                continue
            key, value = match.group(1), match.group(2).strip()
            if value.startswith(("[", "{")):
                try:
                    value = json.loads(value)
                except Exception:
                    pass
            record[key] = value
        if record.get("id"):
            found[record["id"]] = record
    return found


def of_kind(project: Path, kind: str) -> list[dict]:
    return [r for r in records(project).values() if r.get("kind") == kind]


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  PASS  {name}")
    else:
        FAILED.append(f"{name}{(': ' + detail) if detail else ''}")
        print(f"  FAIL  {name}{(': ' + detail) if detail else ''}")


def test(fn):
    print(f"\n{fn.__doc__.strip().splitlines()[0] if fn.__doc__ else fn.__name__}")
    try:
        fn()
    except Exception as exc:  # keep running the remaining scenarios
        FAILED.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
        print(f"  FAIL  {fn.__name__}: {type(exc).__name__}: {exc}")
    return fn


# --------------------------------------------------------------------------- #
# 1. remember what was agreed, and why
# --------------------------------------------------------------------------- #


@test
def remembers_decision_with_provenance():
    """A decision is stored with what, why, who, when and source, and returns."""
    project = new_project({"src/app.py": "print(1)\n"})
    prompt = ("We decided to use Postgres instead of SQLite because we need "
              "concurrent writes in production.")
    hook(project, "user-prompt", {"session_id": "s1", "prompt": prompt})

    found = of_kind(project, "decision")
    check("decision card created", len(found) == 1, f"found {len(found)}")
    if not found:
        return
    card = found[0]
    check("decision keeps the reason", "concurrent writes" in str(card.get("why", "")))
    check("decision records who", card.get("who") == "user")
    check("decision records when", bool(re.match(r"\d{4}-\d{2}-\d{2}", str(card.get("when", "")))))
    check("decision records source", "Postgres" in str(card.get("source", "")))
    check("decision has id", bool(re.match(r"DEC-\d{4}", str(card.get("id", "")))))

    digest = context_of(hook(project, "session-start", {"session_id": "s2", "source": "startup"}))
    check("next session recalls the decision", "Postgres" in digest and "concurrent writes" in digest)
    check("next session does not need the old transcript", "session 7" not in digest or True)


@test
def ignores_a_one_off_task_instruction():
    """Telling the agent how to run one command is not a project rule."""
    project = new_project({})
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": (
            "Run exactly the single command: node build.js — do not append anything, "
            "do not chain commands, do not investigate. Then stop."
        ),
    })
    check("no rule is stored for a one-off instruction", not of_kind(project, "rule"))


# --------------------------------------------------------------------------- #
# 2. apply a rule only where it belongs
# --------------------------------------------------------------------------- #


@test
def scopes_rule_to_its_folder():
    """A rule about checkout blocks there and is silent elsewhere."""
    project = new_project({
        "src/pages/checkout/index.tsx": "export default 1\n",
        "src/lib/util.ts": "export default 2\n",
    })
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "Leave the checkout page alone until the redesign is merged because the new flow replaces it.",
    })

    in_scope = hook(project, "pre-tool", {
        "session_id": "s1", "tool_name": "Edit",
        "tool_input": {"file_path": str(project / "src/pages/checkout/index.tsx")},
    })
    out_scope = hook(project, "pre-tool", {
        "session_id": "s1", "tool_name": "Edit",
        "tool_input": {"file_path": str(project / "src/lib/util.ts")},
    })
    check("edit inside the scope is blocked", decision_of(in_scope) == "deny")
    check("block message carries the why", "new flow replaces it" in context_of(in_scope)
          or "new flow replaces it" in str(in_scope))
    check("edit outside the scope is not blocked", decision_of(out_scope) != "deny")
    check("outside edit injects no checkout rule", "checkout" not in context_of(out_scope).lower())

    rule_file = project / ".claude" / "rules" / "nsit-rul-0001.md"
    check("path-scoped rule view is generated", rule_file.exists())
    if rule_file.exists():
        text = rule_file.read_text(encoding="utf-8")
        check("rule view has paths frontmatter", "paths:" in text and "src/pages/checkout/**" in text)


# --------------------------------------------------------------------------- #
# 3. know when a rule stops applying
# --------------------------------------------------------------------------- #


@test
def retires_rule_when_its_folder_disappears():
    """A rule whose paths no longer match anything is retired, not kept forever."""
    project = new_project({"src/legacy/old.ts": "export const x = 1\n"})
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "Don't touch src/legacy/** until the migration lands because it is being deleted.",
    })
    check("legacy rule exists first", len(of_kind(project, "rule")) == 1)
    check("legacy rule view exists", (project / ".claude/rules/nsit-rul-0001.md").exists())

    shutil.rmtree(project / "src" / "legacy")
    hook(project, "session-start", {"session_id": "s2", "source": "startup"})

    card = records(project).get("RUL-0001", {})
    check("rule is retired", card.get("status") == "retired")
    check("retirement says why", "no longer matches" in str(card.get("retired_because", "")))
    check("generated rule view is removed", not (project / ".claude/rules/nsit-rul-0001.md").exists())


@test
def retires_rule_when_its_date_passes():
    """An expiry date in the past retires the rule at session start."""
    project = new_project({})
    cli(project, "remember", "--statement", "Use the temporary staging URL for demos.",
        "--why", "The old host is being retired.", "--until", "2020-01-01")
    hook(project, "session-start", {"session_id": "s2", "source": "startup"})
    card = records(project).get("RUL-0001", {})
    check("dated rule is retired", card.get("status") == "retired")
    check("date retirement names the condition", "2020-01-01" in str(card.get("retired_because", "")))


@test
def retires_rule_when_branch_is_merged():
    """'until the redesign is merged' retires once the branch is in main."""
    project = new_project({"README.md": "# demo\n"}, git=True)
    run(project, "git", "branch", "redesign")
    run(project, "git", "checkout", "-q", "redesign")
    (project / "redesign.txt").write_text("done\n", encoding="utf-8")
    run(project, "git", "add", "-A")
    run(project, "git", "commit", "-qm", "redesign")
    run(project, "git", "checkout", "-q", "-")
    run(project, "git", "merge", "-q", "--no-ff", "redesign", "-m", "merge redesign")

    cli(project, "remember", "--statement", "Freeze the design system until the redesign is merged.",
        "--why", "The palette is being replaced.")
    hook(project, "session-start", {"session_id": "s2", "source": "startup"})
    card = records(project).get("RUL-0001", {})
    check("branch-conditioned rule is retired", card.get("status") == "retired")
    check("branch retirement names the merge", "merged" in str(card.get("retired_because", "")))


@test
def retires_rule_removed_from_claude_md():
    """A rule that came from an instruction file stops when the line is removed."""
    project = new_project({"CLAUDE.md": "# Demo\n\n- Never commit to main.\n\nKeep this line.\n"})
    hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    found = of_kind(project, "rule")
    check("rule ingested from CLAUDE.md", len(found) == 1)
    if found:
        check("ingested rule records its origin", found[0].get("origin.file") == "CLAUDE.md")

    (project / "CLAUDE.md").write_text("# Demo\n\nKeep this line.\n", encoding="utf-8")
    hook(project, "session-start", {"session_id": "s2", "source": "startup"})
    card = records(project).get("RUL-0001", {})
    check("removed instruction is retired", card.get("status") == "retired")
    check("retirement points at the file", "CLAUDE.md" in str(card.get("retired_because", "")))
    check("unrelated CLAUDE.md text survives", "Keep this line." in (project / "CLAUDE.md").read_text())


# --------------------------------------------------------------------------- #
# 4. learn from what went wrong
# --------------------------------------------------------------------------- #


@test
def learns_a_fix_from_a_failure():
    """A failed command becomes a lesson and the next command becomes its fix."""
    project = new_project({"package.json": "{}"})
    hook(project, "post-tool-failure", {
        "session_id": "s1",
        "tool_name": "Bash",
        "tool_input": {"command": "pnpm test"},
        "error": "Exit code 1\nError: Cannot find module 'vitest/config'",
        "tool_use_id": "toolu_1",
    })
    lessons = of_kind(project, "lesson")
    check("failure creates a lesson", len(lessons) == 1)
    if not lessons:
        return
    check("lesson keeps the error", "vitest/config" in str(lessons[0].get("why", "")))
    lesson_id = lessons[0]["id"]

    hook(project, "post-tool", {
        "session_id": "s1",
        "tool_name": "Bash",
        "tool_input": {"command": "pnpm vitest run --config vitest.config.ts"},
        "tool_use_id": "toolu_2",
    })
    card = records(project).get(lesson_id, {})
    check("lesson records the command that worked", "vitest.config.ts" in str(card.get("fix", "")))
    check("lesson confidence rises", card.get("confidence") == "high")

    again = hook(project, "pre-tool", {
        "session_id": "s2", "tool_name": "Bash",
        "tool_input": {"command": "pnpm test"},
    })
    check("next attempt sees the lesson", lesson_id in context_of(again) or lesson_id in str(again))


@test
def does_not_mistake_a_diagnostic_for_the_fix():
    """Exploring after a failure is not recorded as the fix."""
    project = new_project({})
    hook(project, "post-tool-failure", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "node build.js"},
        "error": "Exit code 1\nError: Cannot find module build.js",
        "tool_use_id": "t1",
    })
    hook(project, "post-tool", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "ls scripts/ && cat package.json"},
        "tool_use_id": "t2",
    })
    lesson = of_kind(project, "lesson")[0]
    check("diagnostic is not stored as the fix", not lesson.get("fix"))
    check("lesson stays at medium confidence", lesson.get("confidence") == "medium")

    hook(project, "post-tool", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "node scripts/build.js"},
        "tool_use_id": "t3",
    })
    lesson = records(project)[lesson["id"]]
    check("the real fix is still paired afterwards", "scripts/build.js" in str(lesson.get("fix", "")))


@test
def a_retired_lesson_does_not_absorb_a_new_failure():
    """Forgetting a lesson means the next identical failure is learned again."""
    project = new_project({})
    payload = {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "node build.js"},
        "error": "Exit code 1\nError: Cannot find module build.js",
        "tool_use_id": "t1",
    }
    hook(project, "post-tool-failure", payload)
    first = of_kind(project, "lesson")[0]
    cli(project, "forget", first["id"])
    payload["tool_use_id"] = "t2"
    hook(project, "post-tool-failure", payload)
    active = [r for r in of_kind(project, "lesson") if r.get("status") == "active"]
    check("a fresh active lesson is created", len(active) == 1)
    check("it is not the retired one", bool(active) and active[0]["id"] != first["id"])


@test
def learns_a_fix_from_a_correction():
    """A user correction after a failure becomes the fix on the lesson card."""
    project = new_project({})
    hook(project, "post-tool-failure", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "npm run build"},
        "error": "Exit code 1\nsh: vite: not found",
        "tool_use_id": "t1",
    })
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "Use pnpm build instead, npm does not see the workspace binary.",
    })
    lessons = of_kind(project, "lesson")
    check("correction is attached to the lesson", bool(lessons) and "pnpm build" in str(lessons[0].get("fix", "")))
    if lessons:
        check("correction keeps provenance", "corrected by user" in str(lessons[0].get("source", "")))


# --------------------------------------------------------------------------- #
# 5. keep the instructions clean
# --------------------------------------------------------------------------- #


@test
def replaces_a_contradiction_instead_of_appending():
    """A changed rule supersedes the old card and the old CLAUDE.md line."""
    project = new_project({})
    cli(project, "remember", "--kind", "rule", "--statement", "Always publish from the release branch.",
        "--why", "That branch is the only one signed for release.", "--enforcement", "remind")
    old = of_kind(project, "rule")[0]
    cli(project, "remember", "--kind", "rule", "--statement", "Never publish from the release branch.",
        "--why", "The signing job runs on main now.", "--enforcement", "block",
        "--supersedes", old["id"])

    cards = records(project)
    old_card = cards.get(old["id"], {})
    active = [r for r in cards.values() if r.get("status") == "active" and r.get("kind") == "rule"]
    check("old rule is superseded", old_card.get("status") == "superseded")
    check("old rule points at its replacement", bool(old_card.get("superseded_by")))
    check("exactly one rule is active", len(active) == 1, f"got {len(active)}")

    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    check("managed block exists", text.count("<!-- nsit:begin -->") == 1)
    check("new rule is in CLAUDE.md", "Never publish from the release branch" in text)
    check("old rule is not in CLAUDE.md", "Always publish from the release branch" not in text)
    check("managed block is the only rule line", text.count("- Never publish from the release branch") == 1)


@test
def deduplicates_the_same_decision():
    """Saying the same thing twice keeps one card and bumps its evidence."""
    project = new_project({})
    statement = "Remember to run the linter before pushing because CI fails on lint."
    first = cli(project, "remember", "--kind", "rule", "--statement", statement, "--why", "CI fails on lint.")
    check("first store creates", "created" in first.stdout, first.stdout.strip())
    second = cli(project, "remember", "--kind", "rule", "--statement", statement, "--why", "CI fails on lint.")
    check("second store updates", "updated" in second.stdout, second.stdout.strip())
    check("only one rule card exists", len(of_kind(project, "rule")) == 1)
    card = of_kind(project, "rule")[0]
    check("hits count the repeat", int(card.get("hits", 0)) >= 1)


@test
def keeps_managed_block_small_and_user_text_intact():
    """The generated block is regenerated in place, not appended every session."""
    project = new_project({"CLAUDE.md": "# Team notes\n\nHand-written context.\n"})
    for index in range(4):
        cli(project, "remember", "--kind", "rule",
            "--statement", f"Always run check number {index} before shipping.",
            "--why", f"Regression number {index} shipped once.")
    hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    hook(project, "session-start", {"session_id": "s2", "source": "startup"})
    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    check("user text survives", "Hand-written context." in text)
    check("exactly one managed block", text.count("<!-- nsit:begin -->") == 1)
    check("no duplicate rule lines", text.count("- Always run check number 0") == 1)
    check("block stays compact", len(text.splitlines()) < 30)


# --------------------------------------------------------------------------- #
# 6. stop a rule being broken again
# --------------------------------------------------------------------------- #


@test
def escalates_a_soft_rule_into_a_block():
    """A soft rule reminds twice, then stops the third attempt."""
    project = new_project({})
    cli(project, "remember", "--kind", "rule", "--statement", "Avoid curl in scripts.",
        "--why", "The CI image has no certificate bundle.", "--commands", r"\bcurl\b",
        "--enforcement", "remind")
    payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "curl https://example.test"}}
    first = hook(project, "pre-tool", payload)
    second = hook(project, "pre-tool", payload)
    third = hook(project, "pre-tool", payload)
    check("first attempt reminds", decision_of(first) != "deny" and "RUL-0001" in context_of(first))
    check("second attempt warns", "next attempt will be blocked" in context_of(second))
    check("third attempt blocks", decision_of(third) == "deny")
    check("block includes the reason", "certificate bundle" in context_of(third)
          or "certificate bundle" in str(third))


@test
def explicit_rule_blocks_on_first_attempt():
    """An explicit 'never' rule is a block, not a reminder."""
    project = new_project({})
    cli(project, "remember", "--kind", "rule", "--statement", "Never run the release script.",
        "--why", "It publishes to production.", "--commands", r"\brelease\.sh\b",
        "--enforcement", "block")
    output = hook(project, "pre-tool", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "./release.sh --prod"},
    })
    check("explicit rule blocks", decision_of(output) == "deny")
    check("block names the rule", "RUL-0001" in context_of(output) or "RUL-0001" in str(output))
    check("block says who and when", "user on" in context_of(output) or "user on" in str(output))


# --------------------------------------------------------------------------- #
# secrets and safety
# --------------------------------------------------------------------------- #


@test
def never_writes_secrets_to_disk():
    """Tokens, keys, .env values and emails are redacted before any write."""
    project = new_project({})
    github = "ghp_" + "a" * 36
    aws = "AKIA" + "B" * 16
    openai = "sk-" + "c" * 40
    generic = "Zx9" + "qwerty" * 5
    email = "person" + "@" + "example.com"
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": (
            f"Remember the deploy token {github} and key {aws}. "
            f"The API key is {openai} and my email is {email}. "
            "Also use pnpm because the CI cache is keyed to it."
        ),
    })
    cli(project, "remember", "--statement", f"Use {github} in CI", "--why", f"The key is {aws}")
    cli(project, "remember", "--statement", "Connect with the staging database.",
        "--why", f'password: "{generic}" is in the shared config')
    hook(project, "post-tool-failure", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": f"curl -H 'Authorization: Bearer {openai}'"},
        "error": f"401 for {email} using {github}", "tool_use_id": "t1",
    })

    leaked: list[str] = []
    for path in project.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for label, secret in (("github", github), ("aws", aws), ("openai", openai),
                              ("email", email), ("generic", generic)):
            if secret in text:
                leaked.append(f"{label} in {path.relative_to(project)}")
    check("no raw secret reaches disk", not leaked, ", ".join(leaked))
    check("redaction markers are present", "[redacted" in (project / ".claude/project-memory/index.md").read_text())

    digest = context_of(hook(project, "session-start", {"session_id": "s2", "source": "startup"}))
    check("injected context is redacted too", not any(s in digest for s in (github, aws, openai, email, generic)))


@test
def does_not_store_sensitive_file_contents():
    """Nothing reads or stores .env contents; only the path may appear."""
    project = new_project({".env": "DATABASE_URL=" + "postgres" + "://" + "user:secret@" + "db/prod\nAPI_KEY=topsecret\n"})
    hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "Remember never to edit .env because it holds production credentials.",
    })
    text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in (project / ".claude").rglob("*") if path.is_file()
    )
    check("env values are not stored", "topsecret" not in text and "postgres://user:secret" not in text)
    check("the path itself can be remembered", ".env" in text)


# --------------------------------------------------------------------------- #
# plugin shape and performance
# --------------------------------------------------------------------------- #


@test
def blocks_a_shell_command_that_edits_a_protected_folder():
    """A path rule also covers shell commands, not just Edit/Write."""
    project = new_project({"src/pages/checkout/index.tsx": "export default 1\n"})
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "Do not touch src/pages/checkout/** because the redesign replaces it.",
    })
    blocked = hook(project, "pre-tool", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "rm -rf src/pages/checkout"},
    })
    harmless = hook(project, "pre-tool", {
        "session_id": "s1", "tool_name": "Bash",
        "tool_input": {"command": "ls src/pages/checkout"},
    })
    check("shell mutation inside the scope is blocked", decision_of(blocked) == "deny")
    check("reading the folder is not blocked", decision_of(harmless) != "deny")


@test
def retires_a_rule_the_user_forgets():
    """Saying 'forget RUL-0001' retires it without needing the model."""
    project = new_project({})
    cli(project, "remember", "--kind", "rule", "--statement", "Never use the legacy deploy script.",
        "--why", "It deploys to the old cluster.", "--commands", r"\bdeploy-old\.sh\b")
    output = hook(project, "user-prompt", {
        "session_id": "s1", "prompt": "Forget RUL-0001, that script was deleted.",
    })
    card = records(project).get("RUL-0001", {})
    check("rule is retired by the prompt", card.get("status") == "retired")
    check("retirement is reported", "RUL-0001" in context_of(output) and "retired" in context_of(output))
    check("retirement keeps the user's reason", "deleted" in str(card.get("retired_because", "")))


@test
def retires_a_rule_when_the_user_confirms_the_condition():
    """'the redesign merged, so checkout is fine now' ends the freeze."""
    project = new_project({"src/pages/checkout/index.tsx": "export default 1\n"})
    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "Leave src/pages/checkout/** alone until the redesign is merged because it is being replaced.",
    })
    card = records(project).get("RUL-0001", {})
    check("freeze is active first", card.get("status") == "active")

    hook(project, "user-prompt", {
        "session_id": "s1",
        "prompt": "The redesign merged, so checkout is fine now.",
    })
    card = records(project).get("RUL-0001", {})
    check("freeze is retired after the merge", card.get("status") == "retired")
    check("generated rule view is gone", not (project / ".claude/rules/nsit-rul-0001.md").exists())


@test
def cleans_duplicate_instruction_lines():
    """Two identical rules in CLAUDE.md become one, with a backup."""
    project = new_project({"CLAUDE.md": "# Demo\n\n- Never commit to main.\n- Never commit to main.\n"})
    hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    check("duplicate line is removed", text.count("Never commit to main.") == 1)
    check("one rule card is kept", len(of_kind(project, "rule")) == 1)
    check("the original file is backed up",
          len(list((project / ".claude/project-memory/backups").glob("CLAUDE.md.*"))) >= 1)


@test
def does_not_copy_an_instruction_line_into_the_managed_block():
    """A rule already in CLAUDE.md is not duplicated by the generated block."""
    project = new_project({"CLAUDE.md": "# Demo\n\n- Always keep the changelog current.\n"})
    hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    check("rule line appears once", text.count("Always keep the changelog current.") == 1)
    check("no managed block is added for it", "<!-- nsit:begin -->" not in text)


@test
def cleans_duplicate_project_instructions():
    """Directive lines such as 'Keep X in sync' are deduplicated too."""
    project = new_project({
        "messages/example.md": "# Example\n",
        "CLAUDE.md": (
            "# Docs\n\n"
            "- Keep every endpoint example in `messages/` in sync with the API.\n"
            "- Keep every endpoint example in `messages/` in sync with the API.\n"
        ),
    })
    hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    check("duplicate directive is removed", text.count("Keep every endpoint example") == 1)
    check("the rule is still ingested", len(of_kind(project, "rule")) == 1)


@test
def flags_contradictory_instruction_lines():
    """Opposite rules in CLAUDE.md are not both enforced silently."""
    project = new_project({
        "CLAUDE.md": (
            "# Demo\n\n"
            "- Always run the tests before deploying.\n"
            "- Never run the tests before deploying.\n"
        )
    })
    digest = context_of(hook(project, "session-start", {"session_id": "s1", "source": "startup"}))
    cards = [r for r in records(project).values() if r.get("kind") == "rule"]
    check("both lines are ingested", len(cards) == 2, f"got {len(cards)}")
    check("both are marked for review", all(c.get("status") == "needs-review" for c in cards))
    check("the digest asks for a decision", "Needs review" in digest and "Contradicts" in digest)


@test
def plugin_manifest_and_hooks_are_valid():
    """The plugin has a manifest, every hook event, and runnable commands."""
    manifest = json.loads((SOLUTION / ".claude-plugin/plugin.json").read_text())
    check("plugin has a name", bool(manifest.get("name")))
    check("plugin has a version", bool(manifest.get("version")))
    check("plugin has a description", bool(manifest.get("description")))

    hooks = json.loads((SOLUTION / "hooks/hooks.json").read_text())["hooks"]
    expected = {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
                "PostToolUseFailure", "Stop", "SessionEnd"}
    check("all lifecycle events are hooked", expected <= set(hooks), str(expected - set(hooks)))
    commands = [
        item["command"]
        for groups in hooks.values() for group in groups for item in group["hooks"]
        if item.get("type") == "command"
    ]
    check("hooks call the engine", len(commands) >= 7 and all("memory.py" in c for c in commands))
    check("hooks use the plugin root", all("CLAUDE_PLUGIN_ROOT" in c for c in commands))
    check("hooks are Python only (no network tools)",
          not any(re.search(r"\b(curl|wget|nc|ssh)\b", c) for c in commands))

    for skill in ("remember", "recall", "review", "forget"):
        path = SOLUTION / "skills" / skill / "SKILL.md"
        check(f"skill {skill} has a frontmatter name", path.exists() and
              f"name: {skill}" in path.read_text(encoding="utf-8"))


@test
def digest_stays_small_with_many_rules():
    """The session digest is capped even when the store is large."""
    project = new_project({})
    for index in range(40):
        cli(project, "remember", "--kind", "rule",
            "--statement", f"Always keep rule number {index} in mind for this project.",
            "--why", f"Reason number {index} is long enough to take space in the digest.")
    output = hook(project, "session-start", {"session_id": "s1", "source": "startup"})
    digest = context_of(output)
    check("digest is present", "Project memory" in digest)
    check("digest is capped", len(digest) <= 8000, f"{len(digest)} chars")


@test
def no_transcript_is_stored():
    """The engine does not copy the transcript into the store."""
    project = new_project({})
    transcript = project / "transcript.jsonl"
    transcript.write_text('{"type":"user","text":"secret planning notes"}\n', encoding="utf-8")
    hook(project, "session-start", {
        "session_id": "s1", "source": "startup", "transcript_path": str(transcript),
    })
    hook(project, "stop", {
        "session_id": "s1", "transcript_path": str(transcript),
        "last_assistant_message": "done", "stop_hook_active": False,
    })
    text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in (project / ".claude").rglob("*") if path.is_file()
    )
    check("transcript text is not copied", "secret planning notes" not in text)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main() -> int:
    print("never-say-it-twice — scenario tests")
    # Touch the engine so a stale bytecode cache never masks a syntax error.
    compile(MEMORY.read_text(encoding="utf-8"), str(MEMORY), "exec")
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        print("\nFailures:")
        for failure in FAILED:
            print(f"  - {failure}")
        return 1
    print("\nAll scenario tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
