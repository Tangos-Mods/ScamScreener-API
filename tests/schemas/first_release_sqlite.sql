-- Schema of the first production release (4b1fc1b) on SQLite. Do not change it: tests upgrade it.

CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    last_login_at TEXT,
    failed_login_attempts INTEGER NOT NULL DEFAULT 0,
    lockout_until TEXT
);

CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    remote_addr TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    revoke_reason TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    original_file_name TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    case_count INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    duplicate_of_upload_id INTEGER,
    source_ip TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (duplicate_of_upload_id) REFERENCES uploads(id)
);

CREATE TABLE training_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    started_by_user_id INTEGER NOT NULL,
    upload_count INTEGER NOT NULL,
    case_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    command TEXT NOT NULL,
    bundle_path TEXT NOT NULL,
    output_log TEXT NOT NULL,
    FOREIGN KEY (started_by_user_id) REFERENCES users(id)
);

CREATE TABLE training_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by_user_id INTEGER NOT NULL,
    source_upload_id INTEGER,
    status TEXT NOT NULL DEFAULT 'submitted',
    label TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    tag_ids_json TEXT NOT NULL DEFAULT '[]',
    payload_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (created_by_user_id) REFERENCES users(id),
    FOREIGN KEY (source_upload_id) REFERENCES uploads(id)
);

CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    actor_user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id INTEGER,
    details TEXT NOT NULL DEFAULT '',
    source_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (actor_user_id) REFERENCES users(id)
);

CREATE TABLE password_reset_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    source_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE admin_mfa_challenges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    code_sha256 TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    source_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE rate_limit_hits (
    bucket_key TEXT NOT NULL,
    bucket_start INTEGER NOT NULL,
    count INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bucket_key, bucket_start)
);

CREATE UNIQUE INDEX idx_uploads_user_sha ON uploads(user_id, payload_sha256);

CREATE INDEX idx_uploads_created_at ON uploads(created_at);

CREATE INDEX idx_training_runs_created_at ON training_runs(created_at);

CREATE INDEX idx_training_cases_status ON training_cases(status);

CREATE INDEX idx_sessions_user ON sessions(user_id);

CREATE INDEX idx_sessions_expiry ON sessions(expires_at);

CREATE INDEX idx_uploads_source_ip ON uploads(source_ip);

CREATE INDEX idx_audit_logs_created_at ON audit_logs(created_at);

CREATE INDEX idx_audit_logs_actor ON audit_logs(actor_user_id);

CREATE INDEX idx_password_reset_user ON password_reset_tokens(user_id);

CREATE INDEX idx_password_reset_expires ON password_reset_tokens(expires_at);

CREATE INDEX idx_admin_mfa_user ON admin_mfa_challenges(user_id);

CREATE INDEX idx_admin_mfa_expires ON admin_mfa_challenges(expires_at);

CREATE INDEX idx_rate_limit_updated_at ON rate_limit_hits(updated_at);
