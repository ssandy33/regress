"""Synthetic Schwab transactions, in Schwab's own shape, for the QA stub client.

Dates count back from today, so the current year usually has something in it. Never
reachable in production: see :mod:`app.services.market_client`.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.services.realized_pnl import Holding

# What is left after the transactions below, plus 50 NVDA bought before the history starts.
HOLDINGS = {
    "SOFI": Holding(Decimal(100), Decimal(15)),
    "BB": Holding(Decimal(60), Decimal("9.93")),
}


def _day(days_ago: int) -> date:
    return datetime.now(timezone.utc).date() - timedelta(days=days_ago)


def _record(number: int, on: date, items: list[dict], net: float, **extra) -> dict:
    return {
        "activityId": number,
        "type": "TRADE",
        "status": "VALID",
        "tradeDate": f"{on.isoformat()}T15:30:00.000Z",
        "netAmount": net,
        "transferItems": items,
        **extra,
    }


def stock(number: int, on: date, symbol: str, quantity: float, price: float, **extra) -> dict:
    instrument = {"assetType": "EQUITY", "symbol": symbol}
    items = [{"instrument": instrument, "amount": quantity, "price": price}]
    return _record(number, on, items, round(-quantity * price, 2), **extra)


def option(
    number: int,
    on: date,
    underlying: str,
    put_call: str,
    strike: float,
    expires: date,
    quantity: int,
    price: float,
    fee: float = 0.66,
    **extra,
) -> dict:
    """``quantity`` is negative when selling. A ``price`` of 0 means the option was removed."""
    code = f"{underlying:<6}{expires:%y%m%d}{put_call[0]}{round(strike * 1000):08d}"
    instrument = {
        "assetType": "OPTION",
        "symbol": code,
        "underlyingSymbol": underlying,
        "putCall": put_call,
        "strikePrice": strike,
        "expirationDate": f"{expires.isoformat()}T20:00:00.000Z",
        "optionPremiumMultiplier": 100,
    }
    items = [{"instrument": instrument, "amount": quantity, "price": price}]
    net = 0.0
    if price:
        items.append({"amount": fee, "cost": -fee, "feeType": "COMMISSION"})
        net = round(-quantity * price * 100 - fee, 2)
    else:
        extra = {"type": "RECEIVE_AND_DELIVER", **extra}
    return _record(number, on, items, net, **extra)


def transfer(number: int, on: date, symbol: str, quantity: float, price: float, **extra) -> dict:
    """Shares moved in: positive amount and cost, no positionEffect, and no cash."""
    record = stock(number, on, symbol, quantity, price, **{"netAmount": 0.0, **extra})
    record["transferItems"][0]["cost"] = round(quantity * price, 2)
    return record


def transactions() -> list[dict]:
    return [
        # Held for more than a year.
        stock(1, _day(500), "F", 100, 10.0),
        stock(2, _day(40), "F", -100, 12.5),
        # A put that is assigned, then the shares sold at a loss and bought back.
        option(3, _day(90), "SOFI", "PUT", 20.0, _day(60), -1, 1.0),
        option(4, _day(60), "SOFI", "PUT", 20.0, _day(60), 1, 0, description="Assigned"),
        stock(5, _day(60), "SOFI", 100, 20.0),
        stock(6, _day(30), "SOFI", -100, 16.0),
        stock(7, _day(20), "SOFI", 100, 15.0),
        # One call bought back, one that expires.
        option(8, _day(80), "F", "CALL", 13.0, _day(50), -1, 0.5),
        option(9, _day(65), "F", "CALL", 13.0, _day(50), 1, 0.2),
        option(10, _day(75), "NOK", "PUT", 4.0, _day(45), -2, 0.1),
        option(11, _day(45), "NOK", "PUT", 4.0, _day(45), 2, 0, description="Expired"),
        # Bought before the history starts, so its cost is unknown.
        stock(12, _day(35), "NVDA", -50, 180.0),
        # Moved in from another account, then partly sold.
        transfer(13, _day(70), "BB", 100, 9.93),
        stock(14, _day(25), "BB", -40, 11.0),
    ]
