#!/usr/bin/env python3
"""never-say-it-twice — a project memory engine for Claude Code.

The plugin has two halves:

* deterministic hooks (this file) that always capture, recall, retire and block;
* small skills that let the main model add nuance when it recognises a decision.

Nothing here talks to the network. Everything lives in the project:

    .claude/project-memory/records/*.md   one provenance-rich card per memory
    .claude/project-memory/index.md       compact human/model index
    .claude/project-memory/state.json     counters and cursors
    .claude/rules/nsit-*.md               generated path-scoped rule views
    CLAUDE.md                             one managed, deduplicated block
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scrub import is_sensitive_path, safe_relative, scrub, scrub_obj, scrub_record  # noqa: E402

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

KIND_PREFIX = {"decision": "DEC", "rule": "RUL", "lesson": "LES", "preference": "PRF"}
PREFIX_KIND = {v: k for k, v in KIND_PREFIX.items()}
ACTIVE = "active"
NEEDS_REVIEW = "needs-review"
RETIRED = "retired"
SUPERSEDED = "superseded"

CARD_ORDER = [
    "kind", "status", "statement", "why", "who", "when", "source", "confidence",
    "applies.paths", "applies.commands", "applies.keywords", "applies.branch",
    "applies.tools", "expires.when", "expires.check", "enforcement",
    "violations", "attempts", "hits", "last_seen", "supersedes",
    "superseded_by", "retired_because", "origin", "origin.file", "origin.line",
    "origin.line_text", "source_key", "signature", "fix",
]

BLOCK_MARKERS = ("<!-- nsit:begin -->", "<!-- nsit:end -->")
GENERATED_RULE_PREFIX = "nsit-"
MAX_DIGEST = 7000

STOPWORDS = set(
    """a an the and or but if then than that this these those to of in on at for
    with from by as is are was were be been being it its we i you they he she
    them us our your my me do does did done can could should would will just
    really please now also not no yes use using used make made get got have has
    had about into over under again further once here there when where why how
    all any both each few more most other some such only own same so too very
    """.split()
)

GIT_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "dist", "build", "target",
    ".next", ".nuxt", "coverage", ".cache", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".idea", ".vscode", "vendor", ".terraform",
}

COMMAND_WORDS = (
    "npm", "pnpm", "yarn", "bun", "npx", "git", "pytest", "jest", "vitest",
    "make", "cargo", "go", "docker", "docker-compose", "kubectl", "terraform",
    "python", "python3", "pip", "pip3", "uv", "poetry", "gh", "rails", "rake",
    "bundle", "mvn", "gradle", "dotnet", "php", "composer", "deno",
)

# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().replace(microsecond=0).isoformat().replace("+00:00", "Z")


def today_iso() -> str:
    return now_utc().date().isoformat()


def parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def slugify(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (s[:limit].rstrip("-") or "memory")


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".nsit-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")


def hook_output(event: str, **fields) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, **fields}}


def read_hook_input() -> dict:
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


def project_from(data: dict) -> Path:
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()).resolve()


def run_git(project: Path, *args: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(project), *args],
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def shield(text: str, limit: int = 10000) -> str:
    """Scrub and cap a string that is about to enter Claude's context."""
    out = scrub(text)
    if len(out) > limit:
        out = out[: limit - 20].rstrip() + "\n[truncated]"
    return out


def one_line(text: object, limit: int = 0) -> str:
    """Collapse whitespace so a stored newline cannot break a card or digest."""
    out = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit and len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    return out


# --------------------------------------------------------------------------- #
# text analysis
# --------------------------------------------------------------------------- #


def stem(word: str) -> str:
    for suffix in ("ing", "ers", "ies", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9_][a-z0-9_.-]*", scrub(text).lower())
    out = []
    for word in words:
        word = word.strip("._-")
        if len(word) < 3 or word in STOPWORDS:
            continue
        out.append(stem(word))
    return out


def token_set(text: str) -> set[str]:
    return set(tokens(text))


def similarity(a: str, b: str) -> float:
    left, right = token_set(a), token_set(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def normalize_statement(text: str) -> str:
    s = str(text or "").strip()
    s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", s)
    s = re.sub(r"^(?:please\s+)?(?:remember|note|keep in mind)(?:\s+that)?[:\s]+", "", s, flags=re.I)
    s = re.sub(r"^(?:from now on|going forward)[,:\s]+", "", s, flags=re.I)
    s = re.sub(r"^(?:the\s+)?rule\s+is[,:\s]+", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.strip(" \t\"'`")
    if s and s[-1] not in ".!?":
        s += "."
    return s


def has_negation(text: str) -> bool:
    return bool(re.search(r"\b(?:never|not|don'?t|do not|must not|no longer|avoid|stop)\b", text, re.I))


def json_list(value) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()]
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("["):
            try:
                return [str(v) for v in json.loads(raw)]
            except Exception:
                pass
        return [part.strip() for part in raw.split(",") if part.strip()]
    return [str(value)]


def rec_paths(rec: dict) -> list[str]:
    return json_list(rec.get("applies.paths"))


def rec_commands(rec: dict) -> list[str]:
    return json_list(rec.get("applies.commands"))


def rec_keywords(rec: dict) -> list[str]:
    return json_list(rec.get("applies.keywords"))


def is_global(rec: dict) -> bool:
    return not rec_paths(rec) and not rec_commands(rec)


def record_kind(rec: dict) -> str:
    return str(rec.get("kind") or PREFIX_KIND.get(str(rec.get("id", "")).split("-")[0], "decision"))


# --------------------------------------------------------------------------- #
# project files and glob matching
# --------------------------------------------------------------------------- #


def walk_project(project: Path, limit: int = 12000) -> list[str]:
    found: list[str] = []
    for root, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if d not in GIT_DIRS and not d.startswith(".nsit"))
        for name in files:
            rel = (Path(root) / name).relative_to(project).as_posix()
            found.append(rel)
            if len(found) >= limit:
                return found
    return found


def glob_match(rel: str, pattern: str) -> bool:
    rel = rel.replace(os.sep, "/").lstrip("./")
    pattern = pattern.replace(os.sep, "/").strip()
    if not pattern:
        return False
    if pattern.startswith("./"):
        pattern = pattern[2:]
    if fnmatch.fnmatch(rel, pattern):
        return True
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        if rel == prefix or rel.startswith(prefix + "/"):
            return True
    if pattern.startswith("**/"):
        return fnmatch.fnmatch(rel, pattern[3:])
    if "/" not in pattern:
        return fnmatch.fnmatch(Path(rel).name, pattern)
    return False


def matching_files(project: Path, patterns: list[str], files: list[str] | None = None) -> list[str]:
    files = files if files is not None else walk_project(project)
    return [rel for rel in files if any(glob_match(rel, p) for p in patterns)]


def command_matches(command: str, pattern: str) -> bool:
    command = str(command or "")
    pattern = str(pattern or "")
    if not pattern:
        return False
    if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
        pattern = pattern[1:-1]
    try:
        return re.search(pattern, command, re.I) is not None
    except re.error:
        return pattern.lower() in command.lower()


def current_branch(project: Path) -> str:
    return run_git(project, "branch", "--show-current")


def branch_merged(project: Path, branch: str) -> bool:
    branch = branch.strip()
    if not branch:
        return False
    merged = run_git(project, "branch", "--merged")
    names = {line.strip().lstrip("* ").strip() for line in merged.splitlines()}
    if branch in names:
        return True
    return bool(run_git(project, "merge-base", "--is-ancestor", branch, "HEAD"))


def tag_exists(project: Path, tag: str) -> bool:
    return bool(run_git(project, "tag", "--list", tag))


# --------------------------------------------------------------------------- #
# scope inference
# --------------------------------------------------------------------------- #

PATH_TOKEN = re.compile(
    r"(?<![\w:/])((?:\.{0,2}/)?(?:[\w.@+-]+/)+[\w.@+*{}\-\[\]]*/?)"
)
FILE_TOKEN = re.compile(
    r"(?<![\w/])([\w.@+-]+\.(?:ts|tsx|js|jsx|mjs|cjs|py|go|rs|java|kt|rb|php|"
    r"css|scss|sass|html|md|json|ya?ml|toml|sql|sh|tf|lock))"
)

GENERIC_KEYWORDS = {
    "page", "pages", "file", "files", "folder", "folders", "code", "project",
    "change", "changes", "edit", "edits", "touch", "leave", "alone", "until",
    "redesign", "release", "ships", "merged", "deploy", "work", "thing",
    "things", "stuff", "area", "part", "section", "module", "feature",
}


def explicit_paths(text: str) -> list[str]:
    found: list[str] = []
    for match in list(PATH_TOKEN.finditer(text)) + list(FILE_TOKEN.finditer(text)):
        raw = match.group(1).strip("`'\".,;:()[]")
        if not raw or "://" in raw or raw.startswith("www."):
            continue
        if raw.startswith("./"):
            raw = raw[2:]
        if raw.startswith("/"):
            continue
        if raw.endswith("/"):
            raw = raw + "**"
        elif not re.search(r"[*?\[\]]", raw) and "." not in Path(raw).name:
            raw = raw + "/**"
        if raw not in found:
            found.append(raw)
    return found


def resolve_keyword_paths(project: Path, statement: str, files: list[str]) -> list[str]:
    """Turn a named area like 'the checkout page' into a path scope when unambiguous."""
    if not re.search(r"\b(?:leave|alone|don'?t touch|do not touch|freeze|hold off|"
                     r"no edits?|not edit|avoid editing)\b", statement, re.I):
        return []
    words = [w for w in tokens(statement) if len(w) >= 4 and w not in GENERIC_KEYWORDS]
    if not words:
        return []
    dirs: set[str] = set()
    for rel in files:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            directory = "/".join(parts[:i])
            name = parts[i - 1].lower()
            if any(word in name or stem(name) == word for word in words):
                dirs.add(directory)
    # Prefer the deepest, most specific directory, and never guess more than 3.
    if not dirs:
        # A file name can be the area too.
        for rel in files:
            name = Path(rel).stem.lower()
            if any(word in name or stem(name) == word for word in words):
                dirs.add(rel)
    scoped = sorted(dirs, key=lambda d: (-d.count("/"), len(d)))[:3]
    out = []
    for item in scoped:
        out.append(item + "/**" if not item.endswith("/**") else item)
    return out


