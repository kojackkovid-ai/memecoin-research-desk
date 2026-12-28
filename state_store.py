#!/usr/bin/env python3
"""Durable paper-ledger state store (Dec 28, 2026 persistence fix).

Root cause of the resets: state lived only in output/paper_live_state.json
on Render's free-tier ephemeral filesystem, so every restart/redeploy wiped
the four $100 ledgers, cycle count, AI budget counters and last AI decisions,
and load_state() re-seeded fresh $100 ledgers.

Fix: mirror the state JSON to a secret GitHub Gist (free, no new account or
spending; a classic PAT with ONLY the `gist` scope cannot touch repos).
Stdlib only, matching the rest of the desk (Render buildCommand is `true`).

Env (values set by John on Render only, never in code/logs/state):
  MEMECOIN_STATE_GIST_ID  id of the secret gist holding paper_live_state.json
  GITHUB_GIST_TOKEN       classic PAT, `gist` scope only

Unconfigured -> local file only, and the dashboard says so plainly.
Configured but failing -> local file still written, error type recorded in
state["persistence"] and shown on the dashboard; trading never blocks on it.
"""
from __future__ import annotations
import json, os, urllib.request

GIST_ID_ENV = "MEMECOIN_STATE_GIST_ID"
GIST_TOKEN_ENV = "GITHUB_GIST_TOKEN"
STATE_FILENAME = "paper_live_state.json"
API = "https://api.github.com"


def configured(env=None) -> bool:
    env = os.environ if env is None else env
    return bool((env.get(GIST_ID_ENV) or "").strip()
                and (env.get(GIST_TOKEN_ENV) or "").strip())


def _request(method: str, env, payload=None, opener=None):
    token = (env.get(GIST_TOKEN_ENV) or "").strip()
    gist_id = (env.get(GIST_ID_ENV) or "").strip()
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{API}/gists/{gist_id}", data=data, method=method,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "memecoin-research-desk"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=30) as r:
        return json.load(r)


def load_remote(env=None, opener=None) -> dict | None:
    """State dict from the gist, or None if unconfigured/empty/not a state."""
    env = os.environ if env is None else env
    if not configured(env):
        return None
    gist = _request("GET", env, opener=opener)
    entry = (gist.get("files") or {}).get(STATE_FILENAME) or {}
    content = entry.get("content")
    if entry.get("truncated") and entry.get("raw_url"):
        open_fn = opener or urllib.request.urlopen
        with open_fn(urllib.request.Request(entry["raw_url"]), timeout=30) as r:
            content = r.read().decode()
    if not content:
        return None
    state = json.loads(content)
    # seed/placeholder gists have no ledgers yet; treat as empty
    return state if isinstance(state, dict) and state.get("ledgers") else None


def save_remote(state: dict, env=None, opener=None) -> None:
    env = os.environ if env is None else env
    if not configured(env):
        return
    _request("PATCH", env, opener=opener, payload={
        "files": {STATE_FILENAME: {"content": json.dumps(state, indent=2)}}})


def pick_newer(local: dict | None, remote: dict | None) -> dict | None:
    """Whichever state has run more cycles wins (tie: later last_cycle_at).
    This is what stops a Render restart (fresh local seed, cycles=0) from
    clobbering the real ledgers, and stops a stale gist from clobbering a
    newer local run."""
    if not local:
        return remote
    if not remote:
        return local
    key = lambda s: (s.get("cycles", 0), str(s.get("last_cycle_at") or ""))
    return remote if key(remote) > key(local) else local
