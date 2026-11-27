-- Saved views (user decisions 3-5, 2026-11-27): each person's own view of a report,
-- kept on the server. One row per person per report, deleted with the report.
--
-- state_json = {"query": [[key, value], ...], "columns": {"order": [...],
-- "show": [...], "hide": [...]}}: the live page's arguments, filters, search, sort
-- and show (never page, version, format or key), and only where the column layout
-- differs from the report's (an order, Optional columns shown, Always ones hidden).
CREATE TABLE report_view (
    report_id INTEGER NOT NULL REFERENCES report(id) ON DELETE CASCADE,
    username TEXT NOT NULL,           -- lowercase, as access matches people
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (report_id, username)
);
