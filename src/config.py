"""Application configuration."""
import os
import warnings
from datetime import timedelta
from pathlib import Path

DEFAULT_SECRET_KEY = 'your-secret-key-change-in-production'
TEST_SECRET_KEY = 'test-secret-key'
DEFAULT_SQLITE_PATH = Path(__file__).resolve().parent.parent / "instance" / "dev.db"
# Uploaded card images live next to the SQLite database on the VM's persistent
# disk. Override with MEDIA_ROOT (absolute path) to put them elsewhere.
DEFAULT_MEDIA_ROOT = Path(__file__).resolve().parent.parent / "instance" / "media"


def _sqlite_uri_from_path(path):
    """Return a SQLite URI and ensure its parent directory exists."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{path}"


def get_database_uri():
    """Get the database URI.

    SQLite is the only supported backend. A SQLite DATABASE_URL may still
    select a different database file (which is useful for tests), while
    PostgreSQL URLs are ignored rather than allowing the backend to vary by
    environment.
    """
    uri = os.environ.get("DATABASE_URL", "").strip()
    if not uri:
        warnings.warn(
            "DATABASE_URL is not set. Falling back to in-memory SQLite.",
            stacklevel=2,
        )
        return "sqlite:///:memory:"

    if not uri.startswith("sqlite:"):
        warnings.warn(
            "Only SQLite is supported. Ignoring DATABASE_URL and using the local SQLite database.",
            stacklevel=2,
        )
        return _sqlite_uri_from_path(DEFAULT_SQLITE_PATH)

    if uri.startswith("sqlite:////"):
        # Strip the scheme only ("sqlite:///"), keeping the leading "/" so
        # the path stays absolute.
        db_path = Path(uri.removeprefix("sqlite:///"))
        db_path.parent.mkdir(parents=True, exist_ok=True)
    return uri


def _is_non_production_environment():
    """Return True for test/development modes where a fallback secret is acceptable."""
    return (
        os.environ.get('TESTING') == '1'
        or os.environ.get('FLASK_ENV') in {'development', 'testing'}
        or os.environ.get('FLASK_DEBUG') == '1'
    )


def get_secret_key():
    """Get and validate the Flask secret key."""
    secret_key = os.environ.get('SECRET_KEY', '').strip()

    if _is_non_production_environment():
        return secret_key or TEST_SECRET_KEY

    if not secret_key or secret_key == DEFAULT_SECRET_KEY:
        raise RuntimeError(
            'SECRET_KEY must be set to a non-default value outside test/development environments.'
        )

    return secret_key


def get_session_cookie_secure():
    """Return whether session cookies require HTTPS.

    Fails closed (True) in production unless ALLOW_INSECURE_COOKIES opts in
    for temporary plain-HTTP deployments (e.g. IP-only access before TLS).
    """
    if _is_non_production_environment():
        return os.environ.get('SESSION_COOKIE_SECURE', 'false').lower() == 'true'

    return os.environ.get('ALLOW_INSECURE_COOKIES', '').strip().lower() not in {'1', 'true', 'yes'}


class Config:
    """Base configuration class."""

    SECRET_KEY = get_secret_key()
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB max request size

    PERMANENT_SESSION_LIFETIME = timedelta(days=30)
    SESSION_COOKIE_HTTPONLY = True
    # Fail closed: secure cookies are forced on in production so config drift
    # (a dropped env var) can't silently downgrade to plaintext-HTTP cookies.
    # Only dev/test (or an explicit ALLOW_INSECURE_COOKIES opt-in) may disable it.
    SESSION_COOKIE_SECURE = get_session_cookie_secure()
    SESSION_COOKIE_SAMESITE = 'Lax'

    SQLALCHEMY_DATABASE_URI = get_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Keep connections healthy for the file-backed SQLite database.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,  # Verify connections before using
        "pool_recycle": 300,    # Recycle connections after 5 minutes
    }

    # Hosted card images (see src/media.py).
    MEDIA_ROOT = os.environ.get('MEDIA_ROOT', '').strip() or str(DEFAULT_MEDIA_ROOT)
    MEDIA_MAX_BYTES = 5 * 1024 * 1024

    PREFERRED_URL_SCHEME = os.environ.get('PREFERRED_URL_SCHEME', 'http')

    # Optional public origin for links handed to other devices (e.g. the
    # pairing QR code). Empty means "derive it from the request", which is
    # right whenever TRUSTED_PROXY_COUNT matches the deployment.
    PUBLIC_BASE_URL = os.environ.get('PUBLIC_BASE_URL', '').strip()

    # Number of reverse proxies in front of the app whose X-Forwarded-For,
    # -Proto and -Host headers should be trusted (see src/app.py). 0 trusts
    # none, which is the only safe value when clients can reach the app
    # directly; set 1 behind a single proxy such as Caddy, nginx or exe.dev.
    TRUSTED_PROXY_COUNT = int(os.environ.get('TRUSTED_PROXY_COUNT', '0') or 0)

    # ID of the user every request is signed in as, without a password. Only
    # set by `calmcards serve --single-user USERNAME`, for private networks such
    # as a tailnet where reaching the server already proves who you are.
    SINGLE_USER_ID = None

    # Flask-Limiter: keep ENABLED=True so storage is initialized even in tests
    # (Flask-Limiter skips storage setup when disabled at init time, and Flask
    # refuses to re-register before_request handlers after the first request).
    # Tests that don't care about rate limiting flip `limiter.enabled = False`
    # at the attribute level, set in conftest.py.
    RATELIMIT_ENABLED = True
    RATELIMIT_HEADERS_ENABLED = True
    # A single VM can use in-memory rate-limit storage. Configure a shared
    # backend explicitly if the application is later scaled across processes.
    RATELIMIT_STORAGE_URI = os.environ.get('RATELIMIT_STORAGE_URI', 'memory://')

