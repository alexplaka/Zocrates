"""SQLite connection helpers shared by Zocrates persistence layers.

Zocrates opens several auxiliary SQLite databases (``conversion_meta.db`` in the
document processor, ``fts_index.db`` in the vector store). Call sites
consistently use ``with _open_*_db(...) as conn:`` for atomic commit semantics,
but ``sqlite3.Connection.__exit__`` only commits or rolls back — it never closes
the handle. That leaked one connection (plus its WAL sidecars) per call, and the
long-running backend accumulated dozens of them.

``AutoClosingConnection`` closes the handle on context exit, so ``with``-blocks
release their file descriptors deterministically while explicit
``conn.close()`` call sites keep working unchanged.
"""

import sqlite3


class AutoClosingConnection(sqlite3.Connection):
    """``sqlite3.Connection`` that also closes its handle on ``__exit__``.

    Context-manager semantics match the stdlib: the transaction commits when the
    block succeeds and rolls back when it raises. The handle is closed in both
    cases, so ``with``-blocks never leak file descriptors.
    """

    def __exit__(self, exc_type, exc, tb) -> bool | None:
        """Commit or roll back the transaction, then always close the handle."""
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()
