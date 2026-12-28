"""Local counters only. Never store a request, response, URL, or error string."""

import sqlite3
from contextlib import closing

from .errors import SearchError


def record(config, operation, attempts):
    path = config.directory / "stats.sqlite3"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS totals (
                    provider TEXT, operation TEXT, calls INTEGER, successes INTEGER,
                    elapsed_ms INTEGER, returned INTEGER, available INTEGER,
                    PRIMARY KEY (provider, operation)
                )
            """)
            db.executemany(
                """
                INSERT INTO totals VALUES (?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(provider, operation) DO UPDATE SET
                    calls=calls+1, successes=successes+excluded.successes,
                    elapsed_ms=elapsed_ms+excluded.elapsed_ms,
                    returned=returned+excluded.returned, available=available+excluded.available
                """,
                [
                    (
                        a["provider"],
                        operation,
                        a["ok"],
                        a["elapsed_ms"],
                        a.get("returned", 0),
                        a.get("available_results", 0),
                    )
                    for a in attempts
                ],
            )
    except (OSError, sqlite3.Error):
        return False
    return True


def summary(config):
    path = config.directory / "stats.sqlite3"
    rows = []
    try:
        if path.exists():
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                rows = [
                    dict(row)
                    for row in db.execute("""
                    SELECT provider, operation, calls, successes,
                           ROUND(100.0*successes/calls, 1) AS success_pct,
                           ROUND(1.0*elapsed_ms/calls, 1) AS avg_ms,
                           returned, available AS available_results
                    FROM totals ORDER BY operation, provider
                """)
                ]
    except (OSError, sqlite3.Error):
        raise SearchError("stats_unavailable", "无法读取本机统计") from None
    return {"schema_version": 1, "ok": True, "operation": "stats", "totals": rows}
