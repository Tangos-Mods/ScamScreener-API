from __future__ import annotations

from pathlib import Path

from ..infra import db as sqlite3
from .storage_migrations import (
    _migrate_client_identity_tables,
    _migrate_admin_mfa_challenge_columns,
    _migrate_audit_log_columns,
    _migrate_content_scrub_rule_tables,
    _migrate_external_auth_tables,
    _migrate_mfa_tables,
    _migrate_password_reset_token_columns,
    _migrate_training_case_identity_columns,
    _migrate_training_case_tombstone_columns,
    _migrate_training_cases_payload_json,
    _migrate_uploads_security_columns,
    _migrate_users_security_columns,
)


def _init_database_mariadb(database_path: Path | str) -> None:
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                username VARCHAR(64) NOT NULL UNIQUE,
                email VARCHAR(254) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL,
                is_admin TINYINT NOT NULL DEFAULT 0,
                mfa_enabled TINYINT NOT NULL DEFAULT 0,
                last_login_at VARCHAR(40),
                failed_login_attempts INT NOT NULL DEFAULT 0,
                lockout_until VARCHAR(40)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                token_sha256 CHAR(64) NOT NULL UNIQUE,
                expires_at VARCHAR(40) NOT NULL,
                revoked_at VARCHAR(40),
                remote_addr VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                revoke_reason VARCHAR(100) NOT NULL DEFAULT '',
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS client_identities (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                normalized_client_id VARCHAR(128) NOT NULL UNIQUE,
                linked_user_id BIGINT NULL,
                linked_at VARCHAR(40),
                last_seen_at VARCHAR(40) NOT NULL,
                FOREIGN KEY (linked_user_id) REFERENCES users(id),
                KEY idx_client_identities_linked_user (linked_user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS external_auth_states (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                provider VARCHAR(32) NOT NULL,
                state_sha256 CHAR(64) NOT NULL UNIQUE,
                code_verifier VARCHAR(255) NOT NULL,
                nonce VARCHAR(255) NOT NULL,
                redirect_path VARCHAR(1024) NOT NULL DEFAULT '/dashboard',
                expires_at VARCHAR(40) NOT NULL,
                consumed_at VARCHAR(40),
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                KEY idx_external_auth_states_provider (provider),
                KEY idx_external_auth_states_expires (expires_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS external_identities (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                provider VARCHAR(32) NOT NULL,
                issuer VARCHAR(255) NOT NULL,
                subject VARCHAR(255) NOT NULL,
                email VARCHAR(254) NOT NULL DEFAULT '',
                username VARCHAR(64) NOT NULL DEFAULT '',
                last_login_at VARCHAR(40),
                FOREIGN KEY (user_id) REFERENCES users(id),
                UNIQUE KEY idx_external_identities_provider_subject (provider, issuer, subject),
                KEY idx_external_identities_user (user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS uploads (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NULL,
                client_identity_id BIGINT NULL,
                original_file_name VARCHAR(255) NOT NULL,
                stored_path VARCHAR(1024) NOT NULL,
                payload_sha256 CHAR(64) NOT NULL,
                case_count INT NOT NULL,
                size_bytes BIGINT NOT NULL,
                status VARCHAR(32) NOT NULL,
                duplicate_of_upload_id BIGINT,
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                FOREIGN KEY (user_id) REFERENCES users(id),
                FOREIGN KEY (client_identity_id) REFERENCES client_identities(id),
                FOREIGN KEY (duplicate_of_upload_id) REFERENCES uploads(id),
                UNIQUE KEY idx_uploads_user_sha (user_id, payload_sha256),
                UNIQUE KEY idx_uploads_client_identity_sha (client_identity_id, payload_sha256),
                KEY idx_uploads_created_at (created_at),
                KEY idx_uploads_source_ip (source_ip)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS training_runs (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                started_by_user_id BIGINT NOT NULL,
                upload_count INT NOT NULL,
                case_count INT NOT NULL,
                status VARCHAR(32) NOT NULL,
                command TEXT NOT NULL,
                bundle_path VARCHAR(1024) NOT NULL,
                output_log LONGTEXT NOT NULL,
                FOREIGN KEY (started_by_user_id) REFERENCES users(id),
                KEY idx_training_runs_created_at (created_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS training_cases (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                case_id VARCHAR(128) NOT NULL UNIQUE,
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                created_by_user_id BIGINT NULL,
                created_by_client_identity_id BIGINT NULL,
                source_upload_id BIGINT,
                status VARCHAR(32) NOT NULL DEFAULT 'submitted',
                label VARCHAR(128) NOT NULL DEFAULT '',
                outcome VARCHAR(64) NOT NULL DEFAULT '',
                tag_ids_json LONGTEXT NOT NULL,
                payload_json LONGTEXT NOT NULL,
                content_deleted_at VARCHAR(40) NULL,
                FOREIGN KEY (created_by_user_id) REFERENCES users(id),
                FOREIGN KEY (created_by_client_identity_id) REFERENCES client_identities(id),
                FOREIGN KEY (source_upload_id) REFERENCES uploads(id),
                KEY idx_training_cases_status (status),
                KEY idx_training_cases_created_by_client_identity (created_by_client_identity_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS upload_cases (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                upload_id BIGINT NOT NULL,
                case_id VARCHAR(128) NOT NULL,
                label VARCHAR(128) NOT NULL DEFAULT '',
                outcome VARCHAR(64) NOT NULL DEFAULT '',
                tag_ids_json LONGTEXT NOT NULL,
                payload_json LONGTEXT NOT NULL,
                FOREIGN KEY (upload_id) REFERENCES uploads(id),
                UNIQUE KEY idx_upload_cases_upload_case (upload_id, case_id),
                KEY idx_upload_cases_case_id (case_id)
            )
            """
        )
        # ON DELETE CASCADE lets releases that do not know this table keep deleting uploads after a rollback.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS upload_quarantine_files (
                upload_id BIGINT NOT NULL,
                payload_sha256 CHAR(64) NOT NULL,
                created_at VARCHAR(40) NOT NULL,
                case_count INT NOT NULL,
                size_bytes BIGINT NOT NULL,
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                PRIMARY KEY (upload_id, payload_sha256),
                FOREIGN KEY (upload_id) REFERENCES uploads(id) ON DELETE CASCADE,
                KEY idx_upload_quarantine_files_sha (payload_sha256),
                KEY idx_upload_quarantine_files_created_at (created_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                actor_user_id BIGINT NULL,
                action VARCHAR(128) NOT NULL,
                target_type VARCHAR(64) NOT NULL DEFAULT '',
                target_id BIGINT,
                details LONGTEXT NOT NULL,
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                FOREIGN KEY (actor_user_id) REFERENCES users(id),
                KEY idx_audit_logs_created_at (created_at),
                KEY idx_audit_logs_actor (actor_user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                token_sha256 CHAR(64) NOT NULL UNIQUE,
                expires_at VARCHAR(40) NOT NULL,
                consumed_at VARCHAR(40),
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_password_reset_user (user_id),
                KEY idx_password_reset_expires (expires_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_mfa_challenges (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                token_sha256 CHAR(64) NOT NULL UNIQUE,
                code_sha256 CHAR(64) NOT NULL,
                expires_at VARCHAR(40) NOT NULL,
                consumed_at VARCHAR(40),
                failed_attempts INT NOT NULL DEFAULT 0,
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_admin_mfa_user (user_id),
                KEY idx_admin_mfa_expires (expires_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_flow_tokens (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                flow_type VARCHAR(64) NOT NULL,
                token_sha256 CHAR(64) NOT NULL UNIQUE,
                payload_json LONGTEXT NOT NULL,
                expires_at VARCHAR(40) NOT NULL,
                consumed_at VARCHAR(40),
                failed_attempts INT NOT NULL DEFAULT 0,
                source_ip VARCHAR(80) NOT NULL DEFAULT '',
                user_agent VARCHAR(300) NOT NULL DEFAULT '',
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_auth_flow_tokens_user (user_id),
                KEY idx_auth_flow_tokens_expires (expires_at),
                KEY idx_auth_flow_tokens_flow_type (flow_type)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS user_totp_factors (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                label VARCHAR(80) NOT NULL,
                encrypted_secret LONGTEXT NOT NULL,
                verified_at VARCHAR(40),
                last_used_at VARCHAR(40),
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_user_totp_factors_user (user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS user_passkeys (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                label VARCHAR(80) NOT NULL,
                credential_id VARCHAR(255) NOT NULL UNIQUE,
                public_key LONGTEXT NOT NULL,
                sign_count BIGINT NOT NULL DEFAULT 0,
                aaguid VARCHAR(64) NOT NULL DEFAULT '',
                credential_device_type VARCHAR(64) NOT NULL DEFAULT '',
                backed_up TINYINT NOT NULL DEFAULT 0,
                last_used_at VARCHAR(40),
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_user_passkeys_user (user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS user_backup_codes (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                code_sha256 CHAR(64) NOT NULL,
                consumed_at VARCHAR(40),
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_user_backup_codes_user (user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS rate_limit_hits (
                bucket_key VARCHAR(190) NOT NULL,
                bucket_start BIGINT NOT NULL,
                count INT NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                PRIMARY KEY (bucket_key, bucket_start),
                KEY idx_rate_limit_updated_at (updated_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS data_export_requests (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                user_id BIGINT NOT NULL,
                requested_email VARCHAR(254) NOT NULL,
                status VARCHAR(32) NOT NULL,
                requested_from_ip VARCHAR(80) NOT NULL DEFAULT '',
                request_user_agent VARCHAR(300) NOT NULL DEFAULT '',
                completed_at VARCHAR(40),
                failed_at VARCHAR(40),
                delivery_error VARCHAR(300) NOT NULL DEFAULT '',
                archive_sha256 CHAR(64) NOT NULL DEFAULT '',
                size_bytes BIGINT NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(id),
                KEY idx_data_export_requests_user (user_id),
                KEY idx_data_export_requests_status (status),
                KEY idx_data_export_requests_created_at (created_at)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS access_policies (
                policy_key VARCHAR(64) PRIMARY KEY,
                policy_value VARCHAR(16) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                updated_by_user_id BIGINT NULL,
                FOREIGN KEY (updated_by_user_id) REFERENCES users(id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS content_scrub_rules (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                created_by_user_id BIGINT NOT NULL,
                match_mode VARCHAR(16) NOT NULL,
                pattern_text VARCHAR(256) NOT NULL,
                use_regex TINYINT NOT NULL DEFAULT 0,
                match_count BIGINT NOT NULL DEFAULT 0,
                is_enabled TINYINT NOT NULL DEFAULT 1,
                FOREIGN KEY (created_by_user_id) REFERENCES users(id),
                UNIQUE KEY idx_content_scrub_rules_signature (match_mode, pattern_text, use_regex, is_enabled),
                KEY idx_content_scrub_rules_created_by_user (created_by_user_id)
            )
            """
        )
        _migrate_client_identity_tables(connection)
        _migrate_external_auth_tables(connection)
        _migrate_content_scrub_rule_tables(connection)
        _migrate_users_security_columns(connection)
        _migrate_uploads_security_columns(connection)
        _migrate_audit_log_columns(connection)
        _migrate_password_reset_token_columns(connection)
        _migrate_admin_mfa_challenge_columns(connection)
        _migrate_mfa_tables(connection)
        _migrate_training_cases_payload_json(connection)
        _migrate_training_case_tombstone_columns(connection)
        _migrate_training_case_identity_columns(connection)
        connection.commit()

