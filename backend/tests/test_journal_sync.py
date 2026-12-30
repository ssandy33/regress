"""Schwab -> journal sync: window, lock, idempotency, errors, endpoint."""

import threading
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import database
from app.models.database import AppSetting, Base, JournalSyncState, Position, Trade
from app.services import journal_sync, schwab_client
from app.services.journal_sync import JournalSyncScheduler, next_delay, run_sync, sync_window
from app.services.realized_pnl_schwab import TRADER_TZ
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError
from app.services.schwab_client import SchwabClient, SchwabClientError
from app.services.schwab_import import execute_import, preview_import
from tests.test_realized_pnl_trader_api import fee, leg, removal, trade

TODAY = datetime.now(TRADER_TZ).date()


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def occ(ticker: str, days_out: int, side: str, strike: float) -> str:
    expires = TODAY + timedelta(days=days_out)
    return f"{ticker:<6}{expires:%y%m%d}{side}{round(strike * 1000):08d}"


F_CALL, VALE_PUT = occ("F", 51, "C", 14), occ("VALE", 30, "P", 9)


class FakeSchwab:
    """Two accounts, answering by date range like Schwab does."""

    def __init__(self):
        self.accounts = {
            "HASH1": [trade(ago(1), leg(F_CALL, -1, 0.17, "OPENING"))],
            "HASH2": [
                trade(ago(1), leg(VALE_PUT, -1, 0.18, "OPENING")),
                {**trade(ago(1)), "type": "JOURNAL", "transferItems": [fee("", 5.0)]},
            ],
        }
        self.windows = []
        self.error = None

    def get_account_numbers(self):
        if self.error:
            raise self.error
        return [
            {"accountNumber": f"1234{n}", "hashValue": n} for n in self.accounts
        ]

    def get_transactions(self, account_hash, start, end):
        self.windows.append((start, end))
        moment = datetime.fromisoformat
        return [
            raw for raw in self.accounts[account_hash]
            if moment(start) <= moment(raw["time"]) <= moment(end)
        ]


@pytest.fixture()
def schwab():
    fake = FakeSchwab()
    with patch("app.services.schwab_import.SchwabClient", return_value=fake):
        yield fake


@pytest.fixture()
def sessions(tmp_path):
    """A file database, so that two sessions are two connections."""
    engine = create_engine(
        f"sqlite:///{tmp_path}/sync.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture()
def db(sessions):
    with sessions() as session:
        session.add(AppSetting(key="schwab_access_token", value="token"))
        session.commit()
        yield session


def add_trade(db, trade_type="sell_put", days_ago=20, expires=-5, **fields):
    position = Position(
        id="old", ticker="F", shares=0, broker_cost_basis=0, strategy="csp",
        opened_at=ago(days_ago),
    )
    values = {"strike": 11.0, "expiration": ago(-expires), "premium": 0.2, "quantity": 1}
    db.merge(position)
    db.add(
        Trade(
            id=f"{trade_type}-{days_ago}", position_id="old", trade_type=trade_type,
            opened_at=ago(days_ago), **values | fields,
        )
    )
    db.commit()


def journaled(db) -> list[tuple]:
    rows = db.query(Trade, Position.ticker).join(Position).order_by(Position.ticker)
    return [(ticker, t.trade_type, t.strike, t.premium, t.quantity) for t, ticker in rows]


# --- Pure ---

DAY = date(2026, 12, 30)


@pytest.mark.unit
@pytest.mark.parametrize(
    "newest, start, cursor, expected",
    [
        # Production's first run: the day after the newest CSV trade.
        (date(2026, 9, 21), None, None, (date(2026, 9, 22), date(2026, 9, 22))),
        (None, None, None, (date(2026, 12, 27), date(2026, 12, 27))),
        # Later runs overlap, whatever has been journaled since.
        (DAY, date(2026, 9, 22), DAY, (date(2026, 12, 27), date(2026, 9, 22))),
        # The overlap never reaches back into the CSV history.
        (DAY, date(2026, 12, 29), DAY, (date(2026, 12, 29), date(2026, 12, 29))),
    ],
)
def test_sync_window(newest, start, cursor, expected):
    assert sync_window(DAY, newest, start, cursor) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "local, minutes",
    [
        ("2026-12-30T06:00", 10), ("2026-12-30T14:29", 10), ("2026-12-30T14:30", 60),
        ("2026-12-30T05:45", 15), ("2026-12-30T02:00", 60), ("2026-12-27T10:00", 60),
    ],
)
def test_next_delay(local, minutes):
    now = datetime.fromisoformat(local).replace(tzinfo=TRADER_TZ).astimezone(timezone.utc)
    assert next_delay(now) == minutes * 60


