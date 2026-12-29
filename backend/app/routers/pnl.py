"""Realized gains and losses by tax year. Read-only."""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session as DBSession

from app.models.database import get_db
from app.models.schemas import RealizedPnlResponse
from app.services.realized_pnl_schwab import InvalidYearError, get_realized_pnl

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pnl", tags=["pnl"])


@router.get("/realized", response_model=RealizedPnlResponse)
def get_realized(
    response: Response,
    year: Optional[int] = Query(
        default=None, description="Tax year. Defaults to the current year in Arizona."
    ),
    db: DBSession = Depends(get_db),
) -> RealizedPnlResponse:
    """Return estimated realized gains and losses for a tax year.

    Short-term and long-term, each split into stock and options. When Schwab is not
    connected the figures are null, with the reason in ``null_reasons``.
    """
    response.headers["Cache-Control"] = "no-store"
    try:
        return get_realized_pnl(db, year)
    except InvalidYearError as exc:
        # The same 422 shape FastAPI sends for any other bad query value.
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("query", "year"), "msg": str(exc), "input": year}]
        ) from None
    except Exception:  # noqa: BLE001 — last-resort wrapper before HTTP 500
        logger.exception("Failed to compute realized P&L")
        raise HTTPException(
            status_code=500, detail="Failed to load realized P&L. Please try again."
        ) from None
