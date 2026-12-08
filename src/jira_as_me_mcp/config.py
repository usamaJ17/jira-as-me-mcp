"""Credential storage.

The API token goes in the OS keychain (macOS Keychain, Windows Credential
Manager, Linux Secret Service). The site URL and email go in a small JSON file
that only the current user can read. If no keychain is available, the token
falls back to that same private file.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE = "jira-as-me-mcp"


class ConfigError(Exception):
    """Credentials are present but unusable. The message is safe to show."""


@dataclass(frozen=True)
class Credentials:
    site: str  # https://your-company.atlassian.net, used for browse links
    email: str
    token: str
    api_base: str  # where REST calls go: the site, or Atlassian's API gateway for scoped tokens
    source: str  # "environment", "keychain" or "file"

    def __repr__(self) -> str:  # never let the token end up in a log or traceback
        return f"Credentials(site={self.site!r}, email={self.email!r}, source={self.source!r})"


def config_dir() -> Path:
    override = os.environ.get("JIRA_AS_ME_MCP_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "jira-as-me-mcp"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "jira-as-me-mcp"


def _config_path() -> Path:
    return config_dir() / "config.json"


def normalize_site(raw: str) -> str:
    """Turn 'acme', 'acme.atlassian.net' or a full Jira URL into 'https://acme.atlassian.net'."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Enter your Jira site, for example your-company.atlassian.net.")
    if "://" not in raw:
        if "." not in raw.split("/")[0]:
            raw = raw.split("/")[0] + ".atlassian.net"
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ValueError("The Jira site must use https://, so your token is never sent unencrypted.")
    if parts.username or parts.password:
        raise ValueError("Leave your email and token out of the site URL.")
    host = (parts.hostname or "").lower()
    if not host or "." not in host:
        raise ValueError("That doesn't look like a Jira site address.")
    port = f":{parts.port}" if parts.port and parts.port != 443 else ""
    return f"https://{host}{port}"


def keychain_name() -> str | None:
    """Human name of the usable OS keychain, or None if there isn't one."""
    try:
        backend = keyring.get_keyring()
    except Exception:
        return None
    module = type(backend).__module__
    if "fail" in module or "null" in module:
        return None
    if sys.platform == "darwin":
        return "your macOS Keychain"
    if os.name == "nt":
        return "Windows Credential Manager"
    return "your system keyring"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(text)
    finally:
        if fd != -1:
            os.close(fd)
    os.replace(tmp, path)


def read_config() -> dict:
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError(f"Couldn't read {_config_path()}: {e}. Run setup again.") from e
    return data if isinstance(data, dict) else {}


def _account(site: str, email: str) -> str:
    return f"{email}|{site}"


def load() -> Credentials | None:
    """Current credentials, or None if setup hasn't been done yet."""
    env_token = os.environ.get("JIRA_API_TOKEN", "").strip()
    if env_token:
        site, email = os.environ.get("JIRA_BASE_URL", ""), os.environ.get("JIRA_EMAIL", "").strip()
        if not site or not email:
            raise ConfigError("JIRA_API_TOKEN is set, so JIRA_BASE_URL and JIRA_EMAIL must be set too.")
        try:
            site = normalize_site(site)
        except ValueError as e:
            raise ConfigError(f"JIRA_BASE_URL: {e}") from e
        api_base = os.environ.get("JIRA_API_BASE", "").rstrip("/") or site
        return Credentials(site, email, env_token, api_base, "environment")

    cfg = read_config()
    site, email = cfg.get("site"), cfg.get("email")
    if not site or not email:
        return None
    if cfg.get("token_store") == "file":
        token = cfg.get("token")
    else:
        try:
            token = keyring.get_password(SERVICE, _account(site, email))
        except KeyringError as e:
            raise ConfigError(f"Couldn't read your Jira token from the keychain ({e}). Run setup again.") from e
    if not token:
        return None
    return Credentials(site, email, token, cfg.get("api_base") or site, cfg.get("token_store", "keychain"))


def save(site: str, email: str, token: str, api_base: str) -> str:
    """Store credentials. Returns a description of where the token went."""
    old = {}
    try:
        old = read_config()
    except ConfigError:
        pass

    cfg = {"site": site, "email": email, "api_base": api_base}
    where = keychain_name()
    stored_in_keychain = False
    if where:
        try:
            keyring.set_password(SERVICE, _account(site, email), token)
            stored_in_keychain = True
        except KeyringError:
            pass
    if stored_in_keychain:
        cfg["token_store"] = "keychain"
    else:
        cfg["token_store"] = "file"
        cfg["token"] = token
        where = f"{_config_path()}, readable only by your user"
    _write_private(_config_path(), json.dumps(cfg, indent=2) + "\n")

    # Don't leave the previous account's token behind in the keychain.
    if old.get("token_store", "keychain") == "keychain" and old.get("site") and old.get("email"):
        if _account(old["site"], old["email"]) != _account(site, email):
            _delete_keychain(old["site"], old["email"])
    return where


def _delete_keychain(site: str, email: str) -> None:
    try:
        keyring.delete_password(SERVICE, _account(site, email))
    except (PasswordDeleteError, KeyringError):
        pass


def clear() -> bool:
    """Remove saved credentials. Returns True if anything was removed."""
    try:
        cfg = read_config()
    except ConfigError:
        cfg = {}
    if cfg.get("site") and cfg.get("email"):
        _delete_keychain(cfg["site"], cfg["email"])
    try:
        _config_path().unlink()
        return True
    except FileNotFoundError:
        return bool(cfg)
