CREATE TABLE IF NOT EXISTS runnerless_reruns (
    head_sha TEXT PRIMARY KEY,
    runs TEXT NOT NULL,
    checks TEXT NOT NULL
);
