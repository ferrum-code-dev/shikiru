CREATE TABLE check_repair_rounds_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    pull_request_url TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    failures TEXT NOT NULL,
    stage TEXT NOT NULL,
    verified_sha TEXT,
    published_sha TEXT
);
INSERT INTO check_repair_rounds_new SELECT * FROM check_repair_rounds;
CREATE TABLE check_feedback_rounds_new (
    check_round_id INTEGER PRIMARY KEY REFERENCES check_repair_rounds_new(id),
    feedback_round_id INTEGER NOT NULL UNIQUE REFERENCES feedback_rounds(id)
);
INSERT INTO check_feedback_rounds_new SELECT * FROM check_feedback_rounds;
DROP TABLE check_feedback_rounds;
DROP TABLE check_repair_rounds;
ALTER TABLE check_repair_rounds_new RENAME TO check_repair_rounds;
ALTER TABLE check_feedback_rounds_new RENAME TO check_feedback_rounds;
CREATE INDEX check_repair_rounds_task ON check_repair_rounds (task_id, pull_request_url);