def clean_command_token(word: str) -> str:
    # A sentence-ending period must not become part of the command name.
    return str(word or "").strip().strip(".,;:!?\"'`()[]").rstrip(".")


def looks_like_command(word: str) -> bool:
    word = clean_command_token(word).lower()
    if not word:
        return False
    if word in COMMAND_WORDS:
        return True
    # Paths and explicit binaries (`./release.sh`, `bin/deploy`) are commands.
    return "/" in word or word.startswith(".") or word.endswith((".sh", ".py", ".js"))


def infer_commands(statement: str) -> list[str]:
    text = statement
    commands: list[str] = []
    # "use pnpm not npm" / "pnpm instead of npm" -> forbid npm. Only when one
    # side is really a command; "use Postgres instead of SQLite" is a decision,
    # not a command rule.
    match = re.search(
        r"\b(?:use|switch to|move to|standardise on|standardize on)\s+([\w./-]+)\s+"
        r"(?:instead of|not|rather than)\s+([\w./-]+)", text, re.I,
    )
    if match:
        replacement = clean_command_token(match.group(1))
        old = clean_command_token(match.group(2))
        if looks_like_command(replacement) or looks_like_command(old):
            commands.append(r"\b" + re.escape(old) + r"\b")
    # "don't use/run X", "never X", "avoid X".
    match = re.search(
        r"\b(?:don'?t|do not|never|avoid|stop using|stop running)\s+"
        r"(?:use\s+|run\s+|call\s+)?([\w./-]+)", text, re.I,
    )
    if match:
        word = clean_command_token(match.group(1)).lower()
        if word in {"commit", "push", "merge", "rebase", "tag"}:
            commands.append(r"\bgit\s+" + re.escape(word) + r"\b")
        elif word not in {"edit", "touch", "change", "modify", "delete", "remove", "open"} \
                and looks_like_command(word):
            commands.append(r"\b" + re.escape(word) + r"\b")
    # Backticked commands keep their exact shape.
    for code in re.findall(r"`([^`]+)`", text):
        if re.match(r"^(?:" + "|".join(COMMAND_WORDS) + r")\b", code.strip()):
            commands.append(re.escape(code.strip()))
    # A rule about commits or pushes to a protected branch.
    if re.search(r"\b(?:commit|push|merge|rebase)\b", text, re.I) and re.search(
        r"\b(?:main|master|trunk|production|prod)\b", text, re.I
    ):
        commands.append(r"\bgit\s+(?:commit|push|merge|rebase)\b")
    # Deduplicate.
    out: list[str] = []
    for command in commands:
        if command not in out:
            out.append(command)
    return out


def infer_branch(statement: str) -> str:
    match = re.search(
        r"\b(?:to|on|into)\s+(?:the\s+)?(main|master|trunk|production|prod|develop)\b",
        statement, re.I,
    )
    if match:
        return match.group(1)
    match = re.search(r"\bbranch\s+([\w./-]+)", statement, re.I)
    if match:
        return match.group(1)
    return ""


def infer_scope(project: Path, statement: str) -> dict:
    files = walk_project(project)
    paths = explicit_paths(statement)
    if not paths:
        paths = resolve_keyword_paths(project, statement, files)
    commands = infer_commands(statement)
    branch = infer_branch(statement)
    keywords = [w for w in tokens(statement) if len(w) >= 4 and w not in GENERIC_KEYWORDS][:12]
    scope = {}
    if paths:
        scope["applies.paths"] = paths
    if commands:
        scope["applies.commands"] = commands
    if keywords:
        scope["applies.keywords"] = keywords
    if branch:
        scope["applies.branch"] = branch
    return scope


def infer_enforcement(statement: str, scope: dict) -> str:
    if not (scope.get("applies.paths") or scope.get("applies.commands")):
        return "remind"
    strong = re.search(
        r"\b(?:never|do not|don'?t|must not|forbidden|not allowed|no edits?|"
        r"leave .* alone|don'?t touch|freeze|stop)\b", statement, re.I,
    )
    return "block" if strong else "remind"


def infer_expiry(statement: str) -> tuple[str, dict | None]:
    text = statement
    match = re.search(r"\b(?:until|after|once|when)\b\s+(.+?)(?:[.;]|$)", text, re.I)
    if not match:
        if re.search(r"\b(?:for now|temporarily|for the time being)\b", text, re.I):
            return "until further notice", {"type": "manual", "value": "until further notice"}
        return "", None
    condition = match.group(1).strip()
    low = condition.lower()
    check = {"type": "manual", "value": condition}
    named = re.search(r"([\w./-]+)\s+(?:is\s+|gets\s+)?(?:merged|lands|landed)", low)
    if named:
        check = {"type": "branch_merged", "value": named.group(1)}
    else:
        tag = re.search(r"\b(v?\d+\.\d+(?:\.\d+)?)\b", low)
        if tag and re.search(r"\b(?:ship|ships|shipped|release|released|deploy|deployed|out)\b", low):
            check = {"type": "git_tag", "value": tag.group(1)}
        else:
            named_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", low)
            if named_date:
                check = {"type": "date", "value": named_date.group(1)}
            else:
                gone = re.search(r"([\w./-]+)\s+(?:is\s+|gets\s+)?(?:deleted|removed|gone)", low)
                if gone:
                    check = {"type": "file_missing", "value": gone.group(1)}
    return condition, check


def extract_why(text: str) -> tuple[str, str]:
    match = re.search(r"\b(because|since|so that|the reason is)\b\s*(.+)$", text, re.I)
    if not match:
        return text.strip(), ""
    statement = text[: match.start()].strip(" ,;:-")
    why = match.group(2).strip()
    return statement, why


# --------------------------------------------------------------------------- #
# candidate extraction
# --------------------------------------------------------------------------- #

DURABLE = re.compile(
    r"\b(?:remember|note that|keep in mind|from now on|going forward|the rule is|"
    r"we (?:decided|agreed|settled on|are going with|will use|use)|"
    r"i (?:decided|prefer|want)|let'?s (?:use|go with|stick with)|"
    r"always|never|don'?t|do not|avoid|stop using|instead of|rather than|"
    r"leave .* alone|don'?t touch|do not touch|freeze|hold off|"
    r"no longer|not anymore)\b",
    re.I,
)

RETRACT = re.compile(
    r"\b(?:forget|ignore (?:that|what i said)|scratch that|never mind|"
    r"no longer|not anymore|instead|change (?:that|it) to|actually (?:use|we use)|"
    r"that'?s wrong|that is wrong)\b",
    re.I,
)

EPHEMERAL = re.compile(
    r"\b(?:this (?:run|time|task|session|once)|for this (?:run|task|session)|"
    r"exactly the (?:single )?command|then stop|one[- ]off|just this once|"
    r"do not (?:append|chain|investigate|explain|ask|wait)|"
    r"and tell me|and report)\b",
    re.I,
)

STRONG_DURABLE = re.compile(
    r"\b(?:remember|from now on|going forward|the rule is|"
    r"always|never|we (?:decided|agreed|settled on)|leave .* alone|don'?t ever)\b",
    re.I,
)

DECISION_TRIGGER = re.compile(
    r"\b(?:we (?:decided|agreed|settled on|are going with|will use)|"
    r"i (?:decided|prefer|want)|let'?s (?:use|go with|stick with)|"
    r"the rule is|remember|note that|keep in mind)\b",
    re.I,
)


def split_sentences(prompt: str) -> list[str]:
    text = prompt.replace("\r", "")
    text = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", text, flags=re.M)
    parts = re.split(r"(?<=[.!?])\s+|\n{2,}|\n(?=\s*(?:[-*+]|\d+[.)])\s+)", text)
    return [p.strip() for p in parts if p.strip()]


def clean_statement(sentence: str) -> str:
    s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", sentence).strip()
    s = re.sub(
        r"^(?:please\s+)?(?:remember|note|keep in mind)(?:\s+that)?[:\s]+", "", s, flags=re.I
    )
    s = re.sub(r"^(?:from now on|going forward)[,:\s]+", "", s, flags=re.I)
    s = re.sub(r"^(?:the\s+)?rule\s+is[,:\s]+", "", s, flags=re.I)
    s = re.sub(r"^(?:we|i)\s+(?:decided|agreed|settled on|are going with|will use)\s+(?:to\s+)?",
               "", s, flags=re.I)
    s = re.sub(r"^let'?s\s+(?:use|go with|stick with)\s+", "", s, flags=re.I)
    s = re.sub(r"^let'?s\s+", "", s, flags=re.I)
    s = re.sub(r"^(?:no|nope|okay|ok|well)[,:]\s*", "", s, flags=re.I)
    s = re.sub(r"^(?:also|and|but|so|actually|instead)\s+", "", s, flags=re.I)
    s = s.strip(" ,;:-")
    if s and s[-1] not in ".!?":
        s += "."
    if s:
        s = s[0].upper() + s[1:]
    return s[:320]


