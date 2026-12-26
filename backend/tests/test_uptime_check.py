"""Runs the API step of .github/workflows/uptime.yml against saved replies, without the network."""
from __future__ import annotations

import pathlib
import shutil
import subprocess
import textwrap

import pytest

WORKFLOW = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows" / "uptime.yml"
SH = shutil.which("sh")
UP = '{"status":"ok","version":"0.1.0","env":"production"}'

pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX shell")


def _run_api_step(tmp_path, code, headers="", body="", curl_exit=0):
    step = WORKFLOW.read_text(encoding="utf-8").split("- name: API\n", 1)[1]
    script = textwrap.dedent(step.split("run: |\n", 1)[1])
    (tmp_path / "reply_headers").write_text(headers, encoding="utf-8")
    (tmp_path / "reply_body").write_text(body, encoding="utf-8")
    fake_curl = (
        "curl() { cp reply_headers headers.txt; cp reply_body body.txt; "
        f"printf '%s' {code}; return {curl_exit}; }}\n"
    )
    done = subprocess.run([SH, "-e", "-c", fake_curl + script], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    return done.returncode, done.stdout


def test_healthy_reply_passes_without_a_warning(tmp_path):
    exit_code, out = _run_api_step(tmp_path, 200, body=UP)
    assert exit_code == 0 and "API is up" in out and "::" not in out


@pytest.mark.parametrize("code, headers", [
    (429, "HTTP/2 429\nserver: cloudflare\n"),              # the reply that failed on 24 and 25 December 2026
    (429, "HTTP/2 429\ncf-mitigated: challenge\n"),
    (403, "HTTP/2 403\ncf-mitigated: challenge\n"),
])
def test_held_back_reply_warns_and_never_says_up(tmp_path, code, headers):
    exit_code, out = _run_api_step(tmp_path, code, headers)
    assert exit_code == 0
    assert "::warning::" in out and "asleep or held back, not confirmed up" in out
    assert "API is up" not in out


@pytest.mark.parametrize("code, body, curl_exit", [
    (500, "", 0),
    (503, "", 0),
    (404, "", 0),
    (200, "<html>Service suspended</html>", 0),
    ("000", "", 28),                                        # no answer within the time limit
])
def test_real_failures_still_fail(tmp_path, code, body, curl_exit):
    exit_code, out = _run_api_step(tmp_path, code, f"HTTP/2 {code}\n", body, curl_exit)
    assert exit_code == 1 and f"::error::API check failed (HTTP {code})" in out
