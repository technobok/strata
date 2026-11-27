-- Delete done right (2026-11-27): a datamodule another one depends on cannot be
-- deleted from under it. Before this, deleting a parent cascaded its dependency
-- rows away, so the dependant's next build failed with "no dependency of that
-- name". The delete service refuses such a delete and names the dependants; this
-- RESTRICT is the database's own guard under it.
--
-- SQLite cannot change a foreign key in place, so the small dependency table is
-- rebuilt. No other table, index, view or trigger refers to it, so dropping the
-- old one cascades nothing.
CREATE TABLE dependency_new (
    id INTEGER PRIMARY KEY,
    datamodule_id INTEGER NOT NULL REFERENCES datamodule(id) ON DELETE CASCADE,
    depends_on_id INTEGER NOT NULL REFERENCES datamodule(id) ON DELETE RESTRICT,
    local_name TEXT NOT NULL,                -- ATTACH alias exposed to the build script
    UNIQUE (datamodule_id, local_name),
    CHECK (depends_on_id <> datamodule_id)
);

INSERT INTO dependency_new (id, datamodule_id, depends_on_id, local_name)
SELECT id, datamodule_id, depends_on_id, local_name FROM dependency;

DROP TABLE dependency;
ALTER TABLE dependency_new RENAME TO dependency;

-- A delete now removes the read-audit rows of what it deletes (user decision
-- 2026-11-27, reversing "an audit outlives what it names"). Rows left by earlier
-- deletes go now too: datamodule and report ids are reused (no AUTOINCREMENT),
-- so a new datamodule could otherwise show a deleted one's reads. A row naming no
-- datamodule or report (an unknown token) stays.
DELETE FROM read_log
WHERE (datamodule_id IS NOT NULL AND datamodule_id NOT IN (SELECT id FROM datamodule))
   OR (report_id IS NOT NULL AND report_id NOT IN (SELECT id FROM report));
