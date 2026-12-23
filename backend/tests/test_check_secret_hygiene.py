"""Unit tests for scripts/check_secret_hygiene.py and scripts/run_e2e_backend.py."""
from __future__ import annotations

import importlib.util
import pathlib

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_secret_hygiene_detects_modern_providers_and_ignores_placeholders():
    scanner = _load_script("check_secret_hygiene")
    sample_lines = [
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN ENCRYPTED PRIVATE KEY-----",
        "openai=sk-proj-" + ("AbCd1234" * 4),
        "anthropic=sk-ant-" + ("XyZ98765" * 4),
        "google=AIza" + ("B1c2D3e4F5g6H7i8J9k0L1m2N3o4P5q6R7s"),
        "slack=xoxb-1234567890-abcdefghi",
        "stripe=rk_live_" + ("9z8y7x6w5v4u3t2s"),
        "hf=hf_" + ("aBcDeFgHiJkLmNoPqRsTuVwXyZ"),
        'JWT_SECRET = "super-real-production-jwt-secret-998877"',
        # Documented safe placeholders MUST NOT trigger false positives:
        "JWT_SECRET = 'your-secret-key-placeholder-here'",
        "AIS_LIVE_API_KEY=replace-with-your-key-12345678",
    ]
    findings = scanner.scan_lines("config/sample.env", sample_lines)
    kinds = [kind for _, _, kind in findings]
    assert kinds == [
        "private_key_block",
        "private_key_block",
        "openai_api_key",
        "anthropic_api_key",
        "google_api_key",
        "slack_token",
        "stripe_live_key",
        "huggingface_token",
        "generic_secret_assignment",
    ]


def test_safe_rmtree_never_follows_symlink_or_junction(tmp_path):
    runner = _load_script("run_e2e_backend")
    protected = tmp_path / "protected_target"
    protected.mkdir()
    precious = protected / "keep_me.txt"
    precious.write_text("must survive", encoding="utf-8")

    scratch = tmp_path / "scratch_e2e"
    scratch.mkdir()
    link_path = scratch / "linked_dir"
    try:
        link_path.symlink_to(protected, target_is_directory=True)
    except OSError:
        # Windows non-elevated symlink skipped; verify direct regular cleanup works cleanly
        (scratch / "e2e.db").write_text("tmp", encoding="utf-8")
        runner._safe_rmtree_no_junctions(str(scratch))
        assert not scratch.exists()
        assert precious.exists()
        return

    runner._safe_rmtree_no_junctions(str(scratch))
    assert not scratch.exists()
    assert precious.exists() and precious.read_text(encoding="utf-8") == "must survive"