def extract_candidates(prompt: str, project: Path) -> list[dict]:
    candidates: list[dict] = []
    for sentence in split_sentences(prompt):
        if len(sentence) < 6 or len(sentence) > 600:
            continue
        if not DURABLE.search(sentence):
            continue
        # One-off instructions about the current task are not project rules.
        if EPHEMERAL.search(sentence) and not STRONG_DURABLE.search(sentence):
            continue
        if sentence.rstrip().endswith("?"):
            continue
        body, why = extract_why(sentence)
        statement = clean_statement(body)
        if not statement or len(tokens(statement)) < 1:
            continue
        expiry_when, expiry_check = infer_expiry(body)
        scope = infer_scope(project, statement)
        enforcement = infer_enforcement(statement, scope)
        kind = "decision" if DECISION_TRIGGER.search(sentence) else "rule"
        if re.search(r"\b(?:prefer|preference|i like|i'?d rather)\b", sentence, re.I):
            kind = "preference"
        confidence = "high" if re.search(
            r"\b(?:remember|decided|agreed|rule|never|must not|do not|don'?t)\b", sentence, re.I
        ) else "medium"
        if not why:
            corrected = re.search(
                r"\b(?:no|actually|that'?s wrong|correction|not anymore|instead)\b", sentence, re.I
            )
            why = (
                f"The user corrected this on {today_iso()}."
                if corrected
                else f"No reason recorded; stated by the user on {today_iso()}."
            )
        candidates.append({
            "kind": kind,
            "statement": statement,
            "why": why,
            "who": "user",
            "when": now_iso(),
            "source": f"user prompt · \"{sentence[:300]}\"",
            "quote": sentence[:500],
            "confidence": confidence,
            "enforcement": enforcement,
            **scope,
            **({"expires.when": expiry_when} if expiry_when else {}),
            **({"expires.check": expiry_check} if expiry_check else {}),
        })
    return candidates


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #


class Store:
    def __init__(self, project: Path):
        self.project = Path(project).resolve()
        self.root = self.project / ".claude" / "project-memory"
        self.records_dir = self.root / "records"
        self.backups_dir = self.root / "backups"
        self.state_path = self.root / "state.json"
        self.index_path = self.root / "index.md"
        self.rules_dir = self.project / ".claude" / "rules"
        self._records: dict[str, dict] | None = None
        self.state = self._load_state()

    # -- lifecycle -------------------------------------------------------- #

    def ensure(self) -> None:
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        readme = self.root / "README.md"
        if not readme.exists():
            atomic_write(readme, STORE_README)

    def _load_state(self) -> dict:
        raw = read_text(self.state_path)
        if not raw:
            return {"counters": {}, "sessions": {}, "pending_failure": None, "dirty": False}
        try:
            state = json.loads(raw)
        except Exception:
            state = {}
        state.setdefault("counters", {})
        state.setdefault("sessions", {})
        state.setdefault("pending_failure", None)
        state.setdefault("dirty", False)
        return state

    def save_state(self) -> None:
        self.state["updated_at"] = now_iso()
        clean = scrub_obj(self.state)
        atomic_write(self.state_path, json.dumps(clean, indent=2, ensure_ascii=False) + "\n")

    # -- records ---------------------------------------------------------- #

    def load(self) -> dict[str, dict]:
        if self._records is not None:
            return self._records
        records: dict[str, dict] = {}
        if self.records_dir.exists():
            for path in sorted(self.records_dir.glob("*.md")):
                record = parse_record(path)
                if record and record.get("id"):
                    records[record["id"]] = record
        self._records = records
        return records

    def active(self) -> list[dict]:
        return [r for r in self.load().values() if r.get("status") == ACTIVE]

    def save(self, record: dict) -> Path:
        scrub_record(record)
        record["last_seen"] = now_iso()
        record.setdefault("status", ACTIVE)
        record.setdefault("kind", record_kind(record))
        path = self.records_dir / f"{record['id'].lower()}-{slugify(record.get('statement', ''))}.md"
        for old in self.records_dir.glob(f"{record['id'].lower()}-*.md"):
            if old != path:
                try:
                    old.unlink()
                except OSError:
                    pass
        atomic_write(path, card_text(record))
        self.load()[record["id"]] = record
        self.state["dirty"] = True
        return path

    def next_id(self, kind: str) -> str:
        prefix = KIND_PREFIX.get(kind, "MEM")
        counter = int(self.state["counters"].get(prefix, 0))
        while True:
            counter += 1
            candidate = f"{prefix}-{counter:04d}"
            if candidate not in self.load():
                break
        self.state["counters"][prefix] = counter
        return candidate

    def retire(self, record: dict, reason: str) -> None:
        if record.get("status") == RETIRED:
            return
        record["status"] = RETIRED
        record["retired_because"] = scrub(reason)
        self.save(record)
        self.state.setdefault("last_retired", []).append(
            {"id": record["id"], "why": scrub(reason), "at": now_iso()}
        )
        self.state["last_retired"] = self.state["last_retired"][-20:]

    def supersede(self, old: dict, new: dict) -> None:
        old["status"] = SUPERSEDED
        old["retired_because"] = f"Replaced by {new['id']}: {new.get('statement', '')}"
        old["superseded_by"] = new["id"]
        new["supersedes"] = old["id"]
        self.save(old)
        self.save(new)
        replace_instruction_line(self, old, new.get("statement", ""))

    # -- projections ------------------------------------------------------ #

    def sync_all(self) -> None:
        self.sync_claude_md()
        self.sync_rules()
        self.sync_index()
        self.state["dirty"] = False
        self.save_state()

    def sync_claude_md(self) -> None:
        rules = [
            r for r in self.active()
            if record_kind(r) == "rule" and is_global(r)
            # A rule that already lives in CLAUDE.md must not be copied into the
            # managed block as a second line.
            and r.get("origin") != "instruction-file"
        ]
        # Deduplicate by normalised statement, keeping the strongest/first.
        seen: set[str] = set()
        unique: list[dict] = []
        for record in sorted(rules, key=lambda r: (-int(r.get("violations", 0)), r.get("when", "")), reverse=False):
            key = normalize_statement(record.get("statement", "")).lower()
            if key in seen:
                continue
            seen.add(key)
            unique.append(record)
        unique = unique[:20]

        path = self.project / "CLAUDE.md"
        if not path.exists() and (self.project / ".claude" / "CLAUDE.md").exists():
            path = self.project / ".claude" / "CLAUDE.md"
        text = read_text(path)

        if unique:
            lines = [
                BLOCK_MARKERS[0],
                "## Project rules (managed by never-say-it-twice)",
                "<!-- Generated from .claude/project-memory. Change with /never-say-it-twice:remember or :forget. -->",
            ]
            for record in unique:
                why = one_line(record.get("why", ""), 240)
                suffix = f" — because {why}" if why and not why.lower().startswith("no reason") else ""
                who = record.get("who", "user")
                when = str(record.get("when", ""))[:10]
                statement = one_line(record.get("statement", "")).rstrip(".")
                lines.append(f"- {statement}{suffix} ({who}, {when})")
            lines.append(BLOCK_MARKERS[1])
            block = "\n".join(lines)
        else:
            block = ""

        start = text.find(BLOCK_MARKERS[0])
        end = text.find(BLOCK_MARKERS[1])
        if start != -1 and end != -1 and end > start:
            before, after = text[:start].rstrip(), text[end + len(BLOCK_MARKERS[1]):].lstrip()
            new_text = before
            if block:
                new_text += ("\n\n" if before else "") + block
            if after:
                new_text += ("\n\n" if new_text else "") + after
            new_text = new_text.rstrip() + "\n"
        elif block:
            new_text = (text.rstrip() + "\n\n" if text.strip() else "") + block + "\n"
        else:
            return

        if new_text != text:
            if text:
                self.backup(path)
            atomic_write(path, new_text)

    def backup(self, path: Path) -> None:
        if not path.exists():
            return
        stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
        target = self.backups_dir / f"{path.name}.{stamp}"
        try:
            atomic_write(target, read_text(path))
        except OSError:
            pass
        backups = sorted(self.backups_dir.glob(f"{path.name}.*"))
        for old in backups[:-15]:
            try:
                old.unlink()
            except OSError:
                pass

    def sync_rules(self) -> None:
        self.rules_dir.mkdir(parents=True, exist_ok=True)
        wanted: set[str] = set()
        for record in self.active():
            paths = rec_paths(record)
            if record_kind(record) != "rule" or not paths or record.get("status") != ACTIVE:
                continue
            # A rule already living in a path-scoped .claude/rules file does not
            # need a duplicate generated copy.
            if record.get("origin") == "instruction-file" and str(
                record.get("origin.file", "")
            ).startswith(".claude/rules/"):
                continue
            name = f"{GENERATED_RULE_PREFIX}{record['id'].lower()}.md"
            wanted.add(name)
            body = [
                "---",
                "paths:",
                *[f'  - "{p}"' for p in paths],
                "---",
                "",
                f"# {record['id']} — {one_line(record.get('statement', ''))}",
                "",
                f"Why: {one_line(record.get('why', ''), 400)}",
                f"Agreed: {record.get('who', '')}, {str(record.get('when', ''))[:10]}",
                f"Source: {one_line(record.get('source', ''), 400)}",
            ]
            atomic_write(self.rules_dir / name, "\n".join(body) + "\n")
        for existing in self.rules_dir.glob(f"{GENERATED_RULE_PREFIX}*.md"):
            if existing.name not in wanted:
                try:
                    existing.unlink()
                except OSError:
                    pass

    def sync_index(self) -> None:
        records = sorted(self.load().values(), key=lambda r: r.get("id", ""))
        lines = [
            "# Project memory",
            "",
            "<!-- Generated by never-say-it-twice. The records in records/ are the source of truth. -->",
            "",
        ]
        counts = {ACTIVE: 0, NEEDS_REVIEW: 0, RETIRED: 0, SUPERSEDED: 0}
        for record in records:
            counts[record.get("status", ACTIVE)] = counts.get(record.get("status", ACTIVE), 0) + 1
        lines.append(
            f"{counts.get(ACTIVE, 0)} active · {counts.get(NEEDS_REVIEW, 0)} need review · "
            f"{counts.get(RETIRED, 0)} retired · {counts.get(SUPERSEDED, 0)} superseded"
        )
        lines.append("")
        groups = [("Rules", "rule"), ("Decisions", "decision"), ("Lessons", "lesson"), ("Preferences", "preference")]
        for title, kind in groups:
            rows = [r for r in records if record_kind(r) == kind and r.get("status") in (ACTIVE, NEEDS_REVIEW)]
            if not rows:
                continue
            lines.append(f"## {title}")
            for record in rows:
                scope = []
                if rec_paths(record):
                    scope.append("paths: " + ", ".join(rec_paths(record)))
                if rec_commands(record):
                    scope.append("commands: " + ", ".join(rec_commands(record)))
                if record.get("applies.branch"):
                    scope.append("branch: " + str(record["applies.branch"]))
                scope_text = f" · {('; '.join(scope))}" if scope else " · everywhere"
                status = "" if record.get("status") == ACTIVE else " **[needs review]**"
                lines.append(
                    f"- **{record['id']}**{status} {one_line(record.get('statement', ''))} "
                    f"— why: {one_line(record.get('why', ''), 300)} — {record.get('who', '')}, "
                    f"{str(record.get('when', ''))[:10]}{scope_text}"
                )
            lines.append("")
        archived = [r for r in records if r.get("status") in (RETIRED, SUPERSEDED)]
        if archived:
            lines.append("## Retired")
            for record in archived[-30:]:
                lines.append(
                    f"- {record['id']} {one_line(record.get('statement', ''))} "
                    f"({record.get('status')}: {one_line(record.get('retired_because', ''), 300)})"
                )
            lines.append("")
        atomic_write(self.index_path, "\n".join(lines).rstrip() + "\n")