@pytest.mark.unit
@pytest.mark.parametrize(
    "status, calls", [(429, 2), (503, 2), (None, 2), (400, 1), (403, 1), (404, 1)]
)
def test_chain_is_retried_only_when_the_failure_can_pass(status, calls):
    request = httpx.Request("GET", "https://x")
    failure = httpx.ReadTimeout("slow") if status is None else httpx.Response(
        status, text="", request=request
    )
    chain = {"status": "SUCCESS", "putExpDateMap": {"2027-01-29:30": {}}}
    answers = [failure, httpx.Response(200, json=chain, request=request)]
    with (
        patch.object(schwab_client, "SchwabTokenManager"),
        patch.object(schwab_client.httpx, "get", side_effect=answers) as get,
        patch.object(SchwabClient.get_option_chain.retry, "sleep") as sleep,
    ):
        if calls == 1:
            with pytest.raises(SchwabClientError):
                SchwabClient().get_option_chain("F")
        else:
            assert SchwabClient().get_option_chain("F") == chain
            sleep.assert_called_once_with(2)
    assert get.call_count == calls


# --- Syncing ---


@pytest.mark.integration
def test_sync_imports_every_account_once(db, schwab):
    first = run_sync(db)
    assert (first["status"], first["accounts_read"], first["imported"]) == ("success", 2, 2)
    assert first["skip_reasons"] == {"transfer": 1}
    expected = [("F", "sell_call", 14.0, 0.17, 1), ("VALE", "sell_put", 9.0, 0.18, 1)]
    assert journaled(db) == expected
    assert {p.status for p in db.query(Position)} == {"open"}

    second = run_sync(db)
    assert (second["imported"], second["skipped_duplicates"]) == (0, 2)
    assert journaled(db) == expected
    assert second["state"]["cursor_date"] == TODAY.isoformat()
    assert second["state"]["last_error"] is None


@pytest.mark.integration
def test_first_sync_starts_after_the_newest_journal_trade(db, schwab):
    add_trade(db, days_ago=20)
    schwab.accounts["HASH1"].insert(0, trade(ago(20), leg(F_CALL, -1, 0.3, "OPENING")))
    result = run_sync(db)
    assert (result["start_date"], result["end_date"]) == (ago(19), TODAY.isoformat())
    # Midnight in Arizona, through now: today's own trades are included.
    start, end = schwab.windows[0]
    assert start == f"{ago(19)}T07:00:00.000Z"
    assert end > f"{TODAY.isoformat()}T00:00:00.000Z"
    assert result["imported"] == 2

    run_sync(db)
    assert schwab.windows[-1][0] == f"{ago(3)}T07:00:00.000Z"


@pytest.mark.integration
def test_a_trade_from_today_in_the_journal_leaves_nothing_to_read(db, schwab):
    add_trade(db, days_ago=0, expires=30)
    result = run_sync(db)
    assert (result["status"], schwab.windows) == ("success", [])
    assert result["state"]["last_imported"] == 0
    assert result["state"]["cursor_date"] is None  # so tomorrow starts from the journal again


@pytest.mark.integration
def test_an_expiry_goes_to_the_position_it_was_sold_in(db, schwab):
    """Even when the calendar already closed that position and a new one is open."""
    add_trade(db, days_ago=20, expires=-4, closed_at=ago(4))
    db.get(Position, "old").status = "closed"
    db.commit()
    put = occ("F", -4, "P", 11)
    text = "REMOVAL OF OPTION DUE TO EXPIRATION"
    schwab.accounts = {
        "HASH1": [
            trade(ago(2), leg(occ("F", 40, "P", 10), -1, 0.2, "OPENING")),
            removal(ago(1), put, 1, text),
        ]
    }
    assert run_sync(db)["imported"] == 2
    expired = db.query(Trade).filter(Trade.trade_type == "expired").one()
    assert expired.position_id == "old"
    new = db.query(Trade).filter(Trade.strike == 10.0).one()
    assert (new.closed_at, new.position.status) == (None, "open")
    assert run_sync(db)["imported"] == 0
    assert db.query(Trade).filter(Trade.trade_type == "expired").count() == 1


