ALTER TABLE tasks ADD COLUMN jira_id TEXT;
ALTER TABLE tasks ADD COLUMN reserved_branch TEXT;
ALTER TABLE tasks ADD COLUMN branch_template TEXT;
ALTER TABLE tasks ADD COLUMN branch_owned INTEGER NOT NULL DEFAULT 0;

UPDATE tasks
SET reserved_branch = json_extract(repo, '$.branch'), branch_owned = 1
WHERE repo IS NOT NULL;
