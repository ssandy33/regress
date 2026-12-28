"""What the last real calls to an outside data provider told us (#507).

Clients record the outcome of calls they were making anyway, so a health check can
read provider state without spending any of the provider's daily quota.

The record is in memory only: the backend runs as one process, a restart simply starts
again with no record, and the read-only MCP tools must not write to the database.
"""

import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal, Optional

ALPHA_VANTAGE = "alpha_vantage"

# unreachable: network error or HTTP error status.
# refused: it answered, but without data (quota used up, or an unexpected body).
FailureKind = Literal["unreachable", "refused"]


@dataclass(frozen=True)
class ProviderRecord:
    last_success_at: Optional[datetime] = None
    last_failure_at: Optional[datetime] = None
    # How the latest call failed; ``None`` when it succeeded or none was made.
    failure: Optional[FailureKind] = None
    # Unreachable results in a row, up to and including the latest call.
    consecutive_unreachable: int = 0


_lock = threading.Lock()
_records: dict[str, ProviderRecord] = {}


def record_success(provider: str) -> None:
    with _lock:
        _records[provider] = replace(
            _records.get(provider, ProviderRecord()),
            last_success_at=datetime.now(timezone.utc),
            failure=None,
            consecutive_unreachable=0,
        )


def record_failure(provider: str, kind: FailureKind) -> None:
    with _lock:
        current = _records.get(provider, ProviderRecord())
        _records[provider] = replace(
            current,
            last_failure_at=datetime.now(timezone.utc),
            failure=kind,
            # Any answer at all, even a refusal, means the provider is up.
            consecutive_unreachable=(
                current.consecutive_unreachable + 1 if kind == "unreachable" else 0
            ),
        )


def get_record(provider: str) -> ProviderRecord:
    with _lock:
        return _records.get(provider, ProviderRecord())


def clear() -> None:
    """Forget every record (for testing)."""
    with _lock:
        _records.clear()
