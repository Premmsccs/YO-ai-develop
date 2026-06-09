import os
import asyncio
import httpx
import yfinance as yf
import pandas as pd
from datetime import datetime, timedelta
from typing import Any
import re

from app.core.logger import get_logger
from app.services.chat_helpers import LRUCache

logger = get_logger("stock")

# LRU Cache for stock responses (5 min TTL)
stock_cache = LRUCache(100, 5 * 60 * 1000)

ALPHA_VANTAGE_API_KEY = "16ACH50CR88LK2BG"
ALPHA_VANTAGE_URL = "https://www.alphavantage.co/query"

_STOCK_RE = re.compile(
    r"\b(?:stock|shares?|price|ticker|analysis|predict|indicator|analyze|chart)\b"
    r"\s+(?:for\s+|of\s+|price\s+)?([A-Z]{1,5})\b",
    re.IGNORECASE
)

# Reverse pattern: "AAPL stock", "TSLA price"
_STOCK_SUFFIX_RE = re.compile(
    r"\b([A-Z]{1,5})\s+(?:stock|shares?|price|analysis|chart)\b",
    re.IGNORECASE
)

# Well-known tickers (US + India + Global)
_KNOWN_TICKERS = frozenset([
    # US Large Cap
    "AAPL", "GOOG", "GOOGL", "MSFT", "AMZN", "META", "TSLA", "NVDA",
    "NFLX", "INTC", "AMD", "IBM", "ORCL", "CRM", "ADBE", "PYPL",
    "DIS", "BA", "GS", "JPM", "V", "MA", "WMT", "KO", "PEP",
    "NKE", "MCD", "SBUX", "UNH", "JNJ", "PFE", "MRNA", "UBER",
    # India (NSE)
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "SBIN",
    "WIPRO", "BHARTIARTL", "ITC", "KOTAKBANK", "LT", "AXISBANK",
    "MARUTI", "TATAMOTORS", "SUNPHARMA", "TITAN", "BAJFINANCE",
    "HCLTECH", "ADANIENT", "HINDUNILVR", "NESTLEIND", "POWERGRID",
    # Global
    "BABA", "TSM", "SHOP", "SQ", "SNAP", "SPOT", "PLTR", "COIN",
])

# Natural language company name → ticker
_COMPANY_NAMES: dict[str, str] = {
    "apple": "AAPL", "google": "GOOGL", "microsoft": "MSFT",
    "amazon": "AMZN", "tesla": "TSLA", "nvidia": "NVDA",
    "meta": "META", "facebook": "META", "netflix": "NFLX",
    "intel": "INTC", "oracle": "ORCL", "salesforce": "CRM",
    "adobe": "ADBE", "paypal": "PYPL", "disney": "DIS",
    "boeing": "BA", "goldman": "GS", "jpmorgan": "JPM",
    "visa": "V", "mastercard": "MA", "walmart": "WMT",
    "coca cola": "KO", "pepsi": "PEP", "nike": "NKE",
    "starbucks": "SBUX", "uber": "UBER", "reliance": "RELIANCE.NS",
    "tcs": "TCS.NS", "infosys": "INFY.NS", "wipro": "WIPRO.NS",
    "tata motors": "TATAMOTORS.NS", "maruti": "MARUTI.NS",
    "alibaba": "BABA", "shopify": "SHOP", "spotify": "SPOT",
    "palantir": "PLTR", "coinbase": "COIN",
}


def extract_stock_symbol(question: str) -> str | None:
    """Multi-strategy stock ticker extraction."""
    # Strategy 1: "stock AAPL", "analyze TSLA"
    m = _STOCK_RE.search(question)
    if m:
        sym = m.group(1).upper()
        if sym in _KNOWN_TICKERS or len(sym) <= 5:
            return sym

    # Strategy 2: "AAPL stock", "TSLA price"
    m2 = _STOCK_SUFFIX_RE.search(question)
    if m2:
        return m2.group(1).upper()

    # Strategy 3: Known tickers anywhere in text
    upper_words = question.upper().split()
    for w in upper_words:
        clean = re.sub(r"[^A-Z.]", "", w)
        if clean in _KNOWN_TICKERS:
            return clean

    # Strategy 4: Natural language ("how is Apple doing", "tesla stock")
    lower = question.lower()
    for name, ticker in _COMPANY_NAMES.items():
        if name in lower:
            return ticker

    # Strategy 5: Standalone uppercase 2-5 char word
    if "stock" in lower or "share" in lower or "price" in lower:
        for w in question.replace("?", "").split():
            if w.isupper() and 2 <= len(w) <= 5:
                return w

    return None


