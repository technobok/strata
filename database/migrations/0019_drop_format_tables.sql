-- The format_view / format_column tables (the baseline's "Phase 7 view builder") were
-- never used: a report's formatting is one JSON document in report.presentation since
-- 0015. Nothing reads or writes them (S10 cleanup, 2026-12-07).
DROP INDEX IF EXISTS idx_format_column_report;
DROP TABLE IF EXISTS format_column;
DROP TABLE IF EXISTS format_view;
