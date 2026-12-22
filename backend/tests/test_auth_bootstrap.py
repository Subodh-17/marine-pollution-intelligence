"""Comprehensive unit, adversarial, and integration tests for M14 auth bootstrap CLI."""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import uuid
from contextlib import contextmanager

import pytest
from app import auth as auth_module
from app import auth_bootstrap
from app.config import INSECURE_DEFAULT_AUTH_SECRET_KEY, get_settings
from app.main import app
from app.persistence import db as pdb
from fastapi.testclient import TestClient

_STRONG_SECRET = "prod-secret-key-at-least-32-chars-0123456789"
_STRONG_PASSWORD = "Correct-Horse-Battery-Staple-2026!"


def _configure_prod_env(
    monkeypatch, tmp_path, *, db_url: str | None = None, **overrides
):
    db_file = tmp_path / "m14_bootstrap.db"
    env = {
        "APP_ENV": "production",
        "DATABASE_ENABLED": "true",
        "DATABASE_MANDATORY": "false",
        "DATABASE_PATH": str(db_file),
        "AUTH_ENABLED": "true",
        "AUTH_SECRET_KEY": _STRONG_SECRET,
        "AUTH_ALLOW_REGISTRATION": "false",
        "AUTH_OPERATOR_USERNAMES": "",
    }
    env.update(overrides)
    if db_url is None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        env["DATABASE_URL"] = db_url
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    pdb.init_db(allow_create=True)
    return db_file


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    yield
    get_settings.cache_clear()


