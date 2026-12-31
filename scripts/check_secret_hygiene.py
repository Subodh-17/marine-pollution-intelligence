"""Repository secret-hygiene scanner.

Checks tracked, staged, and unignored untracked files for accidentally committed
credentials or private keys while ignoring known safe placeholder tokens. Never
prints matched secret values.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key_block",
        re.compile(r"-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "openai_api_key",
        re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{24,}\b"),
    ),
    (
        "anthropic_api_key",
        re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ),
    (
        "stripe_live_key",
        re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{16,}\b"),
    ),
    (
        "huggingface_token",
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    ),
    (
        "live_api_secret",
        re.compile(
            r"(?i)(?:AIS_LIVE_API_KEY|ENV_LIVE_API_KEY|GFW_API_TOKEN)\s*=\s*['\"]?(?!_env_|replace-with|your-|example|<|\$\{)([A-Za-z0-9_\-\.]{16,})(?!\s*\()"
        ),
    ),
    (
        "generic_secret_assignment",
        re.compile(
            r"(?i)\b(?:AUTH_SECRET_KEY|JWT_SECRET|SECRET_KEY|API_SECRET|PRIVATE_KEY)\b\s*[:=]\s*['\"]([^'\"\s]{16,})['\"]"
        ),
    ),
]

PLACEHOLDER_SUBSTRINGS = (
    "replace-with",
    "your-",
    "your_",
    "example",
    "placeholder",
    "changeme",
    "dev-only-insecure-default",
    "insecure-default",
    "dummy",
    "mock",
    "sample",
    "test-secret",
    "test_secret",
    "prod-only-strong-random-key",
    "prod-headers-test-secret",
    "prod-cors-test-secret",
    "prod-bootstrap-test-secret",
    "prod-test-secret",
    "dev-isolated-strong-secret",
    "local-dev-secret",
    "xxxxxxxx",
    "<your",
    "${",
)

SKIP_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".webp",
    ".pdf",
    ".onnx",
    ".pt",
    ".pth",
    ".sqlite",
    ".db",
    ".db-wal",
    ".db-shm",
    ".pyc",
    ".whl",
    ".zip",
}


def _is_safe_placeholder(line: str, match: re.Match[str]) -> bool:
    lower_line = line.lower()
    if any(tok in lower_line for tok in PLACEHOLDER_SUBSTRINGS):
        return True
    captured = match.group(1) if match.lastindex else match.group(0)
    # Ignore obvious repeated character test strings (e.g. "a" * 32 or "000000...")
    if len(set(captured)) <= 2:
        return True
    # Ignore regex definition literals inside source scanners themselves
    if "re.compile(" in line or "PATTERN" in line:
        return True
    return False


def _git_files() -> list[str]:
    files: set[str] = set()
    cmds = (
        ["git", "ls-files"],
        ["git", "diff", "--cached", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    for cmd in cmds:
        out = subprocess.check_output(cmd, cwd=REPO_ROOT, text=True, errors="replace")
        for line in out.splitlines():
            trimmed = line.strip()
            if trimmed:
                files.add(trimmed)
    return sorted(files)


def scan_lines(rel_path: str, lines: list[str]) -> list[tuple[str, int, str]]:
    """Scan lines from a file and return `(rel_path, line_number, pattern_name)` without secret values."""
    findings: list[tuple[str, int, str]] = []
    norm_rel = rel_path.replace("\\", "/")
    # Do not scan test fixtures that intentionally assert secret scanner regex behavior unless checked directly
    is_scanner_test = norm_rel == "backend/tests/test_check_secret_hygiene.py"
    if is_scanner_test:
        return findings
    for lineno, line in enumerate(lines, start=1):
        for name, pat in SECRET_PATTERNS:
            m = pat.search(line)
            if m and not _is_safe_placeholder(line, m):
                findings.append((rel_path, lineno, name))
    return findings


def main() -> int:
    findings: list[tuple[str, int, str]] = []
    for rel in _git_files():
        ext = os.path.splitext(rel)[1].lower()
        if ext in SKIP_EXTENSIONS:
            continue
        full = os.path.join(REPO_ROOT, rel)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, "r", encoding="utf-8", errors="ignore") as fh:
                findings.extend(scan_lines(rel, fh.read().splitlines()))
        except OSError:
            continue

    if findings:
        print("Secret hygiene violation(s) detected (secret values redacted):", file=sys.stderr)
        for rel, lineno, kind in findings:
            print(f"  {rel}:{lineno}: [{kind}] ***", file=sys.stderr)
        return 1

    print("Secret hygiene scan passed across tracked, staged, and untracked files (0 leaks).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