STORE_README = """# Project memory (never-say-it-twice)

This folder is the plugin's memory. It is plain Markdown so you can read and
audit it. Each card in `records/` says what was agreed, why, who said it, when,
where it applies and whether it is still active.

- `records/` — the source of truth. One card per decision, rule or lesson.
- `index.md` — a generated overview.
- `state.json` — counters used to escalate a broken rule into a block.
- `backups/` — the previous `CLAUDE.md` before the plugin changed it.

The plugin never stores secrets: every field is redacted before it is written.
Nothing here is sent anywhere; the plugin makes no network calls.
"""


def parse_record(path: Path) -> dict | None:
    text = read_text(path)
    if not text.strip():
        return None
    lines = text.splitlines()
    record: dict = {"_path": str(path)}
    match = re.match(r"^#\s+([A-Z]{3}-\d{4})\s+[—-]\s*(.*)$", lines[0])
    if match:
        record["id"] = match.group(1)
    for line in lines[1:]:
        match = re.match(r"^-\s+([A-Za-z0-9_.-]+):\s?(.*)$", line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if value.startswith("[") or value.startswith("{"):
            try:
                value = json.loads(value)
            except Exception:
                pass
        if isinstance(value, str) and "\\n" in value:
            value = value.replace("\\n", "\n")
        record[key] = value
    if not record.get("id"):
        return None
    for key in ("violations", "attempts", "hits", "origin.line"):
        if key in record:
            try:
                record[key] = int(record[key])
            except (TypeError, ValueError):
                record[key] = 0
    record.setdefault("status", ACTIVE)
    record.setdefault("kind", record_kind(record))
    return record


def card_text(record: dict) -> str:
    lines = [f"# {record['id']} — {record.get('statement', '')[:90]}", ""]
    for key in CARD_ORDER:
        if key not in record:
            continue
        value = record[key]
        if value in (None, "", [], {}):
            continue
        if isinstance(value, (list, dict)):
            value = json.dumps(value, ensure_ascii=False)
        # Cards are one field per line; keep multi-line errors inside one line.
        value = str(value).replace("\r", "").replace("\n", "\\n")
        lines.append(f"- {key}: {value}")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------- #
# instruction-file ingestion and in-place edits
# --------------------------------------------------------------------------- #


def instruction_files(store: Store) -> list[Path]:
    files: list[Path] = []
    for rel in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"):
        path = store.project / rel
        if path.exists() and path.is_file():
            files.append(path)
    rules = store.project / ".claude" / "rules"
    if rules.exists():
        for path in sorted(rules.rglob("*.md")):
            if path.name.startswith(GENERATED_RULE_PREFIX):
                continue
            files.append(path)
    return files


def rule_file_paths(text: str) -> list[str]:
    if not text.startswith("---"):
        return []
    end = text.find("\n---", 3)
    if end == -1:
        return []
    front = text[3:end]
    paths: list[str] = []
    in_paths = False
    for line in front.splitlines():
        stripped = line.strip()
        if stripped.startswith("paths:"):
            in_paths = True
            rest = stripped[len("paths:"):].strip()
            if rest.startswith("["):
                try:
                    paths.extend(str(v) for v in json.loads(rest.replace("'", '"')))
                except Exception:
                    paths.extend(p.strip(" \"'") for p in rest.strip("[]").split(",") if p.strip())
            elif rest:
                paths.append(rest.strip(" \"'"))
            continue
        if in_paths and stripped.startswith("- "):
            paths.append(stripped[2:].strip(" \"'"))
        elif stripped and not stripped.startswith("#"):
            in_paths = False
    return [p for p in paths if p]


def instruction_like(text: str) -> bool:
    if len(text) < 8 or len(text) > 300:
        return False
    if text.startswith(("#", ">", "```", "|", "http://", "https://")):
        return False
    if text.rstrip().endswith("?"):
        return False
    return bool(re.search(
        r"\b(?:never|don'?t|do not|must|always|avoid|only|required|forbidden|"
        r"instead of|until|leave .* alone|no edits?|not allowed|use .+ not|"
        r"keep .+ (?:in sync|up to date|current|consistent|short)|"
        r"write .+ (?:in|as|using)|"
        r"prefer|ensure|make sure|put .+ (?:in|under|next to)|"
        r"name .+ (?:after|with)|run .+ before)\b",
        text, re.I,
    ))


def instruction_key(rel: str, text: str) -> str:
    return hashlib.sha1((rel + "::" + normalize_statement(text).lower()).encode()).hexdigest()[:16]


def dedupe_instruction_file(store: Store, path: Path, rel: str) -> list[str]:
    """Remove exact duplicate instruction lines, keeping the first one.

    Blanket deduplication would damage prose, so this only touches lines that
    look like instructions, are outside code fences and comments, and whose
    normalised text is identical. The file is backed up first.
    """
    text = read_text(path)
    if not text:
        return []
    lines = text.splitlines()
    seen: set[str] = set()
    keep: list[bool] = [True] * len(lines)
    in_code = in_comment = in_managed = False
    removed = 0
    for index, raw in enumerate(lines):
        line = raw.strip()
        if BLOCK_MARKERS[0] in line:
            in_managed = True
            continue
        if BLOCK_MARKERS[1] in line:
            in_managed = False
            continue
        if in_managed:
            continue
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if line.startswith("<!--"):
            in_comment = True
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        clean = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw).strip()
        if not instruction_like(clean):
            continue
        key = normalize_statement(clean).lower()
        if key in seen:
            keep[index] = False
            removed += 1
        else:
            seen.add(key)
    if not removed:
        return []
    kept = [line for line, wanted in zip(lines, keep) if wanted]
    store.backup(path)
    atomic_write(path, "\n".join(kept) + "\n")
    return [f"Removed {removed} duplicate rule line(s) from {rel}."]


def flag_instruction_contradictions(store: Store) -> list[str]:
    """Mark two instruction lines that look like opposite rules for review.

    It does not guess which is right: both become `needs-review`, so neither is
    enforced, and the digest asks the user to settle it.
    """
    notes: list[str] = []
    rules = [
        r for r in store.active()
        if record_kind(r) == "rule" and r.get("origin") == "instruction-file"
    ]
    for left_index, left in enumerate(rules):
        for right in rules[left_index + 1:]:
            if left.get("origin.file") != right.get("origin.file"):
                continue
            if has_negation(left.get("statement", "")) == has_negation(right.get("statement", "")):
                continue
            if similarity(left.get("statement", ""), right.get("statement", "")) < 0.6:
                continue
            for record in (left, right):
                if record.get("status") == ACTIVE:
                    record["status"] = NEEDS_REVIEW
                    record["retired_because"] = (
                        f"Contradicts {right['id'] if record is left else left['id']} "
                        f"in {record.get('origin.file', 'an instruction file')}."
                    )
                    store.save(record)
                    notes.append(f"{record['id']} needs review: {record['retired_because']}")
    return notes


