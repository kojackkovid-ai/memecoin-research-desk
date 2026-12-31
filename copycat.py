#!/usr/bin/env python3
"""Copycat: smart-money accumulation paper ledger (John, Dec 30 2026).

Pure rules, NO AI, NO rubric score. Honest data reality check:
- GMGN smart-money leaderboard API: 403 to scripted requests.
- Birdeye wallet PnL: API key / paid tiers.
- Solana public RPC getSignaturesForAddress: 429 rate-limited.
So true "mirror a proven wallet anywhere" copy-trading is NOT feasible
with free keyless data. Closest honest proxy, labeled as such:
smart-money ACCUMULATION on the desk's watch tokens, from GeckoTerminal's
free keyless pool-trades API (wallet, buy/sell, price, USD volume,
timestamp per trade). Signal = several distinct wallets buying size in a
short window while sells stay small. If John ever configures proven
wallets in config copycat_wallets, a buy by one of them on a watch token
also triggers (that path IS copy-trading, watch-universe only).
Entry is at the CURRENT DexScreener price when our 5-min cycle sees the
signal -- later than the tracked wallets, with the premium vs their
average entry recorded and a hard skip if we would be chasing >30%.
Paper only. No wallet, no keys, no signing, no real orders -- ever.
"""
from __future__ import annotations
import re
from datetime import datetime, timedelta, timezone

from live import _get_json, validate_public_address

COPYCAT_NAME = "Copycat (smart-money accumulation)"
GECKO_TRADES = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/trades"

# Rule thresholds (config-overridable, copycat_* keys)
DEFAULTS = {
    "copycat_enabled": True,
    "copycat_wallets": [],          # proven wallets John configures; [] = accumulation only
    "copycat_window_minutes": 20,   # signal lookback
    "copycat_min_buyers": 3,        # distinct wallets buying >= min_wallet_usd
    "copycat_min_wallet_usd": 50,   # per-wallet buy size to count as "size"
    "copycat_min_buy_volume_usd": 300,
    "copycat_min_buy_sell_ratio": 1.5,  # was 3.0; Dec 30-31 evidence: real accumulation signals ran 0.3-2.1 (sells = profit-taking in same 20m window), 3.0 never passed
    "copycat_max_buyer_share": 0.6,  # one wallet >60% of buy vol = wash risk, skip
    "copycat_max_entry_premium_pct": 30.0,  # skip chasing
    "copycat_position_usd": 5.0,    # like Particle-1's first buy
    "copycat_max_open": 5,
    "copycat_cooldown_hours": 24,   # no re-enter same mint after an exit
    "copycat_max_hold_hours": 72,   # time exit; TP +50 / SL -30 still apply first
    "copycat_max_tokens_per_cycle": 8,  # GeckoTerminal free rate limit respect
    "copycat_min_liquidity_usd": 25_000,
    "copycat_max_top10_pct": 60.0,
}

def cfg_get(cfg: dict, key: str):
    return (cfg or {}).get(key, DEFAULTS[key])

def pair_from_source(source: str) -> str | None:
    m = re.search(r"pair=([1-9A-HJ-NP-Za-km-z]{32,44})", source or "")
    return m.group(1) if m else None

def fetch_pool_trades(pool: str, opener=None) -> list[dict]:
    """GeckoTerminal free keyless trades for one Solana pool, normalized."""
    pool = validate_public_address(pool)
    data = _get_json(GECKO_TRADES.format(pool=pool), opener=opener)
    out = []
    for row in data.get("data") or []:
        a = row.get("attributes") or {}
        try:
            out.append({
                "tx": a.get("tx_hash"), "wallet": a.get("tx_from_address"),
                "kind": a.get("kind"),  # buy | sell (vs base token)
                "volume_usd": float(a.get("volume_in_usd") or 0),
                # price of the memecoin side of the trade
                "price_usd": float(a.get("price_to_in_usd") if a.get("kind") == "buy"
                                   else a.get("price_from_in_usd") or 0),
                "ts": a.get("block_timestamp"),
                "anomalous": bool(a.get("is_anomalous")),
            })
        except (TypeError, ValueError):
            continue
    return out

