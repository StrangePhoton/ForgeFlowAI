"""Process-local admission for PostgreSQL approval decisions.

One approval can hold two SQLAlchemy connections at once: the lease session
and the request session that reads or writes work orders. The checkpointer
uses psycopg and is not part of this pool. Other HTTP handlers are not
admitted here, so a leftover slot is headroom, not a reservation those
handlers cannot take.
"""

import threading

from forgeflow.errors import ApprovalOverloadedError, ApprovalUnavailableError

_CONNECTIONS_PER_APPROVAL = 2


def approval_admission_limit(pool_size: int, max_overflow: int) -> int:
    """Return how many PostgreSQL approvals may hold a permit together.

    A pool smaller than two connections cannot serve one approval without
    circular waiting, so the limit is 0 and acquisition fails immediately.
    A pool of exactly two connections admits one approval and has no leftover
    slot. A larger pool leaves one slot outside this budget.
    """
    capacity = pool_size + max_overflow
    if capacity < _CONNECTIONS_PER_APPROVAL:
        return 0
    reserved = 1 if capacity > _CONNECTIONS_PER_APPROVAL else 0
    return (capacity - reserved) // _CONNECTIONS_PER_APPROVAL


class ApprovalPermit:
    """One admitted approval. Release is idempotent and does not await."""

    def __init__(self, admission: "ApprovalAdmission") -> None:
        self._admission = admission
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._admission._release_one()


class ApprovalAdmission:
    """Shared non-waiting limiter for one SQLAlchemy pool.

    The counter changes only while a threading lock is held, and that section
    does not await. Cancellation cannot split a successful acquire from the
    permit that releases it. Requests do not queue.
    """

    def __init__(self, pool_size: int, max_overflow: int) -> None:
        self._limit = approval_admission_limit(pool_size, max_overflow)
        self._in_use = 0
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._in_use

    def acquire(self) -> ApprovalPermit:
        """Take one permit or fail before any approval connection is checked out."""
        if self._limit <= 0:
            raise ApprovalUnavailableError("Approval processing is unavailable")
        with self._lock:
            if self._in_use >= self._limit:
                raise ApprovalOverloadedError("Approval processing is at capacity")
            self._in_use += 1
        return ApprovalPermit(self)

    def _release_one(self) -> None:
        with self._lock:
            if self._in_use == 0:
                return
            self._in_use -= 1
