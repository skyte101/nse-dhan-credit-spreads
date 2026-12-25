import datetime
import io
import os
import time
from typing import Dict, List, Optional, Tuple
import pandas as pd
import pyotp
import requests
from dhanhq import dhanhq
from config import (
    DHAN_SCRIP_MASTER_URL,
    DRY_RUN,
    SCRIP_MASTER_CACHE,
    TARGET_DTE_MAX,
    TARGET_DTE_MIN,
)
from core.models import OptionLegQuote, TradePlan


class DhanBrokerAdapter:
    """DhanHQ v2 broker adapter: TOTP auth, option chain, hedge-first order placement, and fill audit."""

    def __init__(self, dry_run: bool = DRY_RUN):
        self.dry_run = dry_run
        self.client_id = os.environ.get("DHAN_CLIENT_ID", "").strip()
        self.pin = os.environ.get("DHAN_PIN", "").strip()
        self.totp_secret = os.environ.get("DHAN_TOTP_SECRET", "").strip()
        self.static_token = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()
        self.dhan: Optional[dhanhq] = None
        self._scrip_df: Optional[pd.DataFrame] = None

    def connect(self) -> None:
        """Mints a fresh 24-hour DhanHQ access token via PIN + TOTP and initializes SDK client."""
        if not self.client_id:
            raise RuntimeError("Missing DHAN_CLIENT_ID environment variable.")

        token = ""
        if self.pin and self.totp_secret:
            totp_code = pyotp.TOTP(self.totp_secret).now()
            url = (
                f"https://auth.dhan.co/app/generateAccessToken"
                f"?dhanClientId={self.client_id}&pin={self.pin}&totp={totp_code}"
            )
            resp = requests.post(url, timeout=20)
            resp.raise_for_status()
            payload = resp.json()
            token = str(payload.get("accessToken") or payload.get("token") or "").strip()
            if not token:
                raise RuntimeError(f"Dhan TOTP token generation returned no accessToken: {payload}")
        elif self.static_token:
            token = self.static_token
        else:
            raise RuntimeError("Provide DHAN_PIN + DHAN_TOTP_SECRET (or DHAN_ACCESS_TOKEN) to authenticate.")

        self.dhan = dhanhq(self.client_id, token)

    def _load_scrip_master(self) -> pd.DataFrame:
        if self._scrip_df is not None and not self._scrip_df.empty:
            return self._scrip_df

        if os.path.exists(SCRIP_MASTER_CACHE):
            df = pd.read_csv(SCRIP_MASTER_CACHE, low_memory=False)
        else:
            resp = requests.get(DHAN_SCRIP_MASTER_URL, timeout=45)
            resp.raise_for_status()
            raw = pd.read_csv(io.StringIO(resp.text), low_memory=False)
            df = raw[
                (raw["SEM_EXM_EXCH_ID"] == "NSE")
                & (raw["SEM_INSTRUMENT_NAME"].isin(["FUTSTK", "OPTSTK"]))
            ].copy()
            if not df.empty:
                df.to_csv(SCRIP_MASTER_CACHE, index=False)

        self._scrip_df = df
        return df

    def get_underlying_and_lot_info(self, symbol: str) -> Tuple[int, int]:
        """
        Returns (underlying_security_id, lot_size) for an NSE F&O stock symbol.
        Uses FUTSTK row in Dhan scrip master for exact current lot size and underlying ID.
        """
        sym = symbol.strip().upper()
        df = self._load_scrip_master()
        fut_rows = df[
            (df["SEM_EXM_EXCH_ID"] == "NSE")
            & (df["SEM_INSTRUMENT_NAME"] == "FUTSTK")
            & (df["SEM_TRADING_SYMBOL"].astype(str).str.startswith(f"{sym}-"))
        ]
        if fut_rows.empty:
            raise ValueError(f"Symbol {sym} not found in active NSE FUTSTK scrip master.")

        first = fut_rows.iloc[0]
        lot_size = int(float(first["SEM_LOT_UNITS"]))
        # Dhan option_chain uses underlying scrip ID (SEM_UNDERLYING_SECURITY_ID if present, else NSE_EQ scrip)
        if "SEM_UNDERLYING_SECURITY_ID" in fut_rows.columns and pd.notna(first["SEM_UNDERLYING_SECURITY_ID"]):
            under_id = int(float(first["SEM_UNDERLYING_SECURITY_ID"]))
        else:
            under_id = int(float(first["SEM_SMST_SECURITY_ID"]))
        return under_id, lot_size

    def select_target_expiry(self, underlying_sec_id: int, today: datetime.date) -> Tuple[str, int]:
        """Fetches available expiries from Dhan and selects the expiry inside [28, 50] DTE."""
        if self.dhan is None:
            raise RuntimeError("Dhan client not connected. Call connect() first.")

        time.sleep(3.1)  # Respect Dhan option chain 1 req / 3 sec rate limit
        exp_resp = self.dhan.expiry_list(under_security_id=underlying_sec_id, under_exchange_segment="NSE_EQ")
        expiries = exp_resp.get("data", []) if isinstance(exp_resp, dict) else []
        if isinstance(expiries, dict):
            expiries = expiries.get("data", [])

        candidates: List[Tuple[int, str]] = []
        for exp_str in expiries:
            try:
                exp_dt = datetime.date.fromisoformat(str(exp_str).strip()[:10])
                dte = (exp_dt - today).days
                if TARGET_DTE_MIN <= dte <= TARGET_DTE_MAX:
                    candidates.append((dte, exp_dt.strftime("%Y-%m-%d")))
            except ValueError:
                continue

        if not candidates:
            raise ValueError(f"No expiry within {TARGET_DTE_MIN}-{TARGET_DTE_MAX} DTE found in {expiries}.")

        candidates.sort(key=lambda x: abs(x[0] - 40))  # Prefer closest to ~40 DTE
        best_dte, best_expiry = candidates[0]
        return best_expiry, best_dte

    def fetch_option_chain_quotes(
        self,
        symbol: str,
        underlying_sec_id: int,
        expiry: str,
        is_call: bool,
    ) -> List[OptionLegQuote]:
        """Fetches live option chain from DhanHQ and returns normalized OptionLegQuote list."""
        if self.dhan is None:
            raise RuntimeError("Dhan client not connected. Call connect() first.")

        time.sleep(3.1)  # Respect Dhan option chain 1 req / 3 sec rate limit
        oc_resp = self.dhan.option_chain(
            under_security_id=underlying_sec_id,
            under_exchange_segment="NSE_EQ",
            expiry=expiry,
        )
        raw_data = oc_resp.get("data", {}) if isinstance(oc_resp, dict) else {}
        oc_map = raw_data.get("oc", raw_data) if isinstance(raw_data, dict) else {}

        # Map strike -> OPTSTK security_id from scrip master as backup if option_chain omits security_id
        df = self._load_scrip_master()
        opt_type = "CE" if is_call else "PE"
        opt_rows = df[
            (df["SEM_EXM_EXCH_ID"] == "NSE")
            & (df["SEM_INSTRUMENT_NAME"] == "OPTSTK")
            & (df["SEM_TRADING_SYMBOL"].astype(str).str.startswith(f"{symbol.upper()}-"))
            & (df["SEM_EXPIRY_DATE"].astype(str).str.startswith(expiry))
            & (df["SEM_OPTION_TYPE"].astype(str).str.upper() == opt_type)
        ]
        sec_id_by_strike: Dict[float, str] = {}
        for _, r in opt_rows.iterrows():
            k = round(float(r["SEM_STRIKE_PRICE"]), 4)
            sec_id_by_strike[k] = str(int(float(r["SEM_SMST_SECURITY_ID"])))

        side_key = "ce" if is_call else "pe"
        quotes: List[OptionLegQuote] = []

        if isinstance(oc_map, dict):
            for strike_key, leg_pair in oc_map.items():
                try:
                    strike_val = round(float(strike_key), 4)
                except ValueError:
                    continue
                leg = (leg_pair or {}).get(side_key) or (leg_pair or {}).get(side_key.upper())
                if not isinstance(leg, dict):
                    continue

                bid = float(leg.get("top_bid_price") or leg.get("bid_price") or 0.0)
                ask = float(leg.get("top_ask_price") or leg.get("ask_price") or 0.0)
                oi = int(float(leg.get("oi") or leg.get("open_interest") or 0))
                sec_id = str(leg.get("security_id") or sec_id_by_strike.get(strike_val) or "").strip()
                if not sec_id:
                    continue

                quotes.append(
                    OptionLegQuote(
                        strike=strike_val,
                        security_id=sec_id,
                        bid=bid,
                        ask=ask,
                        oi=oi,
                    )
                )

        return quotes

    def execute_hedge_first_spread(self, plan: TradePlan) -> Dict[str, object]:
        """
        Places protective BUY hedge leg first, then SELL short leg, waits 15s, and audits fills.
        In DRY_RUN mode, simulates clean limit fills without sending live orders.
        """
        if self.dry_run:
            return {
                "hedge_status": "DRY_RUN_FILLED",
                "short_status": "DRY_RUN_FILLED",
                "hedge_fill_px": plan.hedge_limit_px,
                "short_fill_px": plan.short_limit_px,
                "orphan_warning": False,
                "raw": {"mode": "DRY_RUN"},
            }

        if self.dhan is None:
            raise RuntimeError("Dhan client not connected. Call connect() first.")

        # 1. Place protective BUY hedge leg first
        hedge_resp = self.dhan.place_order(
            security_id=str(plan.hedge_sec_id),
            exchange_segment=self.dhan.NSE_FNO,
            transaction_type=self.dhan.BUY,
            quantity=int(plan.qty),
            order_type=self.dhan.LIMIT,
            product_type=self.dhan.MARGIN,
            price=float(plan.hedge_limit_px),
        )
        hedge_order_id = str((hedge_resp.get("data") or {}).get("orderId") or "")

        # 2. Place SELL short leg second
        short_resp = self.dhan.place_order(
            security_id=str(plan.short_sec_id),
            exchange_segment=self.dhan.NSE_FNO,
            transaction_type=self.dhan.SELL,
            quantity=int(plan.qty),
            order_type=self.dhan.LIMIT,
            product_type=self.dhan.MARGIN,
            price=float(plan.short_limit_px),
        )
        short_order_id = str((short_resp.get("data") or {}).get("orderId") or "")

        # 3. Wait 15 seconds and audit both order statuses & average traded prices
        time.sleep(15)
        h_info = self._get_order_status_and_price(hedge_order_id, plan.hedge_limit_px)
        s_info = self._get_order_status_and_price(short_order_id, plan.short_limit_px)

        orphan = (h_info["status"] == "TRADED") != (s_info["status"] == "TRADED")
        return {
            "hedge_status": h_info["status"],
            "short_status": s_info["status"],
            "hedge_fill_px": h_info["avg_price"],
            "short_fill_px": s_info["avg_price"],
            "orphan_warning": orphan,
            "raw": {"hedge_order_id": hedge_order_id, "short_order_id": short_order_id},
        }

    def _get_order_status_and_price(self, order_id: str, fallback_px: float) -> Dict[str, object]:
        if not order_id or self.dhan is None:
            return {"status": "MISSING_ORDER_ID", "avg_price": fallback_px}
        try:
            resp = self.dhan.get_order_by_id(order_id)
            data = resp.get("data", resp) if isinstance(resp, dict) else {}
            if isinstance(data, list) and data:
                data = data[0]
            status = str(data.get("orderStatus") or "UNKNOWN").upper()
            avg_px = float(data.get("tradedPrice") or data.get("price") or fallback_px)
            return {"status": status, "avg_price": round(avg_px, 2)}
        except Exception as exc:
            return {"status": f"AUDIT_ERROR:{exc}", "avg_price": fallback_px}

    def get_positions_by_security_id(self) -> Dict[str, dict]:
        """Returns live Dhan positions keyed by securityId string."""
        if self.dry_run:
            return {}
        if self.dhan is None:
            raise RuntimeError("Dhan client not connected.")
        resp = self.dhan.get_positions()
        items = resp.get("data", []) if isinstance(resp, dict) else []
        out: Dict[str, dict] = {}
        for p in items or []:
            sec_id = str(p.get("securityId") or "").strip()
            if sec_id:
                out[sec_id] = p
        return out

    def get_today_exit_fills_by_security_id(self) -> Dict[str, float]:
        """Returns average traded price for today's TRADED orders keyed by securityId."""
        if self.dry_run:
            return {}
        if self.dhan is None:
            raise RuntimeError("Dhan client not connected.")
        resp = self.dhan.get_trade_book()
        trades = resp.get("data", []) if isinstance(resp, dict) else []
        fills: Dict[str, float] = {}
        for t in trades or []:
            sec_id = str(t.get("securityId") or "").strip()
            px = float(t.get("tradedPrice") or 0.0)
            if sec_id and px > 0:
                fills[sec_id] = round(px, 2)
        return fills