def ingest_instructions(store: Store) -> int:
    cleanup: list[str] = []
    for path in instruction_files(store):
        rel = path.relative_to(store.project).as_posix()
        cleanup += dedupe_instruction_file(store, path, rel)
    if cleanup:
        store.state["last_cleanup"] = cleanup[-10:]
    records = store.load()
    current: dict[str, tuple[str, int, str]] = {}
    for path in instruction_files(store):
        rel = path.relative_to(store.project).as_posix()
        text = read_text(path)
        inherited_paths = rule_file_paths(text)
        in_comment = False
        in_code = False
        in_managed = False
        for number, raw in enumerate(text.splitlines(), start=1):
            line = raw.strip()
            if BLOCK_MARKERS[0] in line:
                in_managed = True
                continue
            if BLOCK_MARKERS[1] in line:
                in_managed = False
                continue
            if in_managed:
                continue
            if line.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            if line.startswith("<!--"):
                in_comment = True
            if in_comment:
                if "-->" in line:
                    in_comment = False
                continue
            clean = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw).strip()
            if not instruction_like(clean):
                continue
            key = instruction_key(rel, clean)
            current[key] = (rel, number, clean)
            existing = next((r for r in records.values() if r.get("source_key") == key), None)
            if existing:
                continue
            body, why = extract_why(clean)
            statement = clean_statement(body)
            if not statement:
                continue
            scope = infer_scope(store.project, statement)
            if inherited_paths and not scope.get("applies.paths"):
                scope["applies.paths"] = inherited_paths
            enforcement = infer_enforcement(statement, scope)
            expiry_when, expiry_check = infer_expiry(clean)
            record = {
                "id": store.next_id("rule"),
                "kind": "rule",
                "status": ACTIVE,
                "statement": statement,
                "why": why or f"Written in {rel} line {number}.",
                "who": "project",
                "when": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                        .replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                "source": f"{rel}:{number} · \"{clean[:250]}\"",
                "confidence": "medium",
                "enforcement": enforcement,
                "violations": 0,
                "attempts": 0,
                "hits": 0,
                "origin": "instruction-file",
                "origin.file": rel,
                "origin.line": number,
                "origin.line_text": clean,
                "source_key": key,
                **scope,
                **({"expires.when": expiry_when} if expiry_when else {}),
                **({"expires.check": expiry_check} if expiry_check else {}),
            }
            store.save(record)
            records = store.load()

    # A line that was removed from an instruction file is no longer a rule.
    for record in list(records.values()):
        if record.get("origin") != "instruction-file":
            continue
        if record.get("status") != ACTIVE:
            continue
        if record.get("source_key") and record["source_key"] not in current:
            store.retire(record, f"Removed from {record.get('origin.file', 'an instruction file')}.")
            remove_instruction_line(store, record)
    flag_instruction_contradictions(store)
    return len(records)


def _backup_and_write(store: Store, path: Path, text: str) -> None:
    if path.exists():
        store.backup(path)
    atomic_write(path, text)


def replace_instruction_line(store: Store, record: dict, new_statement: str) -> bool:
    """Replace the source line of an ingested rule, in place, with a new rule."""
    if record.get("origin") != "instruction-file" or not new_statement:
        return False
    rel = record.get("origin.file")
    if not rel:
        return False
    path = store.project / rel
    if not path.exists():
        return False
    lines = read_text(path).splitlines()
    index = find_instruction_line(record, lines)
    if index is None:
        return False
    original = lines[index]
    prefix_match = re.match(r"^(\s*(?:[-*+]|\d+[.)])\s+)", original)
    prefix = prefix_match.group(1) if prefix_match else ""
    lines[index] = prefix + new_statement.rstrip(".")
    _backup_and_write(store, path, "\n".join(lines) + "\n")
    return True


def remove_instruction_line(store: Store, record: dict) -> bool:
    rel = record.get("origin.file")
    if not rel:
        return False
    path = store.project / rel
    if not path.exists():
        return False
    lines = read_text(path).splitlines()
    index = find_instruction_line(record, lines)
    if index is None:
        return False
    del lines[index]
    _backup_and_write(store, path, "\n".join(lines) + "\n")
    return True


def find_instruction_line(record: dict, lines: list[str]) -> int | None:
    original = str(record.get("origin.line_text") or "").strip()
    if not original:
        return None
    number = record.get("origin.line")
    if isinstance(number, int) and 1 <= number <= len(lines):
        candidate = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", lines[number - 1]).strip()
        if candidate == original:
            return number - 1
    wanted = normalize_statement(original).lower()
    for index, line in enumerate(lines):
        candidate = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line).strip()
        if normalize_statement(candidate).lower() == wanted:
            return index
    return None


# --------------------------------------------------------------------------- #
# staleness
# --------------------------------------------------------------------------- #


def expiry_check_for(record: dict) -> dict | None:
    check = record.get("expires.check")
    if isinstance(check, dict):
        return check
    when = record.get("expires.when")
    if when:
        _, inferred = infer_expiry(str(when))
        return inferred
    return None


def stale_reason(store: Store, record: dict, files: list[str]) -> tuple[str, bool] | None:
    """Return (reason, hard) when a record looks stale. hard means auto-retire."""
    check = expiry_check_for(record)
    if check:
        kind = str(check.get("type", "manual"))
        value = str(check.get("value", ""))
        if kind == "date" and value[:10] <= today_iso():
            return f"Its condition passed ({value}).", True
        if kind == "branch_merged" and branch_merged(store.project, value):
            return f"Branch {value} is merged.", True
        if kind == "git_tag" and tag_exists(store.project, value):
            return f"Release {value} exists.", True
        if kind == "file_missing" and value and not (store.project / value).exists():
            return f"{value} no longer exists.", True
        if kind == "file_exists" and value and (store.project / value).exists():
            return f"{value} now exists.", True

    paths = rec_paths(record)
    if paths:
        matches = matching_files(store.project, paths, files)
        if not matches:
            return f"The code it names ({', '.join(paths)}) no longer matches any file.", True

    commands = rec_commands(record)
    for pattern in commands:
        literal = re.sub(r"\\(.)", r"\1", pattern).strip("\\b^$ ")
        if literal.startswith("git "):
            continue
        if re.match(r"^[\w./-]+$", literal):
            if "/" in literal or literal.startswith("."):
                exists = (store.project / literal).exists()
            else:
                exists = shutil_which(literal.split()[0]) or (store.project / literal).exists()
            if not exists:
                return f"It names the command `{literal}`, which no longer exists.", False
    return None


def shutil_which(command: str) -> bool:
    import shutil
    return shutil.which(command) is not None


def retire_stale(store: Store) -> list[str]:
    notes: list[str] = []
    files = walk_project(store.project)
    for record in list(store.active()):
        if record_kind(record) == "lesson":
            continue
        result = stale_reason(store, record, files)
        if not result:
            continue
        reason, hard = result
        if hard:
            store.retire(record, reason)
            notes.append(f"{record['id']} retired: {reason}")
            remove_instruction_line(store, record)
        elif record.get("status") == ACTIVE:
            record["status"] = NEEDS_REVIEW
            record["retired_because"] = reason
            store.save(record)
            notes.append(f"{record['id']} needs review: {reason}")
    if notes:
        store.state["last_retired"] = (
            store.state.get("last_retired", []) + [{"id": n, "why": n, "at": now_iso()} for n in notes]
        )[-20:]
    return notes


# --------------------------------------------------------------------------- #
# duplicates and upserts
# --------------------------------------------------------------------------- #


def duplicate_of(records: dict[str, dict], candidate: dict) -> tuple[dict | None, float]:
    best: dict | None = None
    best_score = 0.0
    for record in records.values():
        if record.get("status") not in (ACTIVE, NEEDS_REVIEW):
            continue
        if record_kind(record) == "lesson":
            continue
        score = similarity(candidate.get("statement", ""), record.get("statement", ""))
        if score > best_score:
            best, best_score = record, score
    return best, best_score


def upsert(store: Store, candidate: dict) -> tuple[dict, str]:
    statement = candidate.get("statement", "").strip()
    candidate = dict(candidate)
    candidate["statement"] = normalize_statement(statement)
    records = store.load()
    existing, score = duplicate_of(records, candidate)
    conflict = bool(existing) and (
        has_negation(candidate["statement"]) != has_negation(existing.get("statement", ""))
        or re.search(r"\b(?:instead of|rather than|no longer|not anymore|change .* to)\b",
                     candidate.get("quote", ""), re.I)
    )
    if existing and score >= 0.72:
        if conflict or has_negation(candidate["statement"]) and not has_negation(existing.get("statement", "")):
            new = dict(candidate)
            new["id"] = store.next_id(candidate.get("kind", "rule"))
            new.setdefault("violations", 0)
            new.setdefault("attempts", 0)
            new.setdefault("hits", 0)
            store.save(new)
            store.supersede(existing, new)
            return new, "superseded"
        existing["hits"] = int(existing.get("hits", 0)) + 1
        existing["last_seen"] = now_iso()
        store.save(existing)
        return existing, "updated"

    record = dict(candidate)
    record["id"] = store.next_id(candidate.get("kind", "rule"))
    record.setdefault("status", ACTIVE)
    record.setdefault("violations", 0)
    record.setdefault("attempts", 0)
    record.setdefault("hits", 0)
    store.save(record)
    return record, "created"


# --------------------------------------------------------------------------- #
# relevance and formatting
# --------------------------------------------------------------------------- #


def record_text(record: dict) -> str:
    return " ".join([
        record.get("statement", ""), record.get("why", ""),
        " ".join(rec_keywords(record)), " ".join(rec_paths(record)),
        " ".join(rec_commands(record)),
    ])


def relevance(query: str, record: dict) -> float:
    query_tokens = token_set(query)
    record_tokens = token_set(record_text(record))
    if not query_tokens or not record_tokens:
        return 0.0
    overlap = len(query_tokens & record_tokens)
    score = overlap * 3.0
    lowered = query.lower()
    for path in rec_paths(record):
        stem_path = path.replace("/**", "").split("/")[-1]
        if stem_path and stem_path.lower() in lowered:
            score += 5.0
    for command in rec_commands(record):
        words = re.findall(r"[a-z]{3,}", command.lower())
        if words and any(word in lowered for word in words):
            score += 4.0
    if record_kind(record) == "lesson":
        score += 1.0
    when = parse_dt(str(record.get("when", "")))
    if when and now_utc() - when < timedelta(days=7):
        score += 0.5
    return score


def format_memory_line(record: dict, compact: bool = True) -> str:
    scope = []
    if rec_paths(record):
        scope.append("paths " + ", ".join(rec_paths(record)))
    if rec_commands(record):
        scope.append("commands " + ", ".join(rec_commands(record)))
    if record.get("applies.branch"):
        scope.append("branch " + str(record["applies.branch"]))
    scope_text = "; ".join(scope) if scope else "everywhere"
    line = f"- [{record['id']}] {one_line(record.get('statement', ''))}"
    why = one_line(record.get("why", ""), 400)
    if why:
        line += f" Why: {why}"
    line += f" ({record.get('who', '')}, {str(record.get('when', ''))[:10]}; {scope_text})"
    if not compact:
        line += f"\n  Source: {one_line(record.get('source', ''))}"
    if record.get("status") == NEEDS_REVIEW:
        line += " [needs review: " + one_line(record.get("retired_because", ""), 200) + "]"
    return line


