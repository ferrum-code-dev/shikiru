CREATE TABLE IF NOT EXISTS pull_request_heads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    pull_request_url TEXT NOT NULL,
    sha TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pull_request_heads_by_pull_request ON pull_request_heads (task_id, pull_request_url, id);
INSERT INTO pull_request_heads (task_id, pull_request_url, sha)
SELECT r.task_id, r.pull_request_url, COALESCE(o.observed_sha, r.published_sha)
FROM feedback_rounds r
LEFT JOIN feedback_round_observations o ON o.round_id = r.id
WHERE COALESCE(o.observed_sha, r.published_sha) IS NOT NULL
AND NOT EXISTS (SELECT 1 FROM pull_request_heads)
ORDER BY r.id;
DROP TABLE IF EXISTS feedback_round_observations;
