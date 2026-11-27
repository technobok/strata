-- Full-text search on the Datamodules page (user decision 19, 2026-11-27): a
-- datamodule's path, description, tags and build script, and each of its reports'
-- name, description and SQL. FTS5 'trigram' matches any substring of 3 or more
-- characters, ignoring case ("item" finds "BadItemAdm" and "[Item]").
--
-- It replaces datamodule_fts (porter words over path, description and tags), which
-- nothing ever filled or read.
DROP TABLE IF EXISTS datamodule_fts;

-- One row per datamodule, rowid = datamodule.id.
CREATE VIRTUAL TABLE datamodule_search USING fts5(
    path, description, tags, script, reports,
    tokenize = 'trigram'
);

-- What the index holds for each datamodule.
CREATE VIEW datamodule_search_source AS
SELECT d.id,
       d.path,
       d.description,
       COALESCE((SELECT group_concat(t.name, ' ')
                 FROM datamodule_tag dt JOIN tag t ON t.id = dt.tag_id
                 WHERE dt.datamodule_id = d.id), '') AS tags,
       d.build_script AS script,
       COALESCE((SELECT group_concat(r.name || char(10) || r.description || char(10) || r.body_sql,
                                     char(10) || char(10))
                 FROM report r WHERE r.datamodule_id = d.id), '') AS reports
FROM datamodule d;

INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
SELECT id, path, description, tags, script, reports FROM datamodule_search_source;

-- Kept fresh by triggers, so no code path can forget it (a foreign key's cascade
-- fires them too). Each one rewrites the rows of the datamodules it touches; a
-- datamodule that is gone gets no row back (the view has none for it).
CREATE TRIGGER datamodule_search_dm_insert AFTER INSERT ON datamodule BEGIN
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = NEW.id;
END;

CREATE TRIGGER datamodule_search_dm_update
AFTER UPDATE OF path, description, build_script ON datamodule BEGIN
    DELETE FROM datamodule_search WHERE rowid = NEW.id;
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = NEW.id;
END;

CREATE TRIGGER datamodule_search_dm_delete AFTER DELETE ON datamodule BEGIN
    DELETE FROM datamodule_search WHERE rowid = OLD.id;
END;

CREATE TRIGGER datamodule_search_report_insert AFTER INSERT ON report BEGIN
    DELETE FROM datamodule_search WHERE rowid = NEW.datamodule_id;
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = NEW.datamodule_id;
END;

CREATE TRIGGER datamodule_search_report_update
AFTER UPDATE OF name, description, body_sql ON report BEGIN
    DELETE FROM datamodule_search WHERE rowid = NEW.datamodule_id;
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = NEW.datamodule_id;
END;

CREATE TRIGGER datamodule_search_report_delete AFTER DELETE ON report BEGIN
    DELETE FROM datamodule_search WHERE rowid = OLD.datamodule_id;
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = OLD.datamodule_id;
END;

CREATE TRIGGER datamodule_search_tag_link AFTER INSERT ON datamodule_tag BEGIN
    DELETE FROM datamodule_search WHERE rowid = NEW.datamodule_id;
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = NEW.datamodule_id;
END;

CREATE TRIGGER datamodule_search_tag_unlink AFTER DELETE ON datamodule_tag BEGIN
    DELETE FROM datamodule_search WHERE rowid = OLD.datamodule_id;
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source WHERE id = OLD.datamodule_id;
END;

CREATE TRIGGER datamodule_search_tag_rename AFTER UPDATE OF name ON tag BEGIN
    DELETE FROM datamodule_search
    WHERE rowid IN (SELECT datamodule_id FROM datamodule_tag WHERE tag_id = NEW.id);
    INSERT INTO datamodule_search (rowid, path, description, tags, script, reports)
    SELECT id, path, description, tags, script, reports
    FROM datamodule_search_source
    WHERE id IN (SELECT datamodule_id FROM datamodule_tag WHERE tag_id = NEW.id);
END;