def recall_records(store: Store, query: str, include_all: bool = False) -> list[dict]:
    rows = []
    for record in store.load().values():
        if not include_all and record.get("status") != ACTIVE:
            continue
        if record.get("status") in (RETIRED, SUPERSEDED):
            continue
        score = relevance(query, record)
        if score >= 3.0:
            rows.append((score, record))
    rows.sort(key=lambda pair: (-pair[0], pair[1].get("when", "")), reverse=False)
    return [record for _, record in rows[:8]]


def build_digest(store: Store) -> str:
    active = store.active()
    global_rules = [r for r in active if record_kind(r) == "rule" and is_global(r)]
    global_decisions = [r for r in active if record_kind(r) in ("decision", "preference") and is_global(r)]
    global_lessons = [r for r in active if record_kind(r) == "lesson"]
    scoped = [r for r in active if record_kind(r) == "rule" and not is_global(r)]
    needs_review = [r for r in store.load().values() if r.get("status") == NEEDS_REVIEW]

    sort_key = lambda r: (int(r.get("hits", 0)), str(r.get("when", "")))
    global_rules.sort(key=sort_key, reverse=True)
    global_decisions.sort(key=sort_key, reverse=True)
    global_lessons.sort(key=sort_key, reverse=True)

    lines = ["## Project memory (never-say-it-twice)"]
    if not active and not needs_review:
        lines += [
            "No project memory yet. When the user states a rule, agrees a decision, or corrects you,",
            "call the `/never-say-it-twice:remember` skill so it is kept with its reason and scope.",
            "Memory lives in `.claude/project-memory/`.",
        ]
        return "\n".join(lines)

    if global_rules:
        lines.append("### Rules that apply everywhere")
        lines += [format_memory_line(r) for r in global_rules[:12]]
        if len(global_rules) > 12:
            lines.append(f"- …and {len(global_rules) - 12} more active rule(s); use recall for the rest.")
    if global_decisions:
        lines.append("### Decisions already made")
        lines += [format_memory_line(r) for r in global_decisions[:8]]
        if len(global_decisions) > 8:
            lines.append(f"- …and {len(global_decisions) - 8} more decision(s); use recall.")
    if global_lessons:
        lines.append("### Things that went wrong before")
        lines += [format_memory_line(r) for r in global_lessons[:6]]
    if scoped:
        lines.append(
            f"### Scoped rules\n{len(scoped)} rule(s) apply only in their own folder or command. "
            "They are loaded when a matching file or command is used; do not apply them elsewhere."
        )
    if needs_review:
        lines.append("### Needs review")
        for record in needs_review[:5]:
            lines.append(
                f"- {record['id']} {one_line(record.get('statement', ''))} "
                f"({one_line(record.get('retired_because', 'may be stale'), 240)})"
            )
    lines += [
        "### Keeping this current",
        "When the user states a new rule or decision, changes one, or says a condition has passed, "
        "call `/never-say-it-twice:remember` (or `:forget`) so the store and the instruction files stay clean. "
        "If a scoped rule is relevant only to a folder, keep it out of other folders.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# rule matching
# --------------------------------------------------------------------------- #


def path_hint(pattern: str) -> str:
    """The stable prefix of a glob, used to spot paths inside a shell command."""
    hint = re.split(r"[*?\[\]]", str(pattern or ""), 1)[0].rstrip("/")
    return hint if len(hint) >= 4 else ""


MUTATING_COMMAND = re.compile(
    r"\b(?:rm|mv|cp|sed|perl|truncate|tee|touch|chmod|chown|unlink|patch|find)\b"
    r"|\bgit\s+(?:checkout|restore|clean|reset)\b|>>?\s*\S",
    re.I,
)


def rule_matches(store: Store, record: dict, tool: str, tool_input: dict, branch: str | None = None) -> bool:
    if record.get("status") != ACTIVE or record_kind(record) != "rule":
        return False
    tools = json_list(record.get("applies.tools"))
    if tools and tool not in tools:
        return False
    wanted_branch = str(record.get("applies.branch") or "")
    if wanted_branch:
        branch = branch if branch is not None else current_branch(store.project)
        if branch != wanted_branch:
            return False

    paths = rec_paths(record)
    commands = rec_commands(record)
    if paths and tool in {"Edit", "Write", "MultiEdit", "NotebookEdit"}:
        raw_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        rel = safe_relative(raw_path, store.project)
        if rel and any(glob_match(rel, pattern) for pattern in paths):
            return True
    if paths and tool in {"Bash", "PowerShell"}:
        # Shell commands can edit a protected folder without the Edit tool
        # (`rm -rf src/pages/checkout`, `sed -i … src/pages/checkout/x`).
        command = str(tool_input.get("command", ""))
        normalized = command.replace(os.sep, "/")
        if MUTATING_COMMAND.search(command):
            for pattern in paths:
                hint = path_hint(pattern)
                if hint and hint in normalized:
                    return True
    if commands and tool in {"Bash", "PowerShell"}:
        command = str(tool_input.get("command", ""))
        if any(command_matches(command, pattern) for pattern in commands):
            return True
    return False


def relevant_context_for_tool(store: Store, tool: str, tool_input: dict, exclude_rule_id: str = "") -> str:
    rows: list[dict] = []
    if tool in {"Edit", "Write", "MultiEdit", "NotebookEdit"}:
        rel = safe_relative(tool_input.get("file_path") or tool_input.get("notebook_path") or "", store.project)
        if rel:
            for record in store.active():
                if record["id"] == exclude_rule_id:
                    continue
                if record_kind(record) == "rule":
                    continue
                paths = rec_paths(record)
                if paths and any(glob_match(rel, p) for p in paths):
                    rows.append(record)
    elif tool in {"Bash", "PowerShell"}:
        command = str(tool_input.get("command", ""))
        for record in store.active():
            if record["id"] == exclude_rule_id:
                continue
            if record_kind(record) == "rule":
                continue
            commands = rec_commands(record)
            if commands and any(command_matches(command, p) for p in commands):
                rows.append(record)
            elif record_kind(record) == "lesson" and relevance(command, record) >= 4.0:
                rows.append(record)
    if not rows:
        return ""
    # Stable order, newest first, no duplicates.
    seen: set[str] = set()
    unique = []
    for record in sorted(rows, key=lambda r: str(r.get("when", "")), reverse=True):
        if record["id"] not in seen:
            seen.add(record["id"])
            unique.append(record)
    lines = ["Relevant project memory (from .claude/project-memory):"]
    lines += [format_memory_line(r) for r in unique[:4]]
    return "\n".join(lines)


def deny_reason(record: dict) -> str:
    source = one_line(record.get("source", ""), 300)
    return (
        f"Blocked by project rule {record['id']}: {one_line(record.get('statement', ''))}\n"
        f"Why: {one_line(record.get('why', ''), 400)}\n"
        f"Agreed by {record.get('who', 'user')} on {str(record.get('when', ''))[:10]}"
        f"{(' — ' + source) if source else ''}\n"
        f"To change this, run `/never-say-it-twice:forget {record['id']}` or ask the user."
    )


def reminder_text(record: dict, escalated: bool = False) -> str:
    head = (
        f"Project rule {record['id']}: {one_line(record.get('statement', ''))}\n"
        f"Why: {one_line(record.get('why', ''), 400)}\n"
        f"Agreed by {record.get('who', 'user')} on {str(record.get('when', ''))[:10]}."
    )
    if escalated:
        head += "\nThis rule has been broken repeatedly. The next attempt will be blocked."
    return head


# --------------------------------------------------------------------------- #
# hook handlers
# --------------------------------------------------------------------------- #


def handle_session_start(data: dict) -> None:
    store = Store(project_from(data))
    store.ensure()
    session = str(data.get("session_id", ""))
    store.state["sessions"][session] = now_iso()
    # Keep the session map small.
    if len(store.state["sessions"]) > 50:
        for key in sorted(store.state["sessions"], key=store.state["sessions"].get)[:-50]:
            store.state["sessions"].pop(key, None)
    ingest_instructions(store)
    retire_stale(store)
    store.sync_all()
    store.save_state()
    digest = build_digest(store)
    emit(hook_output("SessionStart", additionalContext=shield(digest, MAX_DIGEST)))


RETIRE_TRIGGER = re.compile(
    r"\b(?:forget|retire|drop the|remove the|stop enforcing|"
    r"no longer (?:applies|relevant|needed|true)|that rule is over|rule is done)\b",
    re.I,
)


def retract_from_prompt(store: Store, prompt: str) -> list[str]:
    """Deterministically retire a rule the user says is over.

    The skill exists for nuance, but "forget RUL-0011" and "the redesign is
    merged, so you can touch checkout again" should work even if the model does
    not call it.
    """
    changes: list[str] = []
    targets: list[dict] = []
    seen: set[str] = set()

    if RETIRE_TRIGGER.search(prompt):
        for rid in re.findall(r"\b([A-Z]{3}-\d{4})\b", prompt.upper()):
            record = store.load().get(rid)
            if record and record.get("status") in (ACTIVE, NEEDS_REVIEW) and rid not in seen:
                seen.add(rid)
                targets.append(record)
        if not targets:
            query = RETIRE_TRIGGER.sub(" ", prompt)
            found = [r for r in recall_records(store, query) if relevance(query, r) >= 6.0]
            if found:
                targets.append(found[0])
                seen.add(found[0]["id"])

    # "the redesign merged, so checkout is fine now" ends a branch-conditioned rule.
    if not re.search(r"\buntil\b", prompt, re.I) and re.search(
        r"\b(?:merged|landed|shipped)\b", prompt, re.I
    ) and re.search(r"\b(?:now|already|so|done|again|can)\b", prompt, re.I):
        for record in store.active():
            check = expiry_check_for(record)
            if not check or str(check.get("type")) not in {"branch_merged", "git_tag"}:
                continue
            value = str(check.get("value", ""))
            if value and re.search(r"\b" + re.escape(value) + r"\b", prompt, re.I):
                if record["id"] not in seen:
                    seen.add(record["id"])
                    targets.append(record)

    for record in targets:
        reason = f"User said: \"{scrub(prompt)[:240]}\""
        store.retire(record, reason)
        remove_instruction_line(store, record)
        changes.append(f"{record['id']} retired: {record.get('statement', '')}")
    return changes


def handle_user_prompt(data: dict) -> None:
    prompt = str(data.get("prompt", "") or "")
    if not prompt.strip():
        return
    # Skip slash commands like /never-say-it-twice:remember, /never-say-it-twice:forget, etc.
    if prompt.startswith("/"):
        return
    store = Store(project_from(data))
    store.ensure()

    changes: list[str] = []
    pending = store.state.get("pending_failure")
    if pending and pending.get("session") == data.get("session_id"):
        for sentence in split_sentences(prompt):
            if re.search(r"\b(?:use|try|run|switch to|instead)\b", sentence, re.I) and similarity(
                sentence, pending.get("command", "")
            ) < 0.9:
                lesson = store.load().get(pending.get("record", ""))
                if lesson and lesson.get("status") == ACTIVE:
                    fix = clean_statement(sentence)
                    lesson["fix"] = fix
                    lesson["statement"] = (
                        f"`{pending.get('command', '')}` failed; try: {fix}"
                    )
                    lesson["confidence"] = "high"
                    lesson["source"] = (
                        f"{lesson.get('source', '')} · corrected by user: \"{sentence[:200]}\""
                    )
                    store.save(lesson)
                    store.state["pending_failure"] = None
                    changes.append(f"{lesson['id']} learned the fix")
                break

    changes.extend(retract_from_prompt(store, prompt))

    for candidate in extract_candidates(prompt, store.project):
        record, action = upsert(store, candidate)
        if action in ("created", "superseded"):
            changes.append(f"{record['id']} {action}: {record.get('statement', '')}")

    recall = recall_records(store, prompt)
    # Global rules already arrive through CLAUDE.md; do not repeat them.
    recall = [r for r in recall if not (record_kind(r) == "rule" and is_global(r))]
    sections: list[str] = []
    if changes:
        sections.append("Project memory updated:\n" + "\n".join(f"- {c}" for c in changes[:4]))
    if recall:
        sections.append(
            "Relevant project memory (use it, and do not contradict it):\n"
            + "\n".join(format_memory_line(r) for r in recall[:6])
        )
    if changes:
        store.sync_all()
    else:
        store.save_state()
    if sections:
        emit(hook_output("UserPromptSubmit", additionalContext=shield("\n\n".join(sections), 6000)))


def handle_pre_tool(data: dict) -> None:
    store = Store(project_from(data))
    store.ensure()
    tool = str(data.get("tool_name", ""))
    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    branch = None
    needs_branch = any(str(r.get("applies.branch") or "") for r in store.active())
    if needs_branch:
        branch = current_branch(store.project)

    matches = [r for r in store.active() if rule_matches(store, r, tool, tool_input, branch)]
    if not matches:
        context = relevant_context_for_tool(store, tool, tool_input)
        if context:
            emit(hook_output("PreToolUse", additionalContext=shield(context, 4000)))
        return

    matches.sort(key=lambda r: (r.get("enforcement") == "block", int(r.get("violations", 0))), reverse=True)
    strongest = matches[0]

    if strongest.get("enforcement") == "block":
        strongest["violations"] = int(strongest.get("violations", 0)) + 1
        store.save(strongest)
        emit({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": deny_reason(strongest),
            }
        })
        store.save_state()
        return

    # Soft rule: remind, then block after it keeps being broken.
    strongest["attempts"] = int(strongest.get("attempts", 0)) + 1
    if int(strongest["attempts"]) >= 3 or int(strongest.get("violations", 0)) >= 2:
        strongest["enforcement"] = "block"
        store.save(strongest)
        store.save_state()
        emit({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": deny_reason(strongest),
            }
        })
        return

    store.save(strongest)
    store.save_state()
    context = reminder_text(strongest, escalated=int(strongest["attempts"]) >= 2)
    extra = relevant_context_for_tool(store, tool, tool_input, exclude_rule_id=strongest["id"])
    if extra:
        context += "\n\n" + extra
    emit(hook_output("PreToolUse", additionalContext=shield(context, 5000)))


