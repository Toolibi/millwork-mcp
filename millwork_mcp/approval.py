# Copyright (c) 2026 Prince Boafo. All rights reserved.
# Licensed under the PolyForm Noncommercial License 1.0.0 (see LICENSE).
# Commercial use requires a separate license from the author - see COMMERCIAL.md.

"""Approval gate for anything that writes machining files or changes stock.

A gated call made without approval only previews: it returns what would happen and an
approval code tied to exactly that input (job, pricing, current stock). Nothing is written.
The same call made again with that code does the work. Change one cabinet, one price or
one stock figure and the old code no longer matches, so a person always approves the
version that actually runs.

In the MCP server, clients that support elicitation ask the person directly; others get
the preview and the code, and the assistant must show the preview and get a yes before
calling again. Set MILLWORK_APPROVAL_SECRET so codes can't be worked out from the input.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def approval_code(action: str, payload) -> str:
    secret = os.environ.get("MILLWORK_APPROVAL_SECRET", "millwork-mcp").encode()
    digest = hmac.new(secret, _canon({"action": action, "payload": payload}), hashlib.sha256)
    return digest.hexdigest()[:16]


def approved(action: str, payload, code: str | None) -> bool:
    return bool(code) and hmac.compare_digest(str(code), approval_code(action, payload))


def fingerprint(obj) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()[:16]