@pytest.mark.integration
def test_a_csv_uploaded_after_a_sync_adds_nothing(client, schwab):
    from app.main import app

    session = next(app.dependency_overrides[database.get_db]())
    session.add(AppSetting(key="schwab_access_token", value="token"))
    session.commit()
    assert client.post("/api/journal/sync").json()["imported"] == 2
    sold = datetime.fromisoformat(ago(1)).strftime("%m/%d/%Y")
    expires = (TODAY + timedelta(days=30)).strftime("%m/%d/%Y")
    csv = (
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        f'"{sold}","Sell to Open","VALE {expires} 9.00 P","","1","$0.18","$0.66","$17.34"\n'
    )
    result = client.post("/api/journal/import/csv", files={"file": ("t.csv", csv)}).json()
    assert (result["imported"], result["skipped_duplicates"]) == (0, 1)


@pytest.mark.integration
def test_manual_import_reads_every_account_through_the_end_date(db, schwab):
    preview = preview_import(db, ago(5), TODAY.isoformat())
    assert (preview["account_number"], preview["new_count"]) == ("****ASH1, ****ASH2", 2)
    assert execute_import(db, ago(5), TODAY.isoformat())["imported"] == 2
    # A trade on the end date itself is not cut off at midnight.
    assert preview_import(db, ago(5), ago(1))["duplicates"] == 2


# --- Lock ---


@pytest.mark.integration
def test_only_one_connection_gets_the_lock(sessions):
    with sessions() as one, sessions() as two:
        assert journal_sync.acquire_lock(one, "one")
        assert not journal_sync.acquire_lock(two, "two")
        journal_sync.release_lock(two, "two")  # not its lock to release
        assert not journal_sync.acquire_lock(two, "two")
        one.get(JournalSyncState, 1).lock_expires_at = 1  # its process died long ago
        one.commit()
        assert journal_sync.acquire_lock(two, "two")


@pytest.mark.integration
def test_a_second_sync_does_not_start(db, sessions, schwab):
    assert journal_sync.acquire_lock(db, "someone else")
    with sessions() as other:
        assert run_sync(other)["status"] == "already_running"
    assert schwab.windows == []


# --- Errors ---


@pytest.mark.integration
def test_not_connected_is_recorded_and_quiet(sessions, schwab, caplog):
    with sessions() as session:
        for _ in range(3):
            result = run_sync(session)
    assert result["status"] == "failed"
    assert result["state"]["last_error"].startswith("schwab_not_connected")
    assert result["state"]["last_run_at"] and not result["state"]["last_success_at"]
    assert schwab.windows == []
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    "error, reason",
    [
        (SchwabAuthError("secret", code=SchwabAuthCode.TOKEN_EXPIRED), "schwab_sign_in_expired"),
        (SchwabClientError("secret"), "schwab_unavailable"),
        (RuntimeError("secret"), "internal_error"),
    ],
)
def test_a_failure_is_recorded_and_the_next_sync_recovers(db, schwab, caplog, error, reason):
    schwab.error = error
    failed = run_sync(db)
    assert failed["error"].startswith(reason)
    assert failed["state"]["cursor_date"] is None
    assert "secret" not in str(failed) + caplog.text
    schwab.error = None
    assert run_sync(db)["imported"] == 2


# --- Background job and endpoint ---


@pytest.mark.integration
def test_the_scheduler_syncs_and_stops(db, sessions, schwab, monkeypatch):
    monkeypatch.setattr(settings, "journal_sync_startup_delay_seconds", 0)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    synced = threading.Event()

    def delay(_now):
        synced.set()
        return 3600

    monkeypatch.setattr(journal_sync, "next_delay", delay)
    scheduler = JournalSyncScheduler()
    scheduler.start()
    assert synced.wait(10)
    scheduler.stop()
    assert not scheduler._thread.is_alive()
    assert len(journaled(db)) == 2


@pytest.mark.integration
def test_sync_endpoint_and_status(client, schwab):
    before = client.get("/api/journal/sync").json()
    assert (before["enabled"], before["last_run_at"]) == (False, None)
    body = client.post("/api/journal/sync").json()
    assert (body["status"], body["imported"]) == ("failed", 0)
    assert client.get("/api/journal/sync").json() == body["state"]


@pytest.mark.integration
def test_sync_endpoint_needs_a_sign_in_that_can_write(client, monkeypatch):
    import jwt

    from app.auth import get_current_user
    from app.main import app

    del app.dependency_overrides[get_current_user]
    secret = "s" * 32
    monkeypatch.setattr(settings, "nextauth_secret", secret)
    monkeypatch.setattr(settings, "readonly_users", "viewer")
    monkeypatch.setattr(settings, "allowed_users", "owner")

    def post(user):
        token = jwt.encode({"username": user}, secret, algorithm="HS256")
        return client.post("/api/journal/sync", headers={"Authorization": f"Bearer {token}"})

    assert client.post("/api/journal/sync").status_code == 401
    assert post("viewer").status_code == 403
    assert post("owner").status_code == 200
