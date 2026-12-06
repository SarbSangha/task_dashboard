"""Round 9 fix-check: tell a transient database failure from a bad-data one.

The capture routers isolate each event in its own savepoint and answer a failing
event 'rejected' - the extension then drops it for good. That is right for a bad
payload (a value too big for its column, a NUL byte JSONB can't store), but a
lost connection, a statement timeout, a deadlock or an aborted transaction says
nothing about the event: the whole batch must fail (500) so it is retried.
"""
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, PendingRollbackError, TimeoutError as PoolTimeout

try:  # the NullPool connection limiter's "budget is full" error (database_config.py)
    from database_config import ConnectionPoolSaturatedError
except Exception:  # noqa: BLE001
    ConnectionPoolSaturatedError = ()  # type: ignore[assignment]


def is_transient_db_error(exc: BaseException) -> bool:
    if isinstance(exc, (OperationalError, InterfaceError, PendingRollbackError, PoolTimeout)):
        return True
    if ConnectionPoolSaturatedError and isinstance(exc, ConnectionPoolSaturatedError):
        return True
    if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
        return True
    return False
