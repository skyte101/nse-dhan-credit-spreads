import os

# --- MASTER SAFETY & SIZING CONTROLS ---
DRY_RUN = True                        # Keep True during validation; flip False for live Dhan orders
FIXED_LOTS = 1                        # 1-lot starter mode (~₹25k-₹45k max risk per trade)
MAX_RISK_PER_LOT_INR = 55000          # Safety ceiling: skip if 1-lot defined risk > ₹55,000
MAX_PORTFOLIO_SLOTS = 5               # Max 5 concurrent open spreads
MAX_PER_SECTOR = 2                    # Max 2 open spreads in the same sector
MIN_CREDIT_YIELD_PCT = 8.0            # Net Credit / Spread Width >= 8.0%
MAX_BID_ASK_SPREAD_PCT = 12.0         # Reject illiquid strikes where (Ask - Bid) / Mid > 12%
MIN_OPTION_OI = 500                   # Minimum Open Interest required on both legs
TARGET_DTE_MIN = 28                   # Next-month expiry window (28 to 50 calendar days)
TARGET_DTE_MAX = 50
PROFIT_TAKE_PCT = 75.0                # Alert/flag profit booking once 75% of max credit is captured
EXPIRY_EXIT_DAYS = 4                  # Alert T-4 calendar days before expiry to avoid delivery margin
MIN_VIX_FOR_BULL_PUT = 14.0           # Bull Put Spreads allowed only when India VIX >= 14.0

# --- DYNAMIC UNIVERSE & TWO-STAGE LIQUIDITY CONTROLS ---
DHAN_SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
MIN_AVG_DAILY_TURNOVER_INR = 50_00_00_000  # Stage 1 EOD liquidity gate: >= ₹50 Crore 20D avg cash turnover
MIN_SPOT_PRICE_INR = 100.0            # Avoid sub-₹100 tick-size distortion
MIN_UNIVERSE_HEALTH_PCT = 80.0        # Dead-man switch: abort EOD scan if <80% active F&O tickers return data
MORNING_CUTOFF_HOUR = 10              # Guard against delayed GitHub cron: no new entries after 10:45 AM IST
MORNING_CUTOFF_MINUTE = 45

# --- FILE PATHS ---
DATA_DIR = "data"
REVIEW_QUEUE_CSV = os.path.join(DATA_DIR, "daily_review_queue.csv")
ORDER_LEDGER_CSV = os.path.join(DATA_DIR, "order_ledger.csv")
JOURNAL_CSV = os.path.join(DATA_DIR, "trading_journal_credit_spreads.csv")
SCRIP_MASTER_CACHE = "dhan_fno_scrip_master.csv"

# --- FAST SECTOR OVERRIDES (New F&O additions auto-resolve via yfinance info or UNCLASSIFIED) ---
SECTOR_OVERRIDES = {
    "RELIANCE": "ENERGY", "ONGC": "ENERGY", "IOC": "ENERGY", "BPCL": "ENERGY", "GAIL": "ENERGY",
    "NTPC": "POWER", "POWERGRID": "POWER", "TATAPOWER": "POWER", "PFC": "POWER", "RECLTD": "POWER",
    "HDFCBANK": "BANKING", "ICICIBANK": "BANKING", "SBIN": "BANKING", "AXISBANK": "BANKING",
    "KOTAKBANK": "BANKING", "INDUSINDBK": "BANKING", "BANKBARODA": "BANKING", "CANBK": "BANKING",
    "PNB": "BANKING", "FEDERALBNK": "BANKING", "IDFCFIRSTB": "BANKING", "AUBANK": "BANKING",
    "BAJFINANCE": "NBFC", "BAJAJFINSV": "NBFC", "JIOFIN": "NBFC", "SHRIRAMFIN": "NBFC",
    "CHOLAFIN": "NBFC", "HDFCAMC": "NBFC", "SBILIFE": "INSURANCE", "HDFCLIFE": "INSURANCE",
    "TCS": "IT", "INFY": "IT", "HCLTECH": "IT", "WIPRO": "IT", "TECHM": "IT", "LTIM": "IT",
    "MARUTI": "AUTO", "M&M": "AUTO", "TATAMOTORS": "AUTO", "BAJAJ-AUTO": "AUTO",
    "EICHERMOT": "AUTO", "HEROMOTOCO": "AUTO", "ASHOKLEY": "AUTO", "TVSMOTOR": "AUTO",
    "SUNPHARMA": "PHARMA", "CIPLA": "PHARMA", "DRREDDY": "PHARMA", "DIVISLAB": "PHARMA",
    "LUPIN": "PHARMA", "AUROPHARMA": "PHARMA", "APOLLOHOSP": "HEALTHCARE",
    "HINDUNILVR": "FMCG", "ITC": "FMCG", "NESTLEIND": "FMCG", "BRITANNIA": "FMCG",
    "TATACONSUM": "FMCG", "GODREJCP": "FMCG", "DABUR": "FMCG", "MARICO": "FMCG",
    "TATASTEEL": "METALS", "HINDALCO": "METALS", "JSWSTEEL": "METALS", "VEDL": "METALS", "NMDC": "METALS",
    "LT": "INFRA", "ULTRACEMCO": "CEMENT", "GRASIM": "CEMENT", "AMBUJACEM": "CEMENT",
    "BHARTIARTL": "TELECOM", "ADANIENT": "CONGLOMERATE", "ADANIPORTS": "INFRA",
    "TITAN": "CONSUMER", "TRENT": "CONSUMER", "ASIANPAINT": "CONSUMER", "DLF": "REALTY", "HAL": "DEFENCE", "BEL": "DEFENCE",
}

# Emergency fallback only if Dhan's live scrip master URL is unreachable
FALLBACK_FNO_SYMBOLS = sorted(SECTOR_OVERRIDES.keys())


def get_github_repo_review_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    return f"https://github.com/{repo}/edit/main/{DATA_DIR}/daily_review_queue.csv" if repo else ""
