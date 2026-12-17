"""Hithink Financial-API dual-mode provider for LOF-Arbitrage-Radar (v7.0).

Supports two backends transparently so local desktop development and Linux VPS
production deployments share identical code:
- `rest` (recommended for Linux VPS / Supervisor): pure `requests` with `HITHINK_FINANCE_API_KEY`,
  requiring ZERO Node.js runtime on the server.
- `cli` (recommended for local Windows/Mac dev): shells out to `hithink-finance` CLI reusing
  OAuth credentials (`subprocess.run(..., shell=False)`).

If neither credentials nor CLI are available, or if upstream calls fail / hit quota,
every method fails gracefully so `DataFetcher` seamlessly falls back to EastMoney.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

import requests

logger = logging.getLogger(__name__)
CST = timezone(timedelta(hours=8))
DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"


def to_exchange_thscode(code: str) -> str:
    """Convert bare 6-digit LOF/ETF code to exchange thscode (.SH / .SZ)."""
    c = str(code).strip().upper()
    if "." in c:
        return c
    suffix = "SH" if c.startswith(("5", "6")) else "SZ"
    return f"{c}.{suffix}"


def _parse_pct(val: Any) -> Optional[float]:
    """Parse '1.20%' or 1.2 into decimal rate (e.g. 0.012)."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 100.0 if v > 0.2 else v
    text = str(val).strip()
    if not text or text in ("--", "-", "null", "None"):
        return None
    m = re.search(r"(-?\d+(?:\.\d+)?)", text)
    if not m:
        return None
    return float(m.group(1)) / 100.0


def _chunked(seq: Sequence[str], size: int) -> Iterable[List[str]]:
    for i in range(0, len(seq), size):
        yield list(seq[i : i + size])