async def get_yahoo_finance_data(symbol: str) -> dict:
    """Fetch history and realtime data using yfinance."""
    def _fetch():
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="1mo")
        if hist.empty:
            raise ValueError(f"No data found for {symbol} on Yahoo Finance")
        
        data = []
        for index, row in hist.iterrows():
            data.append({
                "Date": index.strftime("%Y-%m-%d"),
                "Close": round(row["Close"], 2),
                "Volume": int(row["Volume"])
            })
        
        info = ticker.info
        current_price = info.get("currentPrice") or info.get("regularMarketPrice") or data[-1]["Close"]
        
        return {
            "source": "Yahoo Finance",
            "current_price": current_price,
            "data": data
        }
        
    return await asyncio.to_thread(_fetch)


async def get_alpha_vantage_data(symbol: str) -> dict:
    """Fetch history using Alpha Vantage as fallback."""
    params = {
        "function": "TIME_SERIES_DAILY",
        "symbol": symbol,
        "apikey": ALPHA_VANTAGE_API_KEY
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(ALPHA_VANTAGE_URL, params=params)
        
    resp.raise_for_status()
    result = resp.json()
    
    if "Time Series (Daily)" not in result:
        raise ValueError(f"Alpha Vantage API error or limit reached: {result}")
        
    ts = result["Time Series (Daily)"]
    dates = sorted(list(ts.keys()))[-30:] # last 30 days
    
    data = []
    for d in dates:
        data.append({
            "Date": d,
            "Close": round(float(ts[d]["4. close"]), 2),
            "Volume": int(ts[d]["5. volume"])
        })
        
    return {
        "source": "Alpha Vantage",
        "current_price": data[-1]["Close"],
        "data": data
    }


async def get_alpha_vantage_indicators(symbol: str) -> str:
    """Fetch indicators (SMA) using Alpha Vantage."""
    params = {
        "function": "SMA",
        "symbol": symbol,
        "interval": "daily",
        "time_period": "10",
        "series_type": "close",
        "apikey": ALPHA_VANTAGE_API_KEY
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(ALPHA_VANTAGE_URL, params=params)
        result = resp.json()
        if "Technical Analysis: SMA" in result:
            latest_date = list(result["Technical Analysis: SMA"].keys())[0]
            sma = result["Technical Analysis: SMA"][latest_date]["SMA"]
            return f"10-Day SMA is {sma}."
    except Exception as e:
        logger.warning(f"Failed to fetch indicators from Alpha Vantage: {e}")
    return ""


async def process_stock_query(symbol: str, question: str) -> dict:
    """Orchestrate stock data fetching with caching and fallback."""
    cache_key = f"stock_{symbol}"
    cached = stock_cache.get(cache_key)
    if cached:
        logger.info(f"Stock cache hit for {symbol}")
        return cached

    history_data = None
    source = ""
    error_msg = ""
    
    # 1. Try Yahoo Finance first (primary)
    try:
        logger.info(f"Trying Yahoo Finance for {symbol}...")
        history_data = await get_yahoo_finance_data(symbol)
        source = "Yahoo Finance"
    except Exception as e:
        logger.warning(f"Yahoo Finance failed for {symbol}: {e}. Falling back to Alpha Vantage...")
        
        # 2. Fallback to Alpha Vantage
        try:
            history_data = await get_alpha_vantage_data(symbol)
            source = "Alpha Vantage (Fallback)"
        except Exception as e2:
            logger.error(f"Alpha Vantage fallback failed for {symbol}: {e2}")
            error_msg = f"Could not fetch stock data for {symbol}. Both Yahoo Finance and Alpha Vantage failed."

    if not history_data:
        return {
            "error": error_msg,
            "reply": f"Sorry, I couldn't fetch the stock data for {symbol}."
        }

    # Fetch indicators concurrently if possible (Alpha Vantage)
    indicators = await get_alpha_vantage_indicators(symbol)

    current_price = history_data["current_price"]
    data_list = history_data["data"]
    
    if data_list:
        start_price = data_list[0]["Close"]
        end_price = data_list[-1]["Close"]
        trend = "up" if end_price > start_price else "down"
        pct_change = abs(round(((end_price - start_price) / start_price) * 100, 2))
    else:
        trend = "flat"
        pct_change = 0

    reply = (
        f"📊 **Stock Analysis for {symbol}** (Source: {source})\n\n"
        f"Current Price: **${current_price}**\n"
        f"30-Day Trend: It is trending {trend} by {pct_change}%.\n"
        f"{indicators}\n\n"
        f"I've plotted the 30-day price history for you below."
    )

    chart = {
        "type": "line",
        "title": f"{symbol} Stock Price (30 Days)",
        "xKey": "Date",
        "yKey": "Close"
    }

    result = {
        "reply": reply,
        "data": data_list,
        "chart": chart,
        "intent": "DATA" # force rendering a chart
    }
    
    stock_cache.set(cache_key, result)
    return result

