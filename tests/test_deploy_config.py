"""Tests to verify deployment configuration safety.

These tests ensure that the app uses the correct database
depending on environment variables, and never silently creates
files when DATABASE_URL is missing.
"""
import os
import warnings
from contextlib import contextmanager
from pathlib import Path

import pytest

from src.config import get_database_uri, get_secret_key, get_session_cookie_secure
from tests.config import isolated_environment


@contextmanager
def env_override(**kwargs):
    """Temporarily override environment variables."""
    old = {k: os.environ.get(k) for k in kwargs}
    for k, v in kwargs.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_missing_database_url_falls_back_to_memory():
    """Without DATABASE_URL, the app should use in-memory SQLite."""
    with env_override(DATABASE_URL=None), pytest.warns(UserWarning, match="DATABASE_URL is not set"):
        assert get_database_uri() == "sqlite:///:memory:"


def test_missing_database_url_emits_warning():
    """Without DATABASE_URL, the app should warn the user."""
    with env_override(DATABASE_URL=None), warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        get_database_uri()
        assert len(w) == 1
        assert "DATABASE_URL is not set" in str(w[0].message)


def test_empty_database_url_falls_back_to_memory():
    """An empty or whitespace DATABASE_URL should also fall back to memory."""
    with env_override(DATABASE_URL="   "), pytest.warns(UserWarning, match="DATABASE_URL is not set"):
        assert get_database_uri() == "sqlite:///:memory:"


def test_explicit_database_url_is_used():
    """Setting DATABASE_URL should return that exact URI."""
    with env_override(DATABASE_URL="sqlite:////tmp/custom.db"):
        assert get_database_uri() == "sqlite:////tmp/custom.db"


def test_sqlite_parent_directory_is_created(tmp_path):
    """For file-based SQLite, the parent directory should be created."""
    db_path = tmp_path / "nested" / "dir" / "test.db"
    with env_override(DATABASE_URL=f"sqlite:////{db_path}"):
        get_database_uri()
        assert db_path.parent.exists()


def test_canonical_absolute_sqlite_url_creates_parent(tmp_path, monkeypatch):
    """Canonical absolute URLs (sqlite:////abs/path) must create the real
    parent directory, not a relative lookalike under the cwd."""
    monkeypatch.chdir(tmp_path)
    db_path = tmp_path / "real" / "prod.db"
    with env_override(DATABASE_URL=f"sqlite:///{db_path}"):  # canonical form: exactly 4 slashes
        get_database_uri()
        assert db_path.parent.exists()
        assert not (tmp_path / "tmp").exists()  # no relative junk tree


def test_test_config_uses_memory_db():
    """The test isolation helper must set DATABASE_URL to in-memory."""
    with isolated_environment():
        assert os.environ["DATABASE_URL"] == "sqlite:///:memory:"


def test_missing_secret_key_raises_in_production():
    """Production-style config must not silently use a fallback secret."""
    with env_override(SECRET_KEY=None, TESTING=None, FLASK_ENV=None, FLASK_DEBUG=None), pytest.raises(RuntimeError, match="SECRET_KEY"):
        get_secret_key()


def test_default_secret_key_raises_in_production():
    """The known fallback string must never be accepted in production."""
    with env_override(
        SECRET_KEY="your-secret-key-change-in-production",
        TESTING=None,
        FLASK_ENV=None,
        FLASK_DEBUG=None,
    ), pytest.raises(RuntimeError, match="SECRET_KEY"):
        get_secret_key()


def test_explicit_secret_key_is_used():
    """A configured non-default secret is accepted."""
    with env_override(SECRET_KEY="realistic-long-random-secret", TESTING=None, FLASK_ENV=None, FLASK_DEBUG=None):
        assert get_secret_key() == "realistic-long-random-secret"


def test_tests_can_use_deterministic_secret_key():
    """Tests should not need a real production secret."""
    with env_override(SECRET_KEY=None, TESTING="1", FLASK_ENV=None, FLASK_DEBUG=None):
        assert get_secret_key() == "test-secret-key"


def test_session_cookie_secure_defaults_true_in_production():
    """Production fails closed to secure cookies when ALLOW_INSECURE_COOKIES is unset or empty."""
    for value in (None, "", "   ", "false", "0"):
        with env_override(
            TESTING=None,
            FLASK_ENV=None,
            FLASK_DEBUG=None,
            SESSION_COOKIE_SECURE=None,
            ALLOW_INSECURE_COOKIES=value,
        ):
            assert get_session_cookie_secure() is True


def test_session_cookie_secure_allows_explicit_insecure_opt_in_in_production():
    """Production returns False only when ALLOW_INSECURE_COOKIES explicitly opts in."""
    for value in ("true", "1", "yes", " TRUE "):
        with env_override(
            TESTING=None,
            FLASK_ENV=None,
            FLASK_DEBUG=None,
            ALLOW_INSECURE_COOKIES=value,
        ):
            assert get_session_cookie_secure() is False


def test_session_cookie_secure_ignores_session_cookie_secure_false_in_production():
    """Production keeps secure cookies enabled when SESSION_COOKIE_SECURE=false lacks ALLOW_INSECURE_COOKIES."""
    with env_override(
        TESTING=None,
        FLASK_ENV=None,
        FLASK_DEBUG=None,
        SESSION_COOKIE_SECURE="false",
        ALLOW_INSECURE_COOKIES=None,
    ):
        assert get_session_cookie_secure() is True


def test_session_cookie_secure_non_production_behavior():
    """Non-production defaults to False and respects SESSION_COOKIE_SECURE=true."""
    with env_override(TESTING="1", FLASK_ENV=None, FLASK_DEBUG=None, SESSION_COOKIE_SECURE=None):
        assert get_session_cookie_secure() is False

    with env_override(TESTING="1", FLASK_ENV=None, FLASK_DEBUG=None, SESSION_COOKIE_SECURE="true"):
        assert get_session_cookie_secure() is True


def test_deploy_rsync_can_never_delete_instance_media():
    """rsync --delete must leave the VM's instance/ (DB + uploaded images) alone."""
    script = (Path(__file__).resolve().parent.parent / 'scripts' / 'deploy.sh').read_text()
    assert "--filter 'protect /instance/**'" in script
    assert "--exclude 'instance/'" in script


def test_deploy_backs_up_media():
    script = (Path(__file__).resolve().parent.parent / 'scripts' / 'deploy.sh').read_text()
    assert 'cp -al instance/media "$backup_dir/media"' in script
