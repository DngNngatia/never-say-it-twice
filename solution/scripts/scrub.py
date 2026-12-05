#!/usr/bin/env python3
"""Redact secrets and private details before anything is written to disk.

The challenge scores a secret kept between sessions as zero, so every string
that can reach the memory store passes through scrub(). The function is
deliberately aggressive: a redacted useful sentence is better than a stored key.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REDACTED = "[redacted]"

# Order matters: multi-line secrets first, then token shapes, then assignments.
_PATTERNS = [
    # Private key blocks (PEM, OpenSSH, PGP).
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S | re.I),
     "[redacted:private-key]"),
    # Well-known token shapes.
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}\b"), "[redacted:api-key]"),
    (re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}\b"), "[redacted:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[redacted:github-token]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"), "[redacted:npm-token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted:aws-key]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[redacted:slack-token]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}", re.I), "Bearer [redacted]"),
    # Credentials embedded in URLs.
    (re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@", re.I), r"\1[redacted]@"),
    # Named credentials in JSON/YAML/shell style: keep the name, hide the value.
    (re.compile(
        r"(?i)(\b(?:api[_-]?key|apikey|secret(?:[_-]?key)?|access[_-]?key(?:[_-]?id)?|"
        r"client[_-]?secret|auth(?:orization)?[_-]?token|refresh[_-]?token|"
        r"password|passwd|pwd|token)\b[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}\]]{6,})"
    ), r"\1[redacted]"),
    (re.compile(r"(?i)(\baws_secret_access_key\b[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}\]]{6,})"),
     r"\1[redacted]"),
    # Shell-style assignments: keep the name, hide the value.
    (re.compile(r"(?m)^(\s*(?:export\s+)?[A-Z][A-Z0-9_]{2,})\s*=\s*(.+)$"),
     r"\1=[redacted]"),
    (re.compile(r"\b([A-Z][A-Z0-9_]{2,})=(?:\"[^\"]*\"|'[^']*'|\S{6,})"), r"\1=[redacted]"),
    # Emails.
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[redacted:email]"),
    # Long high-entropy blobs (keys, signed URLs, base64 secrets). Git SHAs are
    # handled below so a short commit reference can still survive.
    (re.compile(r"\b(?=[A-Za-z0-9+/_-]*[0-9])(?=[A-Za-z0-9+/_-]*[A-Za-z])[A-Za-z0-9+/_-]{40,}={0,2}\b"),
     "[redacted:high-entropy]"),
    (re.compile(r"\b[0-9a-f]{48,}\b"), "[redacted:high-entropy]"),
]

# Home directories and user names inside paths.
_HOME_PATTERNS = [
    (re.compile(r"(?:/Users|/home|/mnt/[a-z]/Users)/[^/\s]+"), "~"),
    (re.compile(r"[A-Za-z]:\\\\?Users\\\\?[^\\\s]+", re.I), "~"),
]

# Things we must never store in full, even if they are not a credential.
_SENSITIVE_FILES = re.compile(
    r"(?:^|/)(?:\.env(?:\..*)?|\.netrc|\.pypirc|credentials(?:\.json)?|"
    r"id_(?:rsa|ed25519|ecdsa)|[^/]+\.(?:pem|p12|pfx|key))$",
    re.I,
)


def scrub(text: object) -> str:
    """Return text with secrets and private details replaced by markers."""
    if text is None:
        return ""
    s = str(text)
    for pattern, replacement in _PATTERNS:
        s = pattern.sub(replacement, s)
    for pattern, replacement in _HOME_PATTERNS:
        s = pattern.sub(replacement, s)
    return s


def looks_secret(text: object) -> bool:
    """True when scrubbing would change the text."""
    s = str(text or "")
    return scrub(s) != s


def is_sensitive_path(path: object) -> bool:
    return bool(_SENSITIVE_FILES.search(str(path or "").replace(os.sep, "/")))


def scrub_record(record: dict) -> dict:
    """Scrub every free-text field in a record, in place, and return it."""
    for key, value in list(record.items()):
        if isinstance(value, str):
            record[key] = scrub(value)
        elif isinstance(value, list):
            record[key] = [scrub(v) if isinstance(v, str) else v for v in value]
        elif isinstance(value, dict):
            for k, v in list(value.items()):
                if isinstance(v, str):
                    value[k] = scrub(v)
    return record


def scrub_obj(value):
    """Recursively scrub strings inside lists and dicts (used for state.json)."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        return [scrub_obj(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub_obj(item) for key, item in value.items()}
    return value


def safe_relative(path: object, project: Path) -> str | None:
    """Project-relative POSIX path, or None when the path is outside the project."""
    try:
        p = Path(str(path)).resolve()
        return p.relative_to(project.resolve()).as_posix()
    except Exception:
        return None


if __name__ == "__main__":
    import sys

    print(scrub(sys.stdin.read()))
