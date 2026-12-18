"""Configuration and credential resolution for brassctl."""

from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

KEYRING_SERVICE = "brassctl"


class ConfigError(Exception):
    """User-facing configuration/credential error."""


def config_path() -> Path:
    override = os.environ.get("BRASSCTL_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "brassctl" / "config.toml"


def load_config(path: Path | None = None) -> dict[str, Any]:
    target = path or config_path()
    if not target.exists():
        return {}
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"could not read config {target}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    return json.dumps(str(value))


def save_config(data: dict[str, Any], path: Path | None = None) -> Path:
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lines = [f"{key} = {_toml_value(value)}" for key, value in sorted(data.items())]
    content = ("\n".join(lines) + "\n") if lines else ""
    temp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(temp, 0o600)
        os.replace(temp, target)
        os.chmod(target, 0o600)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ConfigError(f"could not write config {target}: {exc}") from exc
    return target


def validate_endpoint(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError("endpoint must be a valid http(s) URL")
    return url.rstrip("/")


def resolve_endpoint(cli_endpoint: str | None = None) -> str:
    raw = cli_endpoint or os.environ.get("BRASS_API_URL") or load_config().get("api_url")
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(
            "no Brass API endpoint configured; pass --endpoint or run "
            "`brassctl config set-endpoint URL`"
        )
    return validate_endpoint(raw.strip())


def _keyring_module() -> Any | None:
    try:
        import keyring  # type: ignore[import-not-found]
    except ImportError:
        return None
    return keyring


def _secret_tool_lookup(account: str) -> str | None:
    if not shutil.which("secret-tool"):
        return None
    try:
        result = subprocess.run(
            [
                "secret-tool",
                "lookup",
                "service",
                KEYRING_SERVICE,
                "username",
                account,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def keyring_lookup(endpoint: str) -> str | None:
    account = endpoint.rstrip("/")
    module = _keyring_module()
    if module is not None:
        try:
            value = module.get_password(KEYRING_SERVICE, account)
        except Exception:
            value = None
        if value:
            return str(value)
    return _secret_tool_lookup(account)


def keyring_store(endpoint: str, token: str) -> bool:
    account = endpoint.rstrip("/")
    module = _keyring_module()
    if module is not None:
        try:
            module.set_password(KEYRING_SERVICE, account, token)
            return True
        except Exception:
            pass
    if not shutil.which("secret-tool"):
        return False
    try:
        result = subprocess.run(
            [
                "secret-tool",
                "store",
                "--label",
                f"{KEYRING_SERVICE}:{account}",
                "service",
                KEYRING_SERVICE,
                "username",
                account,
            ],
            input=token,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def keyring_delete(endpoint: str) -> bool:
    account = endpoint.rstrip("/")
    deleted = False
    module = _keyring_module()
    if module is not None:
        try:
            module.delete_password(KEYRING_SERVICE, account)
            deleted = True
        except Exception:
            pass
    if shutil.which("secret-tool"):
        try:
            result = subprocess.run(
                [
                    "secret-tool",
                    "clear",
                    "service",
                    KEYRING_SERVICE,
                    "username",
                    account,
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            deleted = deleted or result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
    return deleted


def resolve_token(
    endpoint: str,
    token_env: str | None = None,
) -> tuple[str | None, str]:
    if token_env:
        value = os.environ.get(token_env)
        if not value:
            raise ConfigError(f"token environment variable {token_env} is not set")
        return value.strip(), "env"
    value = os.environ.get("BRASS_ADMIN_TOKEN")
    if value and value.strip():
        return value.strip(), "env"
    stored = keyring_lookup(endpoint)
    if stored:
        return stored, "keyring"
    config_token = load_config().get("token")
    if isinstance(config_token, str) and config_token.strip():
        return config_token.strip(), "file"
    return None, "none"


def store_token(endpoint: str, token: str) -> tuple[str, Path]:
    if keyring_store(endpoint, token):
        data = load_config()
        if "token" in data:
            data.pop("token", None)
            save_config(data)
        return "keyring", config_path()
    data = load_config()
    data["token"] = token
    path = save_config(data)
    return "file", path


def delete_token(endpoint: str) -> bool:
    removed = keyring_delete(endpoint)
    data = load_config()
    if isinstance(data.get("token"), str):
        data.pop("token", None)
        save_config(data)
        removed = True
    return removed


def set_endpoint(endpoint: str) -> Path:
    normalized = validate_endpoint(endpoint.strip())
    data = load_config()
    data["api_url"] = normalized
    return save_config(data)


def read_login_token(*, token_stdin: bool = False) -> str:
    if token_stdin:
        token = sys.stdin.readline().strip()
    else:
        token = getpass.getpass("Brass admin token: ").strip()
    if not token:
        raise ConfigError("token must not be empty")
    return token


def token_source_for_display(
    endpoint: str | None,
    token_env: str | None = None,
) -> str:
    if token_env:
        return "env" if os.environ.get(token_env) else "none"
    if os.environ.get("BRASS_ADMIN_TOKEN"):
        return "env"
    if endpoint and keyring_lookup(endpoint):
        return "keyring"
    data = load_config()
    if isinstance(data.get("token"), str) and data["token"].strip():
        return "file"
    return "none"
