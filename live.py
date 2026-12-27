#!/usr/bin/env python3
"""LIVE READ-ONLY side. Public data only.

STRICT BOUNDARY: no private keys, no seed phrases, no signing, no transactions,
no orders/swaps. "Connected wallet" = a PUBLIC Solana address John pastes in;
we only read its public balances/token accounts via public RPC.
Never ask for or accept a private key/seed — config validation rejects them.
"""
from __future__ import annotations
import json, os, re, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path
from desk import Snapshot, make_adapters

ROOT = Path(__file__).parent
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
DEXSCREENER = "https://api.dexscreener.com/latest/dex/tokens/"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
LAMPORTS = 1_000_000_000
# Solana public address: base58, 32-44 chars, no 0OIl
_ADDR = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
# Things that must NEVER be entered: seed phrases (12/24 words), long hex/base58 keys
_SEED = re.compile(r"^([a-z]+\s+){11,23}[a-z]+$")

class ReadOnlyViolation(Exception): pass

def validate_public_address(addr: str) -> str:
    a = (addr or "").strip()
    if _SEED.match(a.lower()):
        raise ReadOnlyViolation("That looks like a seed phrase. NEVER enter it anywhere. Public address only.")
    if len(a) > 44 or " " in a:
        raise ReadOnlyViolation("Not a public address (too long / contains spaces). Public address only — never a private key.")
    if not _ADDR.match(a):
        raise ReadOnlyViolation("Invalid Solana public address format (base58, 32-44 chars).")
    return a

def load_config(path: Path | None = None) -> dict:
    p = path or ROOT / "config.json"
    cfg = {"public_address": "", "rpc_url": DEFAULT_RPC, "watch_tokens": []}
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    if cfg.get("public_address"):
        cfg["public_address"] = validate_public_address(cfg["public_address"])
    # env override, public address only
    if os.environ.get("SOLANA_PUBLIC_ADDRESS"):
        cfg["public_address"] = validate_public_address(os.environ["SOLANA_PUBLIC_ADDRESS"])
    if os.environ.get("SOLANA_RPC_URL"):
        cfg["rpc_url"] = os.environ["SOLANA_RPC_URL"]
    return cfg

def _post_json(url, payload, timeout=15, opener=None):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "memecoin-research-desk-readonly/1.0"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def _get_json(url, timeout=15, opener=None):
    req = urllib.request.Request(url, headers={"User-Agent": "memecoin-research-desk-readonly/1.0"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

# --- Allowlist: ONLY these read methods may ever be sent to RPC ---
READ_METHODS = frozenset({"getBalance", "getTokenAccountsByOwner", "getAccountInfo", "getHealth", "getSlot",
                          "getTokenLargestAccounts", "getTokenSupply"})

def rpc_read(rpc_url, method, params, opener=None):
    if method not in READ_METHODS:
        raise ReadOnlyViolation(f"RPC method {method!r} blocked: read-only allowlist only {sorted(READ_METHODS)}")
    resp = _post_json(rpc_url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, opener=opener)
    if "error" in resp:
        raise RuntimeError(f"RPC error: {resp['error']}")
    return resp["result"]

def read_wallet(public_address, rpc_url=DEFAULT_RPC, opener=None) -> dict:
    addr = validate_public_address(public_address)
    now = datetime.now(timezone.utc).isoformat()
    bal = rpc_read(rpc_url, "getBalance", [addr], opener=opener)
    sol = bal["value"] / LAMPORTS
    toks = rpc_read(rpc_url, "getTokenAccountsByOwner",
                    [addr, {"programId": TOKEN_PROGRAM}, {"encoding": "jsonParsed"}], opener=opener)
    holdings = []
    for item in toks.get("value", []):
        info = item["account"]["data"]["parsed"]["info"]
        amt = info["tokenAmount"]
        if float(amt.get("uiAmount") or 0) > 0:
            holdings.append({"mint": info["mint"], "amount": amt["uiAmount"],
                             "decimals": amt["decimals"], "token_account": item["pubkey"]})
    return {"read_only": True, "public_address": addr, "sol_balance": sol,
            "token_holdings": holdings, "source": rpc_url, "fetched_at": now,
            "note": "Public on-chain data. No keys, no signing, no transactions possible from this app."}

def fetch_market_snapshot(mint, opener=None) -> Snapshot:
    """Real market data from DexScreener public API. Source+timestamp stamped.
    Unknown fields (holders/top10/authority) are flagged via conservative defaults
    and recorded in source string — never invented as good."""
    mint = validate_public_address(mint)
    data = _get_json(DEXSCREENER + mint, opener=opener)
    pairs = [p for p in (data.get("pairs") or []) if p.get("chainId") == "solana"]
    if not pairs:
        raise RuntimeError(f"No Solana pairs found on DexScreener for {mint}")
    p = max(pairs, key=lambda x: (x.get("liquidity") or {}).get("usd") or 0)
    now = datetime.now(timezone.utc).isoformat()
    sym = (p.get("baseToken") or {}).get("symbol", mint[:8])
    return Snapshot(
        token=f"{sym} ({mint[:6]}…)", timestamp=now,
        price_usd=float(p.get("priceUsd") or 0),
        liquidity_usd=float((p.get("liquidity") or {}).get("usd") or 0),
        volume_1h_usd=float((p.get("volume") or {}).get("h1") or 0),
        holders=0, top10_holder_pct=100.0,          # unknown -> worst-case, flagged
        mint_authority_revoked=False, freeze_authority_revoked=False,  # unknown -> flagged
        source=f"dexscreener-public pair={p.get('pairAddress','?')} dex={p.get('dexId','?')} "
               f"fetched={now} holders/top10/authority=UNKNOWN(conservative defaults)")

def live_report(cfg=None, opener=None) -> dict:
    cfg = cfg or load_config()
    out = {"read_only": True, "generated_at": datetime.now(timezone.utc).isoformat(),
           "wallet": None, "markets": [], "errors": []}
    if cfg.get("public_address"):
        try: out["wallet"] = read_wallet(cfg["public_address"], cfg["rpc_url"], opener=opener)
        except Exception as e: out["errors"].append(f"wallet read failed: {type(e).__name__}: {e}")
    else:
        out["wallet"] = {"status": "no public address configured — paste a PUBLIC address in config.json (never a private key/seed)"}
    adapters = make_adapters(cfg)  # rubric research only here; AI-autonomous trading is paper_live only
    for mint in cfg.get("watch_tokens", []):
        try:
            snap = fetch_market_snapshot(mint, opener=opener)
            errs = snap.validate(datetime.now(timezone.utc))
            assessments = [a.assess(snap) for a in adapters]
            out["markets"].append({"mint": mint, "snapshot": snap.__dict__, "validation_errors": errs,
                "assessments": assessments,
                "models_agree": len({a["decision"] for a in assessments}) == 1,
                "note": "Research score only. No order/alert/action is taken."})
        except Exception as e:
            out["errors"].append(f"market {mint}: {type(e).__name__}: {e}")
    return out

if __name__ == "__main__":
    print(json.dumps(live_report(), indent=2))
