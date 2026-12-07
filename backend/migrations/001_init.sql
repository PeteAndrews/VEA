-- Study state, marking documents, and the interaction log.
-- The migration runner creates schema_migrations before this file runs.

CREATE TABLE IF NOT EXISTS participants (
    participant_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL,
    token_digest TEXT NOT NULL UNIQUE,
    condition TEXT NOT NULL,
    subject TEXT NOT NULL,
    experience TEXT NOT NULL,
    interface_labels JSONB,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS participant_questions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    participant_id TEXT NOT NULL REFERENCES participants(participant_id),
    assessment_id TEXT NOT NULL,
    artifact_version TEXT NOT NULL,
    question_order INTEGER NOT NULL,
    condition TEXT NOT NULL DEFAULT 'vea',
    UNIQUE (participant_id, assessment_id)
);

CREATE TABLE IF NOT EXISTS study_sessions (
    session_id TEXT PRIMARY KEY,
    participant_id TEXT NOT NULL REFERENCES participants(participant_id),
    created_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS marking_sessions (
    marking_session_id TEXT PRIMARY KEY,
    participant_id TEXT REFERENCES participants(participant_id),
    examiner_id TEXT NOT NULL,
    label TEXT,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS trials (
    trial_id TEXT PRIMARY KEY,
    participant_id TEXT NOT NULL REFERENCES participants(participant_id),
    assessment_id TEXT NOT NULL,
    artifact_version TEXT NOT NULL,
    response_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    response_order INTEGER NOT NULL,
    marking_session_id TEXT NOT NULL UNIQUE REFERENCES marking_sessions(marking_session_id),
    status TEXT NOT NULL DEFAULT 'open',
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (participant_id, assessment_id, response_id)
);

CREATE TABLE IF NOT EXISTS trial_submissions (
    trial_id TEXT PRIMARY KEY REFERENCES trials(trial_id),
    final_mark INTEGER NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS questionnaire_responses (
    participant_id TEXT NOT NULL REFERENCES participants(participant_id),
    questionnaire_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    version INTEGER NOT NULL,
    answers_json JSONB NOT NULL,
    context_json JSONB,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    submitted_at TIMESTAMPTZ,
    PRIMARY KEY (participant_id, questionnaire_key, scope)
);

CREATE TABLE IF NOT EXISTS walkthrough_completions (
    participant_id TEXT NOT NULL REFERENCES participants(participant_id),
    condition TEXT NOT NULL,
    marking_session_id TEXT NOT NULL,
    final_mark INTEGER NOT NULL,
    completed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (participant_id, condition)
);

CREATE TABLE IF NOT EXISTS judgements (
    marking_session_id TEXT NOT NULL REFERENCES marking_sessions(marking_session_id),
    response_id TEXT NOT NULL,
    assessment_id TEXT NOT NULL,
    state JSONB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (marking_session_id, response_id)
);

CREATE TABLE IF NOT EXISTS ai_interpretations (
    marking_session_id TEXT NOT NULL REFERENCES marking_sessions(marking_session_id),
    response_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (marking_session_id, response_id)
);

CREATE TABLE IF NOT EXISTS conversations (
    marking_session_id TEXT NOT NULL REFERENCES marking_sessions(marking_session_id),
    response_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (marking_session_id, response_id)
);

CREATE TABLE IF NOT EXISTS interaction_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    marking_session_id TEXT,
    participant_id TEXT,
    kind TEXT NOT NULL,
    endpoint TEXT,
    payload JSONB NOT NULL
);

CREATE INDEX IF NOT EXISTS interaction_events_session_created_idx
    ON interaction_events (marking_session_id, created_at);

-- vea_app is created on Azure and may not exist yet, so the grants are conditional.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vea_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO vea_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO vea_app;
    END IF;
END $$;