def _parse_ts(ts) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def evaluate_signal(trades: list[dict], now_dt: datetime, cfg: dict,
                    current_price: float) -> dict:
    """Pure rule evaluation. Returns signal dict with decision + evidence."""
    window = float(cfg_get(cfg, "copycat_window_minutes"))
    cutoff = now_dt - timedelta(minutes=window)
    tracked = {w for w in (cfg_get(cfg, "copycat_wallets") or [])}
    recent = [t for t in trades if not t.get("anomalous")
              and (_parse_ts(t.get("ts")) or cutoff) >= cutoff]
    buys = [t for t in recent if t["kind"] == "buy" and t["volume_usd"] > 0]
    sells = [t for t in recent if t["kind"] == "sell" and t["volume_usd"] > 0]
    buy_vol = sum(t["volume_usd"] for t in buys)
    sell_vol = sum(t["volume_usd"] for t in sells)
    by_wallet: dict[str, float] = {}
    for t in buys:
        if t.get("wallet"):
            by_wallet[t["wallet"]] = by_wallet.get(t["wallet"], 0.0) + t["volume_usd"]
    min_wallet = float(cfg_get(cfg, "copycat_min_wallet_usd"))
    size_buyers = {w: v for w, v in by_wallet.items() if v >= min_wallet}
    tracked_hits = {w: v for w, v in by_wallet.items() if w in tracked and v >= 25}
    # volume-weighted average entry of the size buyers (their price, not ours)
    priced = [t for t in buys if t.get("wallet") in size_buyers and t["price_usd"] > 0]
    their_avg = (sum(t["price_usd"] * t["volume_usd"] for t in priced)
                 / sum(t["volume_usd"] for t in priced)) if priced else None
    premium = ((current_price / their_avg - 1) * 100
               if their_avg and current_price else None)
    first_buy = min((_parse_ts(t["ts"]) for t in buys if _parse_ts(t["ts"])),
                    default=None)
    delay_min = ((now_dt - first_buy).total_seconds() / 60
                 if first_buy else None)
    ratio = buy_vol / sell_vol if sell_vol else (float("inf") if buy_vol else 0.0)
    max_share = (max(by_wallet.values()) / buy_vol) if by_wallet and buy_vol else 0.0

    reasons, kind = [], None
    if tracked_hits:
        kind = "copy (configured proven wallet)"
        reasons.append(f"tracked wallet(s) bought ${sum(tracked_hits.values()):,.0f}")
    elif (len(size_buyers) >= int(cfg_get(cfg, "copycat_min_buyers"))
          and buy_vol >= float(cfg_get(cfg, "copycat_min_buy_volume_usd"))):
        kind = "smart-money accumulation"
        reasons.append(f"{len(size_buyers)} wallets bought >=${min_wallet:g} each")
    if kind:
        if ratio < float(cfg_get(cfg, "copycat_min_buy_sell_ratio")):
            reasons.append(f"skip: buy/sell volume ratio {ratio:.1f} too low")
            kind = None
        elif not tracked_hits and max_share > float(cfg_get(cfg, "copycat_max_buyer_share")):
            reasons.append(f"skip: one wallet is {max_share:.0%} of buy volume (wash risk)")
            kind = None
        elif premium is not None and premium > float(cfg_get(cfg, "copycat_max_entry_premium_pct")):
            reasons.append(f"skip: entry would chase +{premium:.0f}% above their average")
            kind = None
    return {
        "signal": kind,  # None = no trade
        "reasons": reasons,
        "window_minutes": window,
        "buy_volume_usd": round(buy_vol, 2), "sell_volume_usd": round(sell_vol, 2),
        "buy_sell_ratio": round(ratio, 2) if ratio != float("inf") else None,
        "distinct_buyers": len(by_wallet), "size_buyers": len(size_buyers),
        "wallets": sorted(size_buyers, key=size_buyers.get, reverse=True)[:6],
        "tracked_wallets_hit": sorted(tracked_hits),
        "their_avg_entry_usd": their_avg,
        "our_entry_usd": current_price,
        "entry_premium_pct": round(premium, 2) if premium is not None else None,
        "signal_delay_minutes": round(delay_min, 1) if delay_min is not None else None,
        "source": "GeckoTerminal free pool trades (keyless)",
    }

def signal_reason(sig: dict, symbol: str) -> str:
    wallets = ", ".join(w[:6] + "…" for w in sig["wallets"][:4]) or "tracked wallet"
    return (f"{sig['signal']}: {sig['size_buyers']} size buyers ({wallets}) "
            f"buy ${sig['buy_volume_usd']:,.0f} vs sell ${sig['sell_volume_usd']:,.0f} "
            f"in {sig['window_minutes']:g}m; their avg entry "
            f"${sig['their_avg_entry_usd']:.8g}, our entry ${sig['our_entry_usd']:.8g} "
            f"({sig['entry_premium_pct']:+.1f}% premium, "
            f"~{sig['signal_delay_minutes']}m after first buy) "
            f"via GeckoTerminal pool trades")[:500]
