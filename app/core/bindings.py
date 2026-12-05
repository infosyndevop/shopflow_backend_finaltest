"""
app/core/bindings.py
====================
Abstraction layer for accessing Cloudflare Python Workers environment bindings,
secrets, and Hyperdrive configuration from FastAPI requests, middleware, and
scheduled handlers.

In Cloudflare Python Workers:
- Environment variables, secrets, and bindings (such as HYPERDRIVE) are injected
  into `request.scope["env"]` for HTTP requests and `env` for `scheduled()`.
- They do NOT automatically appear in `os.environ` or a `.env` file.

This module bridges Worker `env` bindings with local CPython development/test
environments via a request-scoped ContextVar and explicit precedence rules:
  1. Active Cloudflare Worker `env` binding (from `request.scope["env"]` or `scheduled(env)`)
  2. Process `os.environ` / Pydantic `settings` (for local dev, CI, and pytest)
"""

from contextvars import ContextVar, Token
import os
import sys
from typing import Any, Optional

from fastapi import Request


_worker_env_var: ContextVar[Optional[Any]] = ContextVar("cf_worker_env", default=None)

_INSECURE_JWT_PLACEHOLDERS = frozenset({
    "default-insecure-secret-key-change-in-production",
    "secret",
    "changeme",
    "password",
    "jwt-secret",
    "123456",
    "admin",
})


def set_worker_env(env: Any) -> Token:
    """Bind the active Cloudflare Worker `env` object to the current async context."""
    return _worker_env_var.set(env)


def reset_worker_env(token: Token) -> None:
    """Restore the previous Worker `env` binding in the current async context."""
    _worker_env_var.reset(token)


def get_worker_env() -> Optional[Any]:
    """Return the active Cloudflare Worker `env` object, if any."""
    return _worker_env_var.get()


def get_env_from_request(request: Optional[Request]) -> Optional[Any]:
    """Extract Cloudflare Worker `env` from a FastAPI/Starlette Request scope."""
    if request is not None:
        scope = getattr(request, "scope", None)
        if isinstance(scope, dict) and scope.get("env") is not None:
            return scope["env"]
    return get_worker_env()


def is_pyodide_runtime() -> bool:
    """Return True when executing inside Pyodide / Cloudflare Python Workers."""
    return "pyodide" in sys.modules or sys.platform == "emscripten"


def _read_attr_or_key(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    val = getattr(obj, name, None)
    # Pyodide JsProxy undefined/null check
    if val is not None and type(val).__name__ == "JsUndefined":
        return None
    return val


def get_binding(name: str, env: Any = None, default: Any = None) -> Any:
    """
    Resolve a configuration value or secret with strict precedence:
      1. Explicit `env` argument (Cloudflare Worker env)
      2. Active ContextVar Worker `env`
      3. `os.environ`
      4. `default`
    """
    active_env = env if env is not None else get_worker_env()
    if active_env is not None:
        val = _read_attr_or_key(active_env, name)
        if val is not None and val != "":
            return val

    os_val = os.getenv(name)
    if os_val is not None and os_val != "":
        return os_val

    return default


def get_hyperdrive_binding(env: Any = None) -> Optional[Any]:
    """
    Retrieve the Cloudflare Hyperdrive binding (`HYPERDRIVE`) from Worker `env`.
    Returns None if not running with a Hyperdrive binding.
    """
    active_env = env if env is not None else get_worker_env()
    if active_env is None:
        return None
    return _read_attr_or_key(active_env, "HYPERDRIVE")


def get_runtime_setting(name: str, env: Any = None, default: Any = None) -> Any:
    """
    Resolve a ShopFlow setting from Cloudflare Worker `env` first, then `settings`.
    Handles boolean coercion for string env vars like `"true"` / `"false"`.
    """
    val = get_binding(name, env=env, default=None)
    if val is not None:
        return val

    from app.core.config import settings
    return getattr(settings, name, default)


def get_runtime_bool(name: str, env: Any = None, default: bool = False) -> bool:
    val = get_runtime_setting(name, env=env, default=default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def get_runtime_float(name: str, env: Any = None, default: float = 0.0) -> float:
    val = get_runtime_setting(name, env=env, default=default)
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def get_runtime_int(name: str, env: Any = None, default: int = 0) -> int:
    val = get_runtime_setting(name, env=env, default=default)
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def is_production_env(env: Any = None) -> bool:
    app_env = str(get_runtime_setting("APP_ENV", env=env, default="development")).strip().lower()
    return app_env in ("production", "prod")


def validate_runtime_configuration(env: Any = None) -> None:
    """
    Fail-closed validation for production deployments.
    Ensures mandatory secrets and database bindings are present and never
    silently fall back to development defaults or localhost PostgreSQL.
    """
    if not is_production_env(env=env):
        return

    secret = str(get_runtime_setting("JWT_SECRET_KEY", env=env, default="") or "").strip()
    if not secret:
        raise RuntimeError(
            "CRITICAL SECURITY ERROR: JWT_SECRET_KEY secret is missing in production."
        )
    if secret.lower() in _INSECURE_JWT_PLACEHOLDERS or len(secret) < 32:
        raise RuntimeError(
            "CRITICAL SECURITY ERROR: Insecure or short JWT_SECRET_KEY detected in production. "
            "Must be at least 32 characters and not a default placeholder."
        )

    hd = get_hyperdrive_binding(env=env)
    if hd is None:
        db_url = str(get_runtime_setting("DATABASE_URL", env=env, default="") or "").strip()
        if not db_url or "localhost" in db_url or "127.0.0.1" in db_url:
            raise RuntimeError(
                "CRITICAL CONFIGURATION ERROR: Production requires a Cloudflare HYPERDRIVE "
                "binding or an explicit non-localhost DATABASE_URL."
            )