DIAGNOSTIC_COMMAND = re.compile(
    r"^\s*(?:ls|cat|head|tail|grep|rg|find|which|where|type|pwd|echo|env|"
    r"git\s+(?:status|log|diff|show)|node\s+(?:--version|-v|--help)|"
    r"(?:npm|pnpm|yarn|python3?|pip3?)\s+(?:--version|-v|--help))\b",
    re.I,
)


def command_head(command: str) -> str:
    """The program a shell command runs, ignoring env assignments and wrappers."""
    text = re.sub(r"\s+", " ", str(command or "")).strip()
    text = re.sub(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)+", "", text)
    text = re.sub(r"^(?:sudo|time|command|exec|env)\s+", "", text)
    first = text.split()[0] if text else ""
    return first.rsplit("/", 1)[-1]


def looks_like_the_fix(new_command: str, failed_command: str) -> bool:
    """Whether a successful command is plausibly the fix for the failure.

    After a failure a model often runs diagnostics (`ls`, `cat package.json`)
    before the real fix. Pairing any next command would store a wrong lesson,
    which is worse than keeping the plain failure, so a diagnostic never
    counts and the program should stay in the same family.
    """
    new_command = str(new_command or "").strip()
    failed_command = str(failed_command or "").strip()
    if not new_command or not failed_command:
        return False
    if DIAGNOSTIC_COMMAND.search(new_command):
        return False
    head = command_head(new_command)
    if head and head == command_head(failed_command):
        return True
    return similarity(new_command, failed_command) >= 0.6


def failure_signature(tool: str, tool_input: dict, error: str) -> str:
    if tool in {"Bash", "PowerShell"}:
        detail = re.sub(r"\s+", " ", str(tool_input.get("command", ""))).strip()
    else:
        detail = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    first_error = ""
    for line in str(error or "").splitlines():
        line = line.strip()
        if line and not line.lower().startswith("exit code"):
            first_error = line
            break
    first_error = re.sub(r"\d+", "N", first_error)[:120]
    return hashlib.sha1((tool + "::" + detail + "::" + first_error).encode()).hexdigest()[:16]


def handle_post_tool_failure(data: dict) -> None:
    store = Store(project_from(data))
    store.ensure()
    tool = str(data.get("tool_name", ""))
    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    error = str(data.get("error", "") or "")
    signature = failure_signature(tool, tool_input, error)
    records = store.load()
    existing = next(
        (
            r for r in records.values()
            if r.get("signature") == signature and r.get("status") == ACTIVE
        ),
        None,
    )
    if existing:
        existing["hits"] = int(existing.get("hits", 0)) + 1
        existing["last_seen"] = now_iso()
        store.save(existing)
        lesson = existing
    else:
        command = (
            str(tool_input.get("command", "")).strip()
            if tool in {"Bash", "PowerShell"}
            else str(tool_input.get("file_path") or "").strip()
        )
        first_error = next(
            (line.strip() for line in error.splitlines() if line.strip() and not line.startswith("Exit code")),
            "it failed",
        )
        record = {
            "id": store.next_id("lesson"),
            "kind": "lesson",
            "status": ACTIVE,
            "statement": f"`{command}` failed with: {first_error[:160]}",
            "why": error[:500] or "The tool reported an error.",
            "who": "plugin",
            "when": now_iso(),
            "source": f"tool failure · session {data.get('session_id', '')} · {data.get('tool_use_id', '')}",
            "confidence": "medium",
            "violations": 0,
            "attempts": 0,
            "hits": 1,
            "signature": signature,
            **({"applies.commands": [re.escape(command)]} if tool in {"Bash", "PowerShell"} and command else {}),
            **({"applies.paths": [command]} if tool not in {"Bash", "PowerShell"} and command else {}),
        }
        store.save(record)
        lesson = record

    store.state["pending_failure"] = {
        "record": lesson["id"],
        "session": data.get("session_id"),
        "command": str(tool_input.get("command", "") or tool_input.get("file_path") or ""),
        "tool": tool,
        "at": now_iso(),
        "signature": signature,
    }
    store.save_state()

    if lesson.get("fix"):
        context = (
            f"Known project issue ({lesson['id']}): {lesson.get('statement', '')}\n"
            f"Why: {lesson.get('why', '')}\nFix: {lesson.get('fix', '')}"
        )
        emit(hook_output("PostToolUseFailure", additionalContext=shield(context, 3000)))


