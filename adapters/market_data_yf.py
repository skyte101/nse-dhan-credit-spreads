import datetime
import io
import os
import requests
import pandas as pd
import yfinance as yf
from typing import Dict, List, Tuple
from config import (
    DHAN_SCRIP_MASTER_URL,
    FALLBACK_FNO_SYMBOLS,
    MIN_UNIVERSE_HEALTH_PCT,
    SCRIP_MASTER_CACHE,
    SECTOR_OVERRIDES,
)


class MarketDataAdapter:
    """Fetches dynamic NSE F&O universe, settled Daily OHLCV candles, India VIX, and sector/earnings info."""

    def discover_active_fno_symbols(self, force_refresh: bool = True) -> List[str]:
        """
        Extracts all active NSE equity F&O underlying symbols dynamically from Dhan's daily scrip master
        (SEM_INSTRUMENT_NAME == 'FUTSTK' and SEM_EXM_EXCH_ID == 'NSE'), excluding index futures.
        Falls back to cached CSV or FALLBACK_FNO_SYMBOLS if network download fails.
        """
        df = None
        if force_refresh or not os.path.exists(SCRIP_MASTER_CACHE):
            try:
                resp = requests.get(DHAN_SCRIP_MASTER_URL, timeout=45)
                resp.raise_for_status()
                df = pd.read_csv(io.StringIO(resp.text), low_memory=False)
                # Cache filtered NSE F&O rows locally so subsequent calls stay fast
                fno_df = df[
                    (df["SEM_EXM_EXCH_ID"] == "NSE")
                    & (df["SEM_INSTRUMENT_NAME"].isin(["FUTSTK", "OPTSTK"]))
                ]
                if not fno_df.empty:
                    fno_df.to_csv(SCRIP_MASTER_CACHE, index=False)
            except Exception as exc:
                print(f"[UNIVERSE WARNING] Live scrip master fetch failed ({exc}); checking local cache.")

        if df is None and os.path.exists(SCRIP_MASTER_CACHE):
            try:
                df = pd.read_csv(SCRIP_MASTER_CACHE, low_memory=False)
            except Exception:
                df = None

        if df is not None and not df.empty:
            fut_df = df[
                (df["SEM_EXM_EXCH_ID"] == "NSE")
                & (df["SEM_INSTRUMENT_NAME"] == "FUTSTK")
            ]
            symbols = sorted({
                str(sym).split("-")[0].strip().upper()
                for sym in fut_df["SEM_TRADING_SYMBOL"].dropna()
                if str(sym).strip()
            })
            if symbols:
                return symbols

        return list(FALLBACK_FNO_SYMBOLS)

    def fetch_india_vix(self) -> float:
        """Returns latest settled India VIX close (defaults to 15.0 if temporarily unavailable)."""
        try:
            vix_df = yf.download("^INDIAVIX", period="10d", interval="1d", progress=False, auto_adjust=False)
            if vix_df is not None and not vix_df.empty:
                close_col = vix_df["Close"]
                if isinstance(close_col, pd.DataFrame):
                    close_col = close_col.iloc[:, 0]
                return round(float(close_col.dropna().iloc[-1]), 2)
        except Exception as exc:
            print(f"[VIX WARNING] Could not fetch ^INDIAVIX ({exc}); using 15.0 fallback.")
        return 15.0

    def fetch_daily_candles_batch(
        self,
        symbols: List[str],
        period: str = "6mo",
    ) -> Tuple[Dict[str, pd.DataFrame], float]:
        """
        Downloads Daily OHLCV candles for all active F&O symbols and enforces the >= 80% health check.
        Returns (symbol_to_df_map, health_pct). Raises RuntimeError if health_pct < MIN_UNIVERSE_HEALTH_PCT.
        """
        if not symbols:
            raise RuntimeError("Active F&O universe list is empty.")

        yf_tickers = [f"{s}.NS" for s in symbols]
        raw = yf.download(
            tickers=yf_tickers,
            period=period,
            interval="1d",
            group_by="ticker",
            threads=True,
            progress=False,
            auto_adjust=False,
        )

        candles_by_symbol: Dict[str, pd.DataFrame] = {}
        is_multi = isinstance(raw.columns, pd.MultiIndex)

        for sym, yf_sym in zip(symbols, yf_tickers):
            try:
                sub = raw[yf_sym].copy() if is_multi else raw.copy()
                sub = sub.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
                if len(sub) < 80:
                    continue
                sub = sub.reset_index()
                date_col = sub.columns[0]
                sub["DateStr"] = pd.to_datetime(sub[date_col]).dt.strftime("%Y-%m-%d")
                candles_by_symbol[sym] = sub[["DateStr", "Open", "High", "Low", "Close", "Volume"]]
            except Exception:
                continue

        health_pct = round((len(candles_by_symbol) / len(symbols)) * 100.0, 2)
        if health_pct < MIN_UNIVERSE_HEALTH_PCT:
            raise RuntimeError(
                f"DEAD-MAN SWITCH TRIGGERED: Only {len(candles_by_symbol)}/{len(symbols)} "
                f"({health_pct}%) F&O symbols returned valid Daily candles (threshold {MIN_UNIVERSE_HEALTH_PCT}%)."
            )

        return candles_by_symbol, health_pct

    def fetch_symbol_daily_history(self, symbol: str, period: str = "6mo") -> pd.DataFrame:
        """
        Fetches daily OHLCV candles for a single NSE symbol without triggering the universe-wide
        dead-man switch (used by weekly shadow outcome grading). Returns empty DataFrame on failure.
        """
        sym = symbol.strip().upper()
        try:
            raw = yf.download(
                tickers=f"{sym}.NS",
                period=period,
                interval="1d",
                progress=False,
                auto_adjust=False,
            )
            if raw is None or raw.empty:
                return pd.DataFrame()
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = raw.columns.get_level_values(0)
            sub = raw.dropna(subset=["Open", "High", "Low", "Close"]).reset_index()
            if sub.empty:
                return pd.DataFrame()
            date_col = sub.columns[0]
            sub["DateStr"] = pd.to_datetime(sub[date_col]).dt.strftime("%Y-%m-%d")
            return sub[["DateStr", "Open", "High", "Low", "Close"]]
        except Exception as exc:
            print(f"[SHADOW HISTORY WARNING] Could not fetch {sym}.NS ({exc}).")
            return pd.DataFrame()

    def resolve_sector(self, symbol: str) -> str:
        """Resolves sector via fast dictionary override first, then lazy yfinance lookup."""
        sym = symbol.strip().upper()
        if sym in SECTOR_OVERRIDES:
            return SECTOR_OVERRIDES[sym]
        try:
            info = yf.Ticker(f"{sym}.NS").info or {}
            raw_sec = str(info.get("sector", "")).strip().upper()
            if raw_sec:
                SECTOR_OVERRIDES[sym] = raw_sec
                return raw_sec
        except Exception:
            pass
        return "UNCLASSIFIED"

    def has_earnings_within_days(self, symbol: str, days: int = 10) -> bool:
        """Checks if the stock has an upcoming earnings announcement within `days` calendar days."""
        sym = symbol.strip().upper()
        try:
            cal = yf.Ticker(f"{sym}.NS").calendar
            if isinstance(cal, dict) and "Earnings Date" in cal and cal["Earnings Date"]:
                today = datetime.date.today()
                for dt_val in cal["Earnings Date"]:
                    ed = pd.to_datetime(dt_val).date()
                    if 0 <= (ed - today).days <= days:
                        return True
        except Exception:
            pass
        return False