def _run_cli_with_stdin(argv: list[str], stdin_text: str, monkeypatch, capsys):
    buf = io.StringIO(stdin_text)
    monkeypatch.setattr(auth_bootstrap.sys, "stdin", buf)
    rc = auth_bootstrap.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_missing_production_confirmation_refused(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    rc, out, err = _run_cli_with_stdin(
        ["--username", "first_op", "--expect-backend", "sqlite", "--password-stdin"],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert out == ""
    assert json.loads(err)["reason_code"] == "missing_production_confirmation"


def test_unexpected_production_confirmation_in_non_prod_refused(
    monkeypatch, tmp_path, capsys
):
    _configure_prod_env(monkeypatch, tmp_path, APP_ENV="development")
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "unexpected_production_confirmation"


def test_backend_mismatch_refused(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "postgresql",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "backend_mismatch"


def test_database_disabled_refused(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "database_disabled"


def test_auth_disabled_refused(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path, AUTH_ENABLED="false")
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "auth_disabled"


@pytest.mark.parametrize(
    "bad_secret",
    ["", "   ", "too-short-15chr", INSECURE_DEFAULT_AUTH_SECRET_KEY],
)
def test_weak_or_missing_secret_refused(monkeypatch, tmp_path, capsys, bad_secret):
    _configure_prod_env(monkeypatch, tmp_path, AUTH_SECRET_KEY=bad_secret)
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "weak_or_missing_auth_secret"


def test_registration_enabled_in_production_refused(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path, AUTH_ALLOW_REGISTRATION="true")
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "registration_enabled_in_production"


def test_password_cli_flag_rejected(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    rc = auth_bootstrap.main(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password",
            _STRONG_PASSWORD,
        ]
    )
    assert rc != 0
    captured = capsys.readouterr()
    assert _STRONG_PASSWORD not in captured.out
    assert _STRONG_PASSWORD not in captured.err


@pytest.mark.parametrize(
    "option", ["--password-stdin", "--expect-backend", "--confirm-production"]
)
def test_value_given_to_wrong_option_is_never_echoed(capsys, option):
    rc = auth_bootstrap.main(
        [
            "--username",
            "first_op",
            "--expect-backend",
            "sqlite",
            f"{option}={_STRONG_PASSWORD}",
        ]
    )
    captured = capsys.readouterr()
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert _STRONG_PASSWORD not in captured.out + captured.err


def test_missing_required_option_is_named(capsys):
    rc = auth_bootstrap.main(["--expect-backend", "sqlite"])
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert "required: --username" in capsys.readouterr().err


def test_non_tty_without_password_stdin_refused(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
        ],
        "",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err)["reason_code"] == "non_interactive_stdin"


@pytest.mark.parametrize(
    "bad_username,expected_reason",
    [
        ("", "invalid_username"),
        ("ab", "invalid_username"),
        ("Uppercase", "invalid_username"),
        (" leading", "invalid_username"),
        ("trailing ", "invalid_username"),
        ("trailing_newline\n", "invalid_username"),
        ("has space", "invalid_username"),
        ("1starts_digit", "invalid_username"),
        ("bad$char", "invalid_username"),
        ("a" * 65, "invalid_username"),
        ("anonymous", "reserved_username"),
    ],
)
def test_invalid_and_reserved_usernames_rejected(
    monkeypatch, tmp_path, bad_username, expected_reason
):
    _configure_prod_env(monkeypatch, tmp_path)
    with pytest.raises(auth_bootstrap.BootstrapError) as exc_info:
        auth_bootstrap.bootstrap_first_user(
            username=bad_username,
            password=_STRONG_PASSWORD,
            confirm_production=True,
            expect_backend="sqlite",
        )
    assert exc_info.value.exit_code == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert exc_info.value.reason_code == expected_reason


@pytest.mark.parametrize(
    "bad_password,expected_reason",
    [
        ("short-pass-12", "password_too_short"),
        ("a" * 257, "password_too_long"),
        ("                ", "password_invalid_whitespace"),
        ("  leading-space-pass-1234", "password_invalid_whitespace"),
        ("trailing-space-pass-1234  ", "password_invalid_whitespace"),
        ("X" * 24, "password_low_entropy"),
        ("prefix-first_op-suffix-1234", "password_contains_username"),
        ("password12345678", "password_denylisted"),
        ("operator12345678", "password_denylisted"),
    ],
)
def test_weak_passwords_rejected(monkeypatch, tmp_path, bad_password, expected_reason):
    _configure_prod_env(monkeypatch, tmp_path)
    with pytest.raises(auth_bootstrap.BootstrapError) as exc_info:
        auth_bootstrap.bootstrap_first_user(
            username="first_op",
            password=bad_password,
            confirm_production=True,
            expect_backend="sqlite",
        )
    assert exc_info.value.exit_code == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert exc_info.value.reason_code == expected_reason


def test_interactive_getpass_mismatch_rejected(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    fake_tty = io.StringIO()
    fake_tty.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(auth_bootstrap.sys, "stdin", fake_tty)
    answers = iter([_STRONG_PASSWORD, _STRONG_PASSWORD + "diff"])
    monkeypatch.setattr(
        auth_bootstrap.getpass, "getpass", lambda _prompt: next(answers)
    )

    rc = auth_bootstrap.main(
        ["--username", "first_op", "--confirm-production", "--expect-backend", "sqlite"]
    )
    captured = capsys.readouterr()
    assert rc == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(captured.err)["reason_code"] == "password_mismatch"
    assert _STRONG_PASSWORD not in captured.out
    assert _STRONG_PASSWORD not in captured.err


def test_empty_and_oversized_password_stdin_rejected(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    rc_empty, _, err_empty = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        "",
        monkeypatch,
        capsys,
    )
    assert rc_empty == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err_empty)["reason_code"] == "password_stdin_empty"

    rc_big, _, err_big = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        "Z" * 1200,
        monkeypatch,
        capsys,
    )
    assert rc_big == auth_bootstrap.EXIT_CONFIG_OR_INPUT
    assert json.loads(err_big)["reason_code"] == "password_too_long"


def test_existing_users_table_refused_without_flag(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path)
    auth_module.create_user("existing_user", _STRONG_PASSWORD)
    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "second_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        "Another-Strong-Password-2026!\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_ALREADY_BOOTSTRAPPED
    assert json.loads(err)["reason_code"] == "users_table_non_empty"
    assert auth_module._get_user_row("second_op") is None


def test_case_insensitive_duplicate_refused_and_never_overwrites(
    monkeypatch, tmp_path, capsys
):
    _configure_prod_env(monkeypatch, tmp_path)
    auth_module.create_user("First_Op", "Original-Strong-Password-2026!")
    before = dict(auth_module._get_user_row("First_Op"))

    rc, _, err = _run_cli_with_stdin(
        [
            "--username",
            "first_op",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
            "--allow-additional-user",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_DUPLICATE_USER
    assert json.loads(err)["reason_code"] == "duplicate_username"
    after = dict(auth_module._get_user_row("First_Op"))
    assert after == before
    assert (
        auth_module.authenticate("First_Op", "Original-Strong-Password-2026!") is True
    )
    assert auth_module.authenticate("First_Op", _STRONG_PASSWORD) is False


def test_concurrent_duplicate_creation_allows_only_one(monkeypatch, tmp_path):
    _configure_prod_env(monkeypatch, tmp_path)
    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    orig_connect = pdb._connect

    @contextmanager
    def _synchronized_connect():
        with orig_connect() as conn:
            yield conn

    def _worker(pw: str):
        barrier.wait()
        try:
            auth_bootstrap.bootstrap_first_user(
                username="race_op",
                password=pw,
                confirm_production=True,
                expect_backend="sqlite",
            )
            with lock:
                results.append(("ok", "ok"))
        except auth_bootstrap.BootstrapError as exc:
            with lock:
                results.append(("err", exc.reason_code))

    monkeypatch.setattr(pdb, "_connect", _synchronized_connect)
    t1 = threading.Thread(target=_worker, args=(_STRONG_PASSWORD,))
    t2 = threading.Thread(target=_worker, args=("Second-Strong-Password-2026!",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    outcomes = sorted(r[0] for r in results)
    assert outcomes == ["err", "ok"]
    err_reason = next(r[1] for r in results if r[0] == "err")
    assert err_reason in (
        "duplicate_username",
        "duplicate_username_race",
        "users_table_non_empty",
    )


def test_database_error_rolls_back_and_redacts_secrets(monkeypatch, tmp_path, caplog):
    _configure_prod_env(monkeypatch, tmp_path)
    leaked_dsn = "postgresql://secret_user:top_secret_pw@db.example:5432/prod"

    @contextmanager
    def _failing_conn():
        class _FakeConn:
            def execute(self, sql, params=()):
                if "COUNT(*)" in sql:

                    class _R:
                        def fetchone(self):
                            return {"cnt": 0}

                    return _R()
                if "LOWER(username)" in sql:

                    class _R:
                        def fetchone(self):
                            return None

                    return _R()
                raise RuntimeError(f"boom connecting to {leaked_dsn}")

        yield _FakeConn()

    with caplog.at_level(logging.DEBUG), monkeypatch.context() as mp:
        mp.setattr(pdb, "_connect", _failing_conn)
        with pytest.raises(auth_bootstrap.BootstrapError) as exc_info:
            auth_bootstrap.bootstrap_first_user(
                username="fail_op",
                password=_STRONG_PASSWORD,
                confirm_production=True,
                expect_backend="sqlite",
            )
    assert exc_info.value.exit_code == auth_bootstrap.EXIT_DB_ERROR
    assert "top_secret_pw" not in str(exc_info.value)
    assert _STRONG_PASSWORD not in caplog.text
    assert "top_secret_pw" not in caplog.text
    assert auth_module._get_user_row("fail_op") is None


def test_real_sqlite_rollback_on_post_insert_failure(monkeypatch, tmp_path):
    _configure_prod_env(monkeypatch, tmp_path)
    orig_connect = pdb._connect

    @contextmanager
    def _boom_after_yield():
        with orig_connect() as conn:
            yield conn
            raise RuntimeError("simulated crash before commit")

    with monkeypatch.context() as mp:
        mp.setattr(pdb, "_connect", _boom_after_yield)
        with pytest.raises(auth_bootstrap.BootstrapError) as exc_info:
            auth_bootstrap.bootstrap_first_user(
                username="rb_op",
                password=_STRONG_PASSWORD,
                confirm_production=True,
                expect_backend="sqlite",
            )
    assert exc_info.value.exit_code == auth_bootstrap.EXIT_DB_ERROR
    assert auth_module._get_user_row("rb_op") is None


def test_success_login_least_privilege_and_no_secret_leakage(
    monkeypatch, tmp_path, capsys, caplog
):
    _configure_prod_env(monkeypatch, tmp_path, AUTH_OPERATOR_USERNAMES="")
    with caplog.at_level(logging.DEBUG):
        rc, out, err = _run_cli_with_stdin(
            [
                "--username",
                "first_user",
                "--confirm-production",
                "--expect-backend",
                "sqlite",
                "--password-stdin",
            ],
            _STRONG_PASSWORD + "\n",
            monkeypatch,
            capsys,
        )
    assert rc == auth_bootstrap.EXIT_OK
    assert err == ""
    summary = json.loads(out)
    assert summary["outcome"] == "created"
    assert summary["username"] == "first_user"
    assert summary["effective_role"] == "user"
    assert summary["db_backend"] == "sqlite"

    row = dict(auth_module._get_user_row("first_user"))
    combined_logs = (
        out
        + err
        + caplog.text
        + json.dumps([r.__dict__ for r in caplog.records], default=str)
    )
    for forbidden in (
        _STRONG_PASSWORD,
        _STRONG_SECRET,
        row["password_hash"],
        row["salt"],
    ):
        assert forbidden not in combined_logs

    client = TestClient(app)
    login = client.post(
        "/api/auth/login", json={"username": "first_user", "password": _STRONG_PASSWORD}
    )
    assert login.status_code == 200
    body = login.json()
    assert body["role"] == "user"
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json() == {"username": "first_user", "role": "user", "auth_enabled": True}
    assert client.get("/api/routes/spills", headers=headers).status_code == 200
    assert client.get("/api/command-center", headers=headers).status_code == 200
    assert client.get("/api/artifacts/audit", headers=headers).status_code == 403


def test_configured_operator_gets_operator_role(monkeypatch, tmp_path, capsys):
    _configure_prod_env(monkeypatch, tmp_path, AUTH_OPERATOR_USERNAMES="ops_user")
    rc, out, _ = _run_cli_with_stdin(
        [
            "--username",
            "ops_user",
            "--confirm-production",
            "--expect-backend",
            "sqlite",
            "--password-stdin",
        ],
        _STRONG_PASSWORD + "\n",
        monkeypatch,
        capsys,
    )
    assert rc == auth_bootstrap.EXIT_OK
    assert json.loads(out)["effective_role"] == "operator"
    client = TestClient(app)
    login = client.post(
        "/api/auth/login", json={"username": "ops_user", "password": _STRONG_PASSWORD}
    )
    assert login.status_code == 200
    assert login.json()["role"] == "operator"


def test_postgres_bootstrap_if_available(monkeypatch):
    pg_url = os.environ.get("TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("TEST_POSTGRES_URL not set")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_URL", pg_url)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", _STRONG_SECRET)
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "false")
    monkeypatch.setenv("AUTH_OPERATOR_USERNAMES", "")
    get_settings.cache_clear()

    uname = f"pgop_{uuid.uuid4().hex[:8]}"
    res = auth_bootstrap.bootstrap_first_user(
        username=uname,
        password=_STRONG_PASSWORD,
        confirm_production=True,
        expect_backend="postgresql",
    )
    assert res["outcome"] == "created"
    assert res["db_backend"] == "postgresql"
    assert res["effective_role"] == "user"
    assert auth_module.authenticate(uname, _STRONG_PASSWORD) is True

    with pytest.raises(auth_bootstrap.BootstrapError) as exc_info:
        auth_bootstrap.bootstrap_first_user(
            username=uname.upper() if uname.upper() != uname else uname,
            password="Another-Strong-Password-2026!",
            confirm_production=True,
            expect_backend="postgresql",
            allow_additional_user=True,
        )
    assert exc_info.value.exit_code in (
        auth_bootstrap.EXIT_CONFIG_OR_INPUT,
        auth_bootstrap.EXIT_DUPLICATE_USER,
    )
