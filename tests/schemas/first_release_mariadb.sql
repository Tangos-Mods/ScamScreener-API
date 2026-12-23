-- Schema of the first production release (4b1fc1b) on MariaDB. Do not change it: tests upgrade it.

CREATE TABLE `users` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `username` varchar(64) NOT NULL,
  `email` varchar(254) NOT NULL,
  `password_hash` varchar(255) NOT NULL,
  `is_admin` tinyint(4) NOT NULL DEFAULT 0,
  `last_login_at` varchar(40) DEFAULT NULL,
  `failed_login_attempts` int(11) NOT NULL DEFAULT 0,
  `lockout_until` varchar(40) DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `username` (`username`),
  UNIQUE KEY `email` (`email`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `sessions` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `token_sha256` char(64) NOT NULL,
  `expires_at` varchar(40) NOT NULL,
  `revoked_at` varchar(40) DEFAULT NULL,
  `remote_addr` varchar(80) NOT NULL DEFAULT '',
  `user_agent` varchar(300) NOT NULL DEFAULT '',
  `revoke_reason` varchar(100) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  UNIQUE KEY `token_sha256` (`token_sha256`),
  KEY `user_id` (`user_id`),
  CONSTRAINT `sessions_ibfk_1` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `uploads` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `original_file_name` varchar(255) NOT NULL,
  `stored_path` varchar(1024) NOT NULL,
  `payload_sha256` char(64) NOT NULL,
  `case_count` int(11) NOT NULL,
  `size_bytes` bigint(20) NOT NULL,
  `status` varchar(32) NOT NULL,
  `duplicate_of_upload_id` bigint(20) DEFAULT NULL,
  `source_ip` varchar(80) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_uploads_user_sha` (`user_id`,`payload_sha256`),
  KEY `duplicate_of_upload_id` (`duplicate_of_upload_id`),
  KEY `idx_uploads_created_at` (`created_at`),
  KEY `idx_uploads_source_ip` (`source_ip`),
  CONSTRAINT `uploads_ibfk_1` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`),
  CONSTRAINT `uploads_ibfk_2` FOREIGN KEY (`duplicate_of_upload_id`) REFERENCES `uploads` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `training_runs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `started_by_user_id` bigint(20) NOT NULL,
  `upload_count` int(11) NOT NULL,
  `case_count` int(11) NOT NULL,
  `status` varchar(32) NOT NULL,
  `command` text NOT NULL,
  `bundle_path` varchar(1024) NOT NULL,
  `output_log` longtext NOT NULL,
  PRIMARY KEY (`id`),
  KEY `started_by_user_id` (`started_by_user_id`),
  KEY `idx_training_runs_created_at` (`created_at`),
  CONSTRAINT `training_runs_ibfk_1` FOREIGN KEY (`started_by_user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `training_cases` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `case_id` varchar(128) NOT NULL,
  `created_at` varchar(40) NOT NULL,
  `updated_at` varchar(40) NOT NULL,
  `created_by_user_id` bigint(20) NOT NULL,
  `source_upload_id` bigint(20) DEFAULT NULL,
  `status` varchar(32) NOT NULL DEFAULT 'submitted',
  `label` varchar(128) NOT NULL DEFAULT '',
  `outcome` varchar(64) NOT NULL DEFAULT '',
  `tag_ids_json` longtext NOT NULL,
  `payload_json` longtext NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `case_id` (`case_id`),
  KEY `created_by_user_id` (`created_by_user_id`),
  KEY `source_upload_id` (`source_upload_id`),
  KEY `idx_training_cases_status` (`status`),
  CONSTRAINT `training_cases_ibfk_1` FOREIGN KEY (`created_by_user_id`) REFERENCES `users` (`id`),
  CONSTRAINT `training_cases_ibfk_2` FOREIGN KEY (`source_upload_id`) REFERENCES `uploads` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `audit_logs` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `actor_user_id` bigint(20) NOT NULL,
  `action` varchar(128) NOT NULL,
  `target_type` varchar(64) NOT NULL DEFAULT '',
  `target_id` bigint(20) DEFAULT NULL,
  `details` longtext NOT NULL,
  `source_ip` varchar(80) NOT NULL DEFAULT '',
  `user_agent` varchar(300) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  KEY `idx_audit_logs_created_at` (`created_at`),
  KEY `idx_audit_logs_actor` (`actor_user_id`),
  CONSTRAINT `audit_logs_ibfk_1` FOREIGN KEY (`actor_user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `password_reset_tokens` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `token_sha256` char(64) NOT NULL,
  `expires_at` varchar(40) NOT NULL,
  `consumed_at` varchar(40) DEFAULT NULL,
  `source_ip` varchar(80) NOT NULL DEFAULT '',
  `user_agent` varchar(300) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  UNIQUE KEY `token_sha256` (`token_sha256`),
  KEY `idx_password_reset_user` (`user_id`),
  KEY `idx_password_reset_expires` (`expires_at`),
  CONSTRAINT `password_reset_tokens_ibfk_1` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `admin_mfa_challenges` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `created_at` varchar(40) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `token_sha256` char(64) NOT NULL,
  `code_sha256` char(64) NOT NULL,
  `expires_at` varchar(40) NOT NULL,
  `consumed_at` varchar(40) DEFAULT NULL,
  `failed_attempts` int(11) NOT NULL DEFAULT 0,
  `source_ip` varchar(80) NOT NULL DEFAULT '',
  `user_agent` varchar(300) NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  UNIQUE KEY `token_sha256` (`token_sha256`),
  KEY `idx_admin_mfa_user` (`user_id`),
  KEY `idx_admin_mfa_expires` (`expires_at`),
  CONSTRAINT `admin_mfa_challenges_ibfk_1` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `rate_limit_hits` (
  `bucket_key` varchar(190) NOT NULL,
  `bucket_start` bigint(20) NOT NULL,
  `count` int(11) NOT NULL,
  `updated_at` varchar(40) NOT NULL,
  PRIMARY KEY (`bucket_key`,`bucket_start`),
  KEY `idx_rate_limit_updated_at` (`updated_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;
