# Copyright (c) 2026 Prince Boafo. All rights reserved.
# Licensed under the PolyForm Noncommercial License 1.0.0 (see LICENSE).
# Commercial use requires a separate license from the author - see COMMERCIAL.md.

"""Approval gate for anything that writes machining files or changes stock.

A gated call made without approval only previews: it returns what would happen and an
approval code. Nothing is written. The same call made again with that code does the work.

An approval code is:
  - bound to exactly what was previewed: the job, the full price list, the full machine
    profile and the output folder (exports), or the arguments and the stock as it stood
    (inventory). Change any of it and the code no longer matches;
  - short-lived: it expires after MILLWORK_APPROVAL_TTL seconds (default 15 minutes);
  - single use: once it has been used it is refused, so it can't be replayed;
  - signed with a private key: MILLWORK_APPROVAL_SECRET if set (needed when several server
    instances share approvals), otherwise a random key created on first use and kept in
    MILLWORK_KEY_DIR (default ~/.millwork-mcp), readable only by its owner.

In the MCP server, clients that support elicitation ask the person directly; others get the
preview and the code, and the assistant must show the preview and get a yes first.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from pathlib import Path

DEFAULT_TTL = 15 * 60


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def fingerprint(obj) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()[:24]


def _key_dir() -> Path:
    return Path(os.environ.get("MILLWORK_KEY_DIR", Path.home() / ".millwork-mcp"))


def _secret() -> bytes:
    env = os.environ.get("MILLWORK_APPROVAL_SECRET")
    if env:
        return env.encode()
    d = _key_dir()
    key = d / "approval.key"
    if not key.exists():
        d.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
        except FileExistsError:
            pass            # another process made it first; use theirs
    return key.read_text().strip().encode()


def _ttl() -> int:
    try:
        return max(30, int(os.environ.get("MILLWORK_APPROVAL_TTL", DEFAULT_TTL)))
    except ValueError:
        return DEFAULT_TTL


def _mac(action: str, payload, ts: int) -> str:
    body = _canon({"action": action, "payload": payload, "issued": ts})
    return hmac.new(_secret(), body, hashlib.sha256).hexdigest()[:32]


def approval_code(action: str, payload, now: float | None = None) -> str:
    ts = int(now if now is not None else time.time())
    return f"{ts:x}-{_mac(action, payload, ts)}"


def check(action: str, payload, code: str | None, now: float | None = None) -> str | None:
    """None if the code approves this exact action; otherwise why not."""
    if not code:
        return "no approval code"
    try:
        ts_hex, mac = str(code).split("-", 1)
        ts = int(ts_hex, 16)
    except ValueError:
        return "not a valid approval code"
    if not hmac.compare_digest(mac, _mac(action, payload, ts)):
        return "the approval code is for a different job, price list, machine or folder"
    age = (now if now is not None else time.time()) - ts
    if age > _ttl() or age < -60:
        return f"the approval code expired (codes last {_ttl() // 60} minutes)"
    if _was_used(code):
        return "the approval code was already used - preview again for a new one"
    return None


def approved(action: str, payload, code: str | None) -> bool:
    return check(action, payload, code) is None


# ---------------------------------------------------------------- single use
def _used_path() -> Path:
    return _key_dir() / "used_approvals.json"


def _load_used() -> dict:
    try:
        return json.loads(_used_path().read_text())
    except (OSError, ValueError):
        return {}


def _was_used(code: str) -> bool:
    return code in _load_used()


def spend(code: str) -> bool:
    """Mark a code used. False if someone used it first (it must not run twice)."""
    from .inventory import _lock, _unlock
    p = _used_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_suffix(".lock"), "a+") as fh:
        _lock(fh)
        try:
            used = _load_used()
            if code in used:
                return False
            now = time.time()
            used = {c: t for c, t in used.items() if now - t < _ttl() + 3600}
            used[code] = now
            fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".used-")
            with os.fdopen(fd, "w") as f:
                json.dump(used, f)
            os.replace(tmp, p)
            return True
        finally:
            _unlock(fh)
