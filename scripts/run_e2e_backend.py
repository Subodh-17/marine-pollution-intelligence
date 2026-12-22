"""Launches an isolated ephemeral backend instance for Playwright E2E tests.

Guarantees:
- Uses a fresh temporary database and artifacts directory under tempfile.mkdtemp,
  leaving `backend/data/app.db` completely untouched.
- Handles SIGINT / SIGTERM / SIGBREAK (Windows) and exit cleanup deterministically,
  terminating or killing child uvicorn processes and deleting only the temporary
  workspace without descending into symlinks or Windows directory junctions.
"""
from __future__ import annotations

import atexit
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")


def _is_reparse_or_link(path: str) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        except OSError:
            return False
    return False


def _safe_rmtree_no_junctions(root_path: str) -> None:
    """Recursively deletes a temp tree without ever traversing symlinks or junctions."""
    if not os.path.lexists(root_path):
        return
    if _is_reparse_or_link(root_path):
        try:
            os.unlink(root_path)
        except OSError:
            pass
        return
    if not os.path.isdir(root_path):
        try:
            os.unlink(root_path)
        except OSError:
            pass
        return
    try:
        entries = list(os.scandir(root_path))
    except OSError:
        return
    for entry in entries:
        child = entry.path
        if _is_reparse_or_link(child):
            try:
                os.unlink(child)
            except OSError:
                pass
        elif entry.is_dir(follow_symlinks=False):
            _safe_rmtree_no_junctions(child)
        else:
            try:
                os.unlink(child)
            except OSError:
                pass
    try:
        os.rmdir(root_path)
    except OSError:
        pass


def main() -> int:
    tmp_dir = tempfile.mkdtemp(prefix="mpi_e2e_")
    db_path = os.path.join(tmp_dir, "e2e.db")
    art_dir = os.path.join(tmp_dir, "artifacts")
    os.makedirs(art_dir, exist_ok=True)

    env = os.environ.copy()
    env["APP_ENV"] = "development"
    env["ENV_PROVIDER"] = "synthetic"
    env["AUTH_ENABLED"] = env.get("E2E_AUTH_ENABLED", "true")
    env["AUTH_ALLOW_REGISTRATION"] = "true"
    env["AUTH_SECRET_KEY"] = "e2e-isolated-test-secret-key-0123456789"
    env["DEMO_USERNAME"] = env.get("DEMO_USERNAME", "e2e_operator")
    env["DEMO_PASSWORD"] = env.get("DEMO_PASSWORD", "E2eOperatorPass123!")
    env["CORS_ALLOWED_ORIGINS"] = "*"
    env["DATABASE_ENABLED"] = "true"
    env["DATABASE_MANDATORY"] = "true"
    env["DATABASE_CREATE_IF_MISSING"] = db_path
    env["DATABASE_PATH"] = db_path
    env["ARTIFACTS_DIR"] = art_dir
    env["MAX_CONCURRENT_INFERENCE"] = env.get("MAX_CONCURRENT_INFERENCE", "2")
    env["PROCESSING_TIMEOUT_SECONDS"] = env.get("PROCESSING_TIMEOUT_SECONDS", "30")
    env["PYTHONUNBUFFERED"] = "1"

    proc: subprocess.Popen[bytes] | None = None
    cleaned = False

    def _cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        # Brief settle on Windows so SQLite file handles close cleanly before unlink
        for _ in range(5):
            if not os.path.exists(tmp_dir):
                break
            _safe_rmtree_no_junctions(tmp_dir)
            if not os.path.exists(tmp_dir):
                break
            time.sleep(0.1)

    atexit.register(_cleanup)

    def _handle_signal(signum, _frame):
        _cleanup()
        raise SystemExit(128 + signum)

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            os.environ.get("E2E_BACKEND_PORT", "18001"),
            "--workers",
            "1",
        ],
        cwd=BACKEND_DIR,
        env=env,
    )
    try:
        return proc.wait()
    finally:
        _cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
