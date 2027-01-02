from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

FIAT_CURRENCIES = ("AED", "INR", "USD", "EUR", "GBP")
CRYPTO_CURRENCIES = ("USDT", "USDC", "BTC", "ETH", "SOL")
ALL_CURRENCIES = FIAT_CURRENCIES + CRYPTO_CURRENCIES
COIN_DECIMALS_8 = {"BTC", "ETH", "SOL"}

CACHE_TTL_SECONDS = 3600
FALLBACK_RETRY_SECONDS = 300
FORCE_REFRESH_COOLDOWN_SECONDS = 15

# Conservative offline defaults expressed as USD value of 1 unit of currency.
FALLBACK_USD_PER_UNIT: dict[str, float] = {
    "USD": 1.0,
    "AED": 1.0 / 3.6725,
    "EUR": 1.08,
    "GBP": 1.27,
    "INR": 1.0 / 84.5,
    "USDT": 1.0,
    "USDC": 1.0,
    "BTC": 95000.0,
    "ETH": 3300.0,
    "SOL": 200.0,
}

_COINGECKO_IDS = {
    "tether": "USDT",
    "usd-coin": "USDC",
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
}

_mem_lock = threading.RLock()
_mem_cache: dict[str, Any] | None = None
_mem_fetched_at: float = 0.0


def round_ccy(amount: float, ccy: str | None) -> float:
    code = str(ccy or "AED").upper()
    return round(float(amount), 8 if code in COIN_DECIMALS_8 else 2)


def convert_amount(
    amount: float,
    from_ccy: str | None,
    to_ccy: str | None,
    usd_per_unit: dict[str, float] | None = None,
) -> float:
    src = str(from_ccy or "AED").upper()
    dst = str(to_ccy or "AED").upper()
    val = float(amount)
    if src == dst or val == 0.0:
        return val
    rates = usd_per_unit or FALLBACK_USD_PER_UNIT
    r_src = float(rates.get(src) or FALLBACK_USD_PER_UNIT.get(src) or 0.0)
    r_dst = float(rates.get(dst) or FALLBACK_USD_PER_UNIT.get(dst) or 0.0)
    if r_src <= 0 or r_dst <= 0:
        return val
    return val * r_src / r_dst


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _http_get_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "planner-fx/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_live_rates(base_rates: dict[str, float]) -> tuple[dict[str, float], str]:
    merged = dict(FALLBACK_USD_PER_UNIT)
    merged.update({k: v for k, v in base_rates.items() if k in ALL_CURRENCIES and isinstance(v, (int, float)) and v > 0})
    fiat_ok = False
    crypto_ok = False

    try:
        fiat_data = _http_get_json("https://open.er-api.com/v6/latest/USD")
        er_rates = fiat_data.get("rates") if isinstance(fiat_data, dict) else None
        if isinstance(er_rates, dict):
            updated = 0
            for code in FIAT_CURRENCIES:
                per_usd = er_rates.get(code)
                if isinstance(per_usd, (int, float)) and per_usd > 0:
                    merged[code] = 1.0 if code == "USD" else (1.0 / float(per_usd))
                    updated += 1
            fiat_ok = updated >= 3
    except Exception:
        pass

    try:
        ids = ",".join(_COINGECKO_IDS.keys())
        cg_data = _http_get_json(
            f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd"
        )
        if isinstance(cg_data, dict):
            updated = 0
            for cg_id, ticker in _COINGECKO_IDS.items():
                entry = cg_data.get(cg_id)
                price = entry.get("usd") if isinstance(entry, dict) else None
                if isinstance(price, (int, float)) and price > 0:
                    merged[ticker] = float(price)
                    updated += 1
            crypto_ok = updated >= 3
    except Exception:
        pass

    source = "live" if (fiat_ok and crypto_ok) else ("partial" if (fiat_ok or crypto_ok) else "fallback")
    return merged, source


def _build_payload(usd_per_unit: dict[str, float], source: str, updated_at: str) -> dict[str, Any]:
    return {
        "base": "USD",
        "usd_per_unit": {k: round(float(usd_per_unit[k]), 10) for k in ALL_CURRENCIES},
        "fiat": list(FIAT_CURRENCIES),
        "crypto": list(CRYPTO_CURRENCIES),
        "source": source,
        "updated_at": updated_at,
        "ttl_seconds": CACHE_TTL_SECONDS,
    }


def _load_seed(db: Any | None) -> tuple[dict[str, Any] | None, float]:
    global _mem_cache, _mem_fetched_at
    with _mem_lock:
        if _mem_cache is not None:
            return _mem_cache, _mem_fetched_at
        if db is not None and hasattr(db, "get_fx_cache"):
            cached = db.get_fx_cache()
            if cached is not None:
                _mem_cache, _mem_fetched_at = cached
                return _mem_cache, _mem_fetched_at
        return None, 0.0


def get_cached_rates_map(db: Any | None = None) -> dict[str, float]:
    """Non-blocking read of cached USD-per-unit rates (never hits the network)."""
    payload, _ = _load_seed(db)
    rates = payload.get("usd_per_unit") if isinstance(payload, dict) else None
    if isinstance(rates, dict) and rates:
        merged = dict(FALLBACK_USD_PER_UNIT)
        merged.update({k: float(v) for k, v in rates.items() if k in ALL_CURRENCIES and v > 0})
        return merged
    return dict(FALLBACK_USD_PER_UNIT)


def get_rates(db: Any | None = None, force: bool = False) -> dict[str, Any]:
    """Return cached FX & crypto rates, refreshing from live APIs at most once per hour."""
    now = time.time()
    payload, fetched_at = _load_seed(db)

    if payload is not None:
        age = now - fetched_at
        ttl = CACHE_TTL_SECONDS if payload.get("source") in ("live", "partial") else FALLBACK_RETRY_SECONDS
        if (not force and age < ttl) or (force and age < FORCE_REFRESH_COOLDOWN_SECONDS):
            return payload

    base_rates = (
        payload["usd_per_unit"]
        if isinstance(payload, dict) and isinstance(payload.get("usd_per_unit"), dict)
        else dict(FALLBACK_USD_PER_UNIT)
    )
    new_rates, source = _fetch_live_rates(base_rates)
    # Keep previous timestamp/source if both upstream calls failed and we already had live data.
    if source == "fallback" and payload is not None and payload.get("source") in ("live", "partial"):
        new_payload = dict(payload)
        new_payload["source"] = "stale"
    else:
        new_payload = _build_payload(new_rates, source, _utc_now_iso())

    with _mem_lock:
        global _mem_cache, _mem_fetched_at
        _mem_cache = new_payload
        _mem_fetched_at = now
        if db is not None and hasattr(db, "save_fx_cache"):
            db.save_fx_cache(new_payload, now)
    return new_payload
