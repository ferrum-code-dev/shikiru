CREATE TABLE IF NOT EXISTS feedback_round_observations (
    round_id INTEGER PRIMARY KEY REFERENCES feedback_rounds(id),
    observed_sha TEXT NOT NULL
);
