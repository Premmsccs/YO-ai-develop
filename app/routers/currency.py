"""
currency.py — FastAPI router for live exchange rates.

GET /api/v1/currency/rates?base=usd
Returns live rates from the configured EXCHANGE_API_URL (fawazahmed0 CDN).
"""

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from app.services.chat_helpers import get_exchange_rates
from app.core.logger import get_logger

router = APIRouter()
logger = get_logger("currency")


@router.get("/rates")
async def exchange_rates(base: str = Query(default="usd", description="Base currency code, e.g. usd, eur, inr")):
    """
    Return live exchange rates for the given base currency.
    Example: GET /api/v1/currency/rates?base=usd
    """
    try:
        data = await get_exchange_rates(base_currency=base)
        return JSONResponse(content=data)
    except RuntimeError as exc:
        logger.error(f"Exchange rate error: {exc}")
        return JSONResponse(
            status_code=502,
            content={"error": str(exc)},
        )
