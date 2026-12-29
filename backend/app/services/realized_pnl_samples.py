"""Redacted copies of Schwab transactions, to check their real shape in production.

Only the fields named here are copied. Account numbers, hashes, activity ids and order ids
never are, and the free-text description is masked, because it can quote an account number.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from app.models.schemas import RealizedRawItem, RealizedRawSample

MAX_SAMPLES = 20
_NOT_SENT = "not_sent: Schwab did not send this field."
# Kept: dates, dollar amounts and prices with cents. Masked: any other word with 3+ digits.
_WORD_RE = re.compile(
    r"(?P<keep>(?<!\S)(?:\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})|\$\d{1,6}(?:\.\d+)?|\d{1,5}\.\d{1,4})(?!\S))"
    r"|(?P<word>[\w*.\-]*\d[\w*.\-]*)"
)


def mask(text: str) -> str:
    def replace(match: re.Match) -> str:
        if match["keep"]:
            return match["keep"]
        word = match["word"]
        return "#" if sum(char.isdigit() for char in word) >= 3 else word

    return _WORD_RE.sub(replace, text)


def _text(value: Any) -> Optional[str]:
    return str(value)[:60] if value not in (None, "") else None


def _amount(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build(model: Callable, **fields):
    reasons = {name: _NOT_SENT for name, value in fields.items() if value is None}
    return model(**fields, null_reasons=reasons)


def redact(raw: dict) -> RealizedRawSample:
    """``raw`` has ``transferItems`` whose ``instrument`` is a dict."""
    # Masked before it is cut short, so that no part of a number is left at the end.
    description = _text(mask(str(raw.get("description") or "")))
    return _build(
        RealizedRawSample,
        why=[],
        type=_text(raw.get("type")),
        description=description,
        trade_date=_text(raw.get("tradeDate")),
        time=_text(raw.get("time")),
        status=_text(raw.get("status")),
        net_amount=_amount(raw.get("netAmount")),
        items=[
            _build(
                RealizedRawItem,
                asset_type=_text(item["instrument"].get("assetType")),
                symbol=_text(item["instrument"].get("symbol")),
                put_call=_text(item["instrument"].get("putCall")),
                strike_price=_amount(item["instrument"].get("strikePrice")),
                expiration_date=_text(item["instrument"].get("expirationDate")),
                amount=_amount(item.get("amount")),
                cost=_amount(item.get("cost")),
                price=_amount(item.get("price")),
                position_effect=_text(item.get("positionEffect")),
                fee_type=_text(item.get("feeType")),
            )
            for item in raw["transferItems"]
        ],
    )


def choose(
    records: dict[str, RealizedRawSample],
    no_opening: set[str],
    transfers: set[str],
    unmarked: set[str],
) -> list[RealizedRawSample]:
    """The transactions worth a look, the most puzzling first, newest first within each."""
    reasons = (
        ("no_opening_lot", no_opening),
        ("transfer", transfers),
        ("missing_position_effect", unmarked),
    )
    found = [
        (why, sample)
        for key, sample in records.items()
        if (why := [name for name, keys in reasons if key in keys])
    ]
    order = [name for name, _ in reasons]
    found.sort(key=lambda pair: pair[1].trade_date or "", reverse=True)
    found.sort(key=lambda pair: order.index(pair[0][0]))
    return [sample.model_copy(update={"why": why}) for why, sample in found[:MAX_SAMPLES]]