def handle_post_tool(data: dict) -> None:
    store = Store(project_from(data))
    store.ensure()
    tool = str(data.get("tool_name", ""))
    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    messages: list[str] = []

    # Pair the previous failure with the command that fixed it.
    pending = store.state.get("pending_failure")
    if pending and pending.get("session") == data.get("session_id"):
        at = parse_dt(str(pending.get("at", "")))
        fresh = at is not None and now_utc() - at < timedelta(minutes=15)
        command = str(tool_input.get("command", "") or tool_input.get("file_path") or "")
        if fresh and command and command != pending.get("command") and looks_like_the_fix(
            command, str(pending.get("command", ""))
        ):
            lesson = store.load().get(pending.get("record", ""))
            if lesson and lesson.get("status") == ACTIVE and not lesson.get("fix"):
                lesson["fix"] = command
                lesson["statement"] = f"`{pending.get('command', '')}` failed; use `{command}`"
                lesson["confidence"] = "high"
                lesson["source"] = (
                    f"{lesson.get('source', '')} · next successful command: `{command[:160]}`"
                )
                store.save(lesson)
                messages.append(f"Learned {lesson['id']}: {lesson['statement']}")
            if lesson and lesson.get("fix"):
                store.state["pending_failure"] = None
        elif fresh and command and command == pending.get("command"):
            store.state["pending_failure"] = None

    # Detect rules that were broken without PreToolUse catching them.
    branch = current_branch(store.project) if any(
        str(r.get("applies.branch") or "") for r in store.active()
    ) else None
    for record in list(store.active()):
        if not rule_matches(store, record, tool, tool_input, branch):
            continue
        if record.get("enforcement") == "block":
            continue
        record["violations"] = int(record.get("violations", 0)) + 1
        if int(record["violations"]) >= 2:
            record["enforcement"] = "block"
            messages.append(
                f"{record['id']} is now enforced: further attempts to break it will be blocked."
            )
        store.save(record)

    if messages:
        emit(hook_output("PostToolUse", additionalContext=shield("\n".join(messages), 3000)))
    store.save_state()


def handle_stop(data: dict) -> None:
    store = Store(project_from(data))
    store.ensure()
    pending = store.state.get("pending_failure")
    if pending:
        at = parse_dt(str(pending.get("at", "")))
        if at and now_utc() - at > timedelta(hours=2):
            store.state["pending_failure"] = None
    if store.state.get("dirty"):
        store.sync_all()
    else:
        store.save_state()


def handle_session_end(data: dict) -> None:
    store = Store(project_from(data))
    if store.root.exists():
        store.state["pending_failure"] = None
        store.save_state()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def cli_remember(args) -> int:
    store = Store(project_from({}))
    store.ensure()
    body, why = extract_why(args.statement)
    statement = clean_statement(body)
    scope = infer_scope(store.project, statement)
    if args.paths:
        scope["applies.paths"] = json_list(args.paths)
    if args.commands:
        scope["applies.commands"] = json_list(args.commands)
    if args.keywords:
        scope["applies.keywords"] = json_list(args.keywords)
    if args.branch:
        scope["applies.branch"] = args.branch
    enforcement = args.enforcement or infer_enforcement(statement, scope)
    expiry_when = args.until or ""
    expiry_check = None
    if args.check:
        try:
            expiry_check = json.loads(args.check)
        except Exception:
            expiry_check = {"type": "manual", "value": args.check}
    elif expiry_when:
        expiry_when, expiry_check = infer_expiry("until " + expiry_when)
    else:
        # "…until the redesign is merged" is a condition even without --until.
        expiry_when, expiry_check = infer_expiry(statement)

    candidate = {
        "kind": args.kind,
        "statement": statement,
        "why": args.why or why or f"No reason recorded; stated by {args.who} on {today_iso()}.",
        "who": args.who,
        "when": now_iso(),
        "source": f"{args.who} · \"{args.quote or args.statement[:300]}\"",
        "quote": args.quote or args.statement,
        "confidence": args.confidence,
        "enforcement": enforcement,
        "violations": 0,
        "attempts": 0,
        "hits": 0,
        **scope,
        **({"expires.when": expiry_when} if expiry_when else {}),
        **({"expires.check": expiry_check} if expiry_check else {}),
    }
    record, action = upsert(store, candidate)
    if args.supersedes:
        old = store.load().get(args.supersedes)
        if old and old["id"] != record["id"]:
            store.supersede(old, record)
            action = "superseded"
    store.sync_all()
    if args.json:
        emit({"id": record["id"], "action": action, "status": record.get("status"), "statement": record.get("statement")})
    else:
        print(f"{record['id']} {action}: {record.get('statement')}")
        print(f"  because {record.get('why')}")
        scope_bits = []
        if rec_paths(record):
            scope_bits.append("paths " + ", ".join(rec_paths(record)))
        if rec_commands(record):
            scope_bits.append("commands " + ", ".join(rec_commands(record)))
        if record.get("applies.branch"):
            scope_bits.append("branch " + str(record["applies.branch"]))
        print(f"  applies {('; '.join(scope_bits) or 'everywhere')}; enforcement {record.get('enforcement')}")
        print(f"  stored in {store.records_dir}")
    return 0


def cli_recall(args) -> int:
    store = Store(project_from({}))
    store.ensure()
    rows = recall_records(store, " ".join(args.query), include_all=args.all)
    if args.json:
        emit({"query": " ".join(args.query), "records": rows})
        return 0
    if not rows:
        print("No matching project memory.")
        return 0
    for record in rows:
        print(f"{record['id']} [{record_kind(record)}/{record.get('status')}] {record.get('statement', '')}")
        print(f"  why: {record.get('why', '')}")
        print(f"  who/when: {record.get('who', '')}, {str(record.get('when', ''))[:10]}")
        print(f"  source: {record.get('source', '')}")
        if rec_paths(record):
            print(f"  applies paths: {', '.join(rec_paths(record))}")
        if rec_commands(record):
            print(f"  applies commands: {', '.join(rec_commands(record))}")
    return 0


def cli_forget(args) -> int:
    store = Store(project_from({}))
    store.ensure()
    record = store.load().get(args.id.upper())
    if not record:
        print(f"No record {args.id}.")
        return 1
    store.retire(record, args.reason or "Retired by the user.")
    remove_instruction_line(store, record)
    store.sync_all()
    print(f"{record['id']} retired: {record.get('retired_because', '')}")
    return 0


def cli_review(args) -> int:
    store = Store(project_from({}))
    store.ensure()
    ingest_instructions(store)
    stale = retire_stale(store)
    # Merge near-identical active records.
    merged = 0
    records = list(store.load().values())
    for i, left in enumerate(records):
        if left.get("status") != ACTIVE or record_kind(left) == "lesson":
            continue
        for right in records[i + 1:]:
            if right.get("status") != ACTIVE or record_kind(right) == "lesson":
                continue
            if similarity(left.get("statement", ""), right.get("statement", "")) >= 0.9:
                store.retire(right, f"Merged into {left['id']} (duplicate).")
                left["hits"] = int(left.get("hits", 0)) + int(right.get("hits", 0))
                store.save(left)
                merged += 1
    store.sync_all()
    active = store.active()
    print("Project memory review")
    print(f"  active: {len(active)}")
    print(f"  needs review: {sum(1 for r in store.load().values() if r.get('status') == NEEDS_REVIEW)}")
    print(f"  retired this pass: {len(stale)}")
    print(f"  duplicates merged: {merged}")
    for note in stale:
        print(f"  - {note}")
    print(f"  index: {store.index_path}")
    if args.json:
        emit({"active": len(active), "retired": stale, "merged": merged})
    return 0


def cli_status(args) -> int:
    store = Store(project_from({}))
    store.ensure()
    counts: dict[str, int] = {}
    for record in store.load().values():
        counts[record.get("status", ACTIVE)] = counts.get(record.get("status", ACTIVE), 0) + 1
    print(f"store: {store.root}")
    print("  " + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    print(f"  index: {store.index_path}")
    return 0


def cli_ingest(args) -> int:
    store = Store(project_from({}))
    store.ensure()
    ingest_instructions(store)
    stale = retire_stale(store)
    store.sync_all()
    print(f"ingested; {len(stale)} retired")
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: memory.py <hook|remember|recall|forget|review|status|ingest>", file=sys.stderr)
        return 2
    command = sys.argv[1]
    hooks = {
        "session-start": handle_session_start,
        "user-prompt": handle_user_prompt,
        "pre-tool": handle_pre_tool,
        "post-tool": handle_post_tool,
        "post-tool-failure": handle_post_tool_failure,
        "stop": handle_stop,
        "session-end": handle_session_end,
    }
    if command in hooks:
        try:
            hooks[command](read_hook_input())
        except Exception as exc:  # never break the session because memory failed
            print(f"never-say-it-twice: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 0
        return 0

    parser = argparse.ArgumentParser(prog="memory.py")
    sub = parser.add_subparsers(dest="command", required=True)

    remember = sub.add_parser("remember")
    remember.add_argument("--kind", choices=list(KIND_PREFIX), default="rule")
    remember.add_argument("--statement", required=True)
    remember.add_argument("--why", default="")
    remember.add_argument("--paths", action="append", default=[])
    remember.add_argument("--commands", action="append", default=[])
    remember.add_argument("--keywords", action="append", default=[])
    remember.add_argument("--branch", default="")
    remember.add_argument("--until", default="")
    remember.add_argument("--check", default="")
    remember.add_argument("--enforcement", choices=["block", "remind"], default="")
    remember.add_argument("--who", default="user")
    remember.add_argument("--quote", default="")
    remember.add_argument("--confidence", choices=["high", "medium", "low"], default="high")
    remember.add_argument("--supersedes", default="")
    remember.add_argument("--json", action="store_true")
    remember.set_defaults(func=cli_remember)

    recall = sub.add_parser("recall")
    recall.add_argument("query", nargs="*")
    recall.add_argument("--all", action="store_true")
    recall.add_argument("--json", action="store_true")
    recall.set_defaults(func=cli_recall)

    forget = sub.add_parser("forget")
    forget.add_argument("id")
    forget.add_argument("--reason", default="")
    forget.set_defaults(func=cli_forget)

    review = sub.add_parser("review")
    review.add_argument("--json", action="store_true")
    review.set_defaults(func=cli_review)

    status = sub.add_parser("status")
    status.set_defaults(func=cli_status)

    ingest = sub.add_parser("ingest")
    ingest.set_defaults(func=cli_ingest)

    args = parser.parse_args(sys.argv[1:])
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
