ALTER TABLE tasks ADD COLUMN implementer_level TEXT;
ALTER TABLE tasks ADD COLUMN implementer_excluded_rungs TEXT NOT NULL DEFAULT '[]';