class HithinkProvider:
    """Official Hithink Financial-API data provider with TTL disk cache and safe fallback."""

    def __init__(
        self,
        enabled: Optional[bool] = None,
        backend: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        cache_dir: Optional[str] = None,
        timeout: int = 25,
    ) -> None:
        env_enabled = os.getenv("HITHINK_ENABLED", "auto").strip().lower()
        self.api_key = (api_key or os.getenv("HITHINK_FINANCE_API_KEY", "")).strip()
        self.base_url = (base_url or os.getenv("HITHINK_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.cli_bin = self._resolve_cli_bin()
        self.timeout = timeout

        raw_backend = (backend or os.getenv("HITHINK_BACKEND", "auto")).strip().lower()
        if raw_backend == "auto":
            if self.api_key:
                self.backend = "rest"
            elif self.cli_bin:
                self.backend = "cli"
            else:
                self.backend = "none"
        else:
            self.backend = raw_backend

        if enabled is not None:
            self.enabled = bool(enabled)
        elif env_enabled in ("0", "false", "no", "off"):
            self.enabled = False
        elif env_enabled in ("1", "true", "yes", "on"):
            self.enabled = self.backend in ("rest", "cli")
        else:
            # auto: enable when REST API key exists or CLI is installed
            self.enabled = (self.backend == "rest" and bool(self.api_key)) or (
                self.backend == "cli" and bool(self.cli_bin)
            )

        base_dir = Path(cache_dir) if cache_dir else (Path(__file__).resolve().parent / "data" / "hithink_cache")
        self.cache_dir = base_dir
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    @staticmethod
    def _resolve_cli_bin() -> Optional[str]:
        for name in ("hithink-finance", "hithink-finance.cmd"):
            found = shutil.which(name)
            if found:
                return found
        return None

    # ---------------- Disk TTL Cache ----------------
    def _cache_file(self, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
        safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", key)[:32]
        return self.cache_dir / f"{safe}_{h}.json"

    def _read_cache(self, key: str, ttl: int) -> Any:
        if ttl <= 0:
            return None
        path = self._cache_file(key)
        if not path.exists():
            return None
        try:
            if time.time() - path.stat().st_mtime > ttl:
                return None
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _write_cache(self, key: str, value: Any) -> None:
        if value is None:
            return
        try:
            self._cache_file(key).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ---------------- Low-level call ----------------
    def _call(
        self,
        cache_key: str,
        ttl: int,
        cli_args: List[str],
        rest_endpoint: str,
        rest_params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        cached = self._read_cache(cache_key, ttl)
        if cached is not None:
            return cached

        try:
            if self.backend == "rest":
                if not self.api_key:
                    return None
                resp = requests.get(
                    f"{self.base_url}{rest_endpoint}",
                    params=rest_params or {},
                    headers={"X-api-key": self.api_key, "Accept": "application/json"},
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                body = resp.json()
                if body.get("code") != 0:
                    logger.warning("Hithink REST %s failed: code=%s msg=%s", rest_endpoint, body.get("code"), body.get("message"))
                    return None
                result = {"ok": True, "data": body.get("data")}
            elif self.backend == "cli" and self.cli_bin:
                proc = subprocess.run(
                    [self.cli_bin, *cli_args, "--format", "json"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout,
                    shell=False,
                )
                out = (proc.stdout or "").strip()
                if proc.returncode != 0 or not out.startswith("{"):
                    logger.warning("Hithink CLI %s failed (rc=%s)", " ".join(cli_args), proc.returncode)
                    return None
                result = json.loads(out)
                if not result.get("ok"):
                    return None
            else:
                return None

            if ttl > 0:
                self._write_cache(cache_key, result)
            return result
        except Exception as exc:
            logger.warning("Hithink call error (%s): %s", rest_endpoint, exc)
            return None

    # ---------------- Business methods ----------------
    def get_market_prices_batch(self, fund_codes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch real-time on-market LOF/ETF prices (100 codes/batch).

        Skips pure off-market share codes (0xxxxx) that are not listed on SH/SZ exchanges
        to avoid wasted batches and upstream validation errors.

        Returns dict keyed by bare 6-digit fund code matching `DataFetcher` schema:
        `{code: {price, change_pct, volume, amount, high, low, open, turnover_ratio, source}}`.
        """
        if not self.enabled or not fund_codes:
            return {}
        prices: Dict[str, Dict[str, Any]] = {}
        listed_codes = [
            str(c).strip() for c in fund_codes
            if str(c).strip().startswith(("15", "16", "18", "50", "51", "52", "56", "58"))
        ]
        thscodes = [to_exchange_thscode(c) for c in listed_codes]
        for batch in _chunked(thscodes, 100):
            csv_codes = ",".join(batch)
            res = self._call(
                cache_key=f"snap:{csv_codes}",
                ttl=0,  # real-time prices should not be stale-cached across refresh cycles
                cli_args=["fund", "snapshot", "--thscode", csv_codes],
                rest_endpoint="/api/fund/market/snapshot",
                rest_params={"thscode": csv_codes},
            )
            if not res:
                continue
            for item in (res.get("data") or {}).get("item") or []:
                ticker = str(item.get("ticker") or str(item.get("thscode", "")).split(".")[0])
                last_price = item.get("last_price")
                if ticker and last_price and float(last_price) > 0:
                    prices[ticker] = {
                        "price": float(last_price),
                        "change_pct": float(item.get("price_change_ratio_pct") or 0.0),
                        "volume": item.get("volume") or 0,
                        "amount": float(item.get("turnover") or 0.0),
                        "high": float(item.get("high_price") or 0.0),
                        "low": float(item.get("low_price") or 0.0),
                        "open": float(item.get("open_price") or 0.0),
                        "turnover_ratio": float(item.get("turnover_ratio_pct") or 0.0),
                        "source": "hithink",
                    }
        return prices

    def get_nav_snapshot_batch(
        self, fund_codes: Sequence[str], max_workers: int = 5, ttl: int = 300
    ) -> Dict[str, Dict[str, float]]:
        """Batch fetch latest official unit/adj NAV from Hithink (20 codes/batch).

        Note: `nav-snapshot` omits `nav_date`; callers should cross-check against a dated
        source (e.g. EastMoney LSJZ) and only query `get_latest_nav_with_date()` on mismatches.
        """
        if not self.enabled or not fund_codes:
            return {}
        clean_codes = [str(c).strip() for c in fund_codes if str(c).strip()]
        thscodes = [to_exchange_thscode(c) for c in clean_codes]
        batches = list(_chunked(thscodes, 20))
        out: Dict[str, Dict[str, float]] = {}

        def _fetch_one(batch: List[str]) -> Dict[str, Dict[str, float]]:
            csv_codes = ",".join(batch)
            res = self._call(
                cache_key=f"nav_snap:{csv_codes}",
                ttl=ttl,
                cli_args=["fund", "nav-snapshot", "--thscodes", csv_codes],
                rest_endpoint="/api/fund/performance/nav-snapshot",
                rest_params={"thscodes": csv_codes},
            )
            part: Dict[str, Dict[str, float]] = {}
            if not res:
                return part
            for row in (res.get("data") or {}).get("item") or []:
                thscode = str(row.get("thscode") or "")
                ticker = thscode.split(".")[0]
                u = row.get("unit_nav")
                if ticker and u is not None and float(u) > 0:
                    part[ticker] = {
                        "unit_nav": float(u),
                        "adj_nav": float(row.get("adj_nav") or u),
                    }
            return part

        workers = max(1, min(max_workers, len(batches))) if self.backend == "rest" else 1
        if workers == 1:
            for b in batches:
                out.update(_fetch_one(b))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                for part in ex.map(_fetch_one, batches):
                    out.update(part)
        return out

    def get_latest_nav_with_date(self, fund_code: str, ttl: int = 600) -> Optional[Dict[str, Any]]:
        """Fetch latest official NAV WITH exact `nav_date` ('YYYY-MM-DD') via `/api/fund/performance/nav`."""
        if not self.enabled or not fund_code:
            return None
        thscode = to_exchange_thscode(fund_code)
        res = self._call(
            cache_key=f"nav_week:{thscode}",
            ttl=ttl,
            cli_args=["fund", "nav", "--thscode", thscode, "--range", "week", "--nav-type", "unit,adj"],
            rest_endpoint="/api/fund/performance/nav",
            rest_params={"thscode": thscode, "range": "week", "nav_type": "unit,adj"},
        )
        if not res:
            return None
        items = (res.get("data") or {}).get("item") or []
        valid = []
        for row in items:
            ts_ms = row.get("nav_date")
            u = row.get("unit_nav")
            if ts_ms and u is not None and float(u) > 0:
                try:
                    d_str = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=CST).strftime("%Y-%m-%d")
                    valid.append((d_str, float(u), float(row.get("adj_nav") or u)))
                except Exception:
                    continue
        if not valid:
            return None
        valid.sort(key=lambda x: x[0])
        latest_date, latest_nav, latest_adj = valid[-1]
        nav_change_pct = 0.0
        if len(valid) >= 2 and valid[-2][2] > 0:
            # Use adj_nav to avoid false drop on dividend ex-date
            nav_change_pct = round((latest_adj - valid[-2][2]) / valid[-2][2] * 100.0, 2)
        return {
            "nav": latest_nav,
            "acc_nav": latest_adj,
            "nav_date": latest_date,
            "nav_change_pct": nav_change_pct,
            "source": "hithink",
        }

    def get_qdii_quota_map(self, tabs: Sequence[str] = ("remen",), ttl: int = 1800) -> Dict[str, Dict[str, Any]]:
        """Fetch official QDII quota limits (yuan) and shared quota classes (`classify`)."""
        if not self.enabled:
            return {}
        tab_json = json.dumps(list(tabs), ensure_ascii=False)
        res = self._call(
            cache_key=f"qdii_quota:{tab_json}",
            ttl=ttl,
            cli_args=["fund", "quota-list", "--tab", tab_json, "--buy", "true"],
            rest_endpoint="/api/fund/quota/list",
            rest_params={"tab": tab_json, "buy": "true"},
        )
        if not res:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for tab in res.get("data") or []:
            for sub in tab.get("sub_tab") or []:
                for item in sub.get("fund_list") or []:
                    thscode = item.get("thscode") or ""
                    ticker = thscode.split(".")[0]
                    if not ticker:
                        continue
                    q_raw = item.get("quota")
                    quota_cny = float(q_raw) if (q_raw is not None and str(q_raw).strip() != "") else None
                    out[ticker] = {
                        "thscode": thscode,
                        "fund_name": item.get("fund_name"),
                        "quota_cny": quota_cny,  # None means unlimited
                        "is_unlimited": quota_cny is None,
                        "shared_quota_classes": item.get("classify") or [],
                    }
        return out

    def get_fund_fees(self, fund_code: str, ttl: int = 86400) -> Optional[Dict[str, Optional[float]]]:
        """Fetch real purchase/redemption fee rates (decimal) cached for 24h."""
        if not self.enabled:
            return None
        thscode = to_exchange_thscode(fund_code)
        res = self._call(
            cache_key=f"profile:{thscode}",
            ttl=ttl,
            cli_args=["fund", "profile", "--thscode", thscode],
            rest_endpoint="/api/fund/profile/detail",
            rest_params={"thscode": thscode},
        )
        if not res:
            return None
        items = (res.get("data") or {}).get("item") or []
        if not items:
            return None
        rate_info = items[0].get("rate_info") or []
        purchase_rows = [
            r for r in rate_info
            if str(r.get("rate_type", "")).lower() in ("purchase", "subscribe", "申购", "申购费率")
            and str(r.get("charge_mode", "")).lower() != "back"
        ]
        std_fee = _parse_pct(purchase_rows[0].get("standard_rate")) if purchase_rows else None
        disc_fee = _parse_pct(purchase_rows[0].get("discounted_rate")) if purchase_rows else None
        if disc_fee is None:
            disc_fee = std_fee

        lt7_redemption = None
        for r in rate_info:
            rtype = str(r.get("rate_type", "")).lower()
            cond = str(r.get("condition", ""))
            if rtype in ("redemption", "赎回", "赎回费率") and ("7" in cond or "<" in cond or "小于" in cond):
                lt7_redemption = _parse_pct(r.get("standard_rate"))
                break

        return {
            "purchase_fee_standard": std_fee,
            "purchase_fee_discounted": disc_fee,
            "redemption_fee_lt7d": lt7_redemption,
        }

    def get_trading_calendar(self, ttl: int = 86400) -> Optional[set]:
        """Fetch official A-share trading calendar dates ('YYYY-MM-DD') for the past year."""
        if not self.enabled:
            return None
        today = datetime.now(CST).strftime("%Y-%m-%d")
        res = self._call(
            cache_key=f"calendar:{today}",
            ttl=ttl,
            cli_args=["market", "calendar"],
            rest_endpoint="/api/meta/trading-calendar",
            rest_params={},
        )
        if not res:
            return None
        data = res.get("data")
        items = data.get("item") if isinstance(data, dict) else (data or [])
        dates = set()
        for row in items or []:
            d = str(row.get("date") or "")
            if len(d) == 8 and d.isdigit():
                dates.add(f"{d[:4]}-{d[4:6]}-{d[6:8]}")
        return dates if dates else None
