"""One sign-in for services that share an OAuth login (Swiggy Food, Instamart and Dineout).

The three Swiggy MCP servers are one OAuth protected resource (https://mcp.swiggy.com, a
single authorization server), so a token issued to one of them works on all three. mcp-remote
still keeps a separate token file per server URL, so on its own it asks for three browser
logins. Servers marked with the same `"sharedLogin"` group in mcp_config.json share one:
when a member has no usable token, the newest valid token of another member is copied to it
(with the client registration it belongs to).

Copies are independent afterwards: each mcp-remote refreshes its own copy. That is safe
because Swiggy's refresh rotation does not revoke earlier tokens (verified 2026-12-05: the
original token kept working, and refreshing again, after a refresh). A token is never copied
over another member's valid token, or between two different accounts.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from .mcp_bridge import DEFAULT_CONFIG, auth_files

# A token this close to expiry is not worth copying: mcp-remote would refresh it right away.
MIN_VALIDITY_SECONDS = 300


def groups(config: Path = DEFAULT_CONFIG) -> dict[str, list[tuple[str, str]]]:
    """Group name -> [(server key, server URL)] in config order."""
    out: dict[str, list[tuple[str, str]]] = {}
    for key, entry in json.loads(Path(config).read_text()).get("mcpServers", {}).items():
        group = entry.get("sharedLogin")
        url = next((a for a in entry.get("args", []) if isinstance(a, str) and a.startswith("https://")), None)
        if group and url:
            out.setdefault(group, []).append((key, url))
    return out


def group_of(key: str, config: Path = DEFAULT_CONFIG) -> tuple[str, list[tuple[str, str]]] | None:
    for name, members in groups(config).items():
        if any(k == key for k, _ in members):
            return name, members
    return None


def expand(keys: list[str], config: Path = DEFAULT_CONFIG) -> list[str]:
    """Keys plus every server that shares a login with one of them (for logout)."""
    out = list(keys)
    for key in keys:
        found = group_of(key, config)
        for member, _ in found[1] if found else []:
            if member not in out:
                out.append(member)
    return out


def _token_file(url: str) -> Path | None:
    return next((p for p in auth_files(url) if p.name.endswith("_tokens.json")), None)


def _read(path: Path | None) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text()) if path else None
    except (OSError, ValueError):
        return None  # missing, or being replaced by a refresh right now
    return data if isinstance(data, dict) else None


def _valid(tokens: dict[str, Any] | None, now: float) -> bool:
    if not tokens or not tokens.get("access_token"):
        return False
    expires_at = tokens.get("expires_at")  # mcp-remote stores milliseconds since the epoch
    return isinstance(expires_at, (int, float)) and expires_at / 1000 > now + MIN_VALIDITY_SECONDS


def _owner(tokens: dict[str, Any] | None) -> str | None:
    """A digest of the account the token belongs to (JWT user_id / sub claim), if readable."""
    token = (tokens or {}).get("access_token")
    if not isinstance(token, str) or token.count(".") != 2 or len(token) > 64_000:
        return None
    try:
        body = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return None
    if not isinstance(claims, dict):
        return None
    subject = claims.get("user_id") or claims.get("sub")
    return hashlib.sha256(str(subject).encode()).hexdigest() if subject else None


def _write(path: Path, data: dict[str, Any]) -> None:
    """Owner-only atomic write, like mcp-remote's own."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def share(config: Path = DEFAULT_CONFIG, only: list[str] | None = None, now: float | None = None) -> list[str]:
    """Give members without a usable token the group's newest valid login.

    Returns the server keys that received a copy. `only` limits which members may receive one.
    """
    now = time.time() if now is None else now
    copied: list[str] = []
    for members in groups(config).values():
        state = []
        for key, url in members:
            path = _token_file(url)
            state.append((key, url, path, _read(path)))
        sources = [s for s in state if _valid(s[3], now)]
        if not sources:
            continue
        _, src_url, src_path, src_tokens = max(sources, key=lambda s: s[3]["expires_at"])
        owner = _owner(src_tokens)
        src_client = src_path.with_name(src_path.name.replace("_tokens.json", "_client_info.json"))
        client = _read(src_client)
        for key, url, path, tokens in state:
            if url == src_url or _valid(tokens, now) or (only is not None and key not in only):
                continue
            if tokens and owner and _owner(tokens) and _owner(tokens) != owner:
                continue  # an expired login of a different account: leave it for a real sign-in
            # Same mcp-remote version folder as the source; file names are md5(server URL).
            stem = hashlib.md5(url.encode()).hexdigest()
            if client is not None:
                _write(src_path.parent / f"{stem}_client_info.json", client)
            _write(src_path.parent / f"{stem}_tokens.json", src_tokens)
            copied.append(key)
    return copied


def describe(copied: list[str]) -> str:
    return f"Shared your existing login with: {', '.join(copied)}." if copied else ""

