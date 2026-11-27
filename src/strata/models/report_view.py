"""A person's saved view of a report (migration 0018): see services/views.py."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from strata.db import get_db, transaction


@dataclass
class ReportView:
    report_id: int
    username: str
    state: dict[str, Any]
    updated_at: str

    @staticmethod
    def get(report_id: int, username: str) -> ReportView | None:
        row = (
            get_db()
            .execute(
                "SELECT state_json, updated_at FROM report_view "
                "WHERE report_id = ? AND username = ?",
                (report_id, username.lower()),
            )
            .fetchone()
        )
        if row is None:
            return None
        return ReportView(report_id, username.lower(), json.loads(str(row[0])), str(row[1]))

    @staticmethod
    def put(report_id: int, username: str, state: dict[str, Any]) -> None:
        with transaction() as cur:
            cur.execute(
                "INSERT INTO report_view (report_id, username, state_json, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (report_id, username) "
                "DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at",
                (report_id, username.lower(), json.dumps(state), datetime.now(UTC).isoformat()),
            )

    @staticmethod
    def delete(report_id: int, username: str) -> None:
        with transaction() as cur:
            cur.execute(
                "DELETE FROM report_view WHERE report_id = ? AND username = ?",
                (report_id, username.lower()),
            )
