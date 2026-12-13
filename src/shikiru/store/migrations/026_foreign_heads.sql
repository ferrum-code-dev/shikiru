CREATE TABLE IF NOT EXISTS foreign_head_rounds (
    task_id TEXT PRIMARY KEY,
    pull_request_url TEXT NOT NULL,
    foreign_sha TEXT NOT NULL,
    previous_sha TEXT NOT NULL,
    stage TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT '',
    local_sha TEXT NOT NULL DEFAULT ''
);
