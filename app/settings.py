from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_env: str = "development"
    lsp_enabled: bool = False
    lsp_signing_key: SecretStr | None = None
    lsp_ws_url: str = ""

    @model_validator(mode="after")
    def check_lsp(self):
        if self.lsp_enabled:
            from zoj_lsp_auth import validate_configuration
            validate_configuration(secret=self.lsp_signing_key.get_secret_value() if self.lsp_signing_key else "",
                origin=self.public_base_url, web_socket_url=self.lsp_ws_url, production=self.app_env == "production",
                other_secrets=[self.auth_token_secret, *(key.get_secret_value() for key in
                    (self.sso_client_secret, self.core_judge_token, self.core_judge_worker_secret, self.editor_bridge_secret,
                     self.editor_auth_bridge_secret, self.editor_mail_relay_secret,
                     self.core_admin_token) if key)])
        return self
    sso_api_url: str = ""
    sso_client_secret: SecretStr | None = None
    core_admin_token: SecretStr | None = None
    core_judge_api_url: str = ""
    core_judge_token: SecretStr | None = None
    core_judge_worker_secret: SecretStr | None = None
    core_judge_ca_file: str | None = None
    core_judge_window: int = Field(default=24, ge=1, le=128)
    core_judge_poll_seconds: float = Field(default=2, ge=0.5, le=15)

    @property
    def core_judge_enabled(self):
        return bool(self.core_judge_api_url and self.core_judge_token and self.core_judge_worker_secret)

    @model_validator(mode="after")
    def check_core_judge(self):
        if not (self.core_judge_api_url or self.core_judge_token or self.core_judge_worker_secret):
            return self
        if not self.core_judge_enabled:
            raise ValueError("Configure CORE_JUDGE_API_URL, CORE_JUDGE_TOKEN and CORE_JUDGE_WORKER_SECRET together")
        target = urlsplit(self.core_judge_api_url)
        if (target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password
                or target.query or target.fragment or target.path.rstrip("/") != "/api"
                or (self.app_env == "production" and target.scheme != "https")):
            raise ValueError("Use a fixed Core Judge URL ending in /api and HTTPS in production")
        credentials = {self.core_judge_token.get_secret_value(), self.core_judge_worker_secret.get_secret_value()}
        if len(credentials) != 2 or any(len(secret) < 32 for secret in credentials):
            raise ValueError("Use distinct Core Judge credentials of at least 32 characters")
        return self

    editor_bridge_secret: SecretStr | None = None
    editor_api_url: str = ""
    editor_ca_file: str | None = None
    editor_mail_relay_secret: SecretStr | None = None
    editor_auth_bridge_secret: SecretStr | None = None
    sso_cookie_domain: str | None = None
    release_color: str = "local"
    release_version: str | None = None
    public_base_url: str = "http://localhost:5173"
    frontend_html_path: str = "/frontend/index.html"
    google_site_verification: str | None = None
    naver_site_verification: str | None = None
    cors_allow_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    cors_allow_origin_regex: str | None = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
    contest_reminder_origins: str = (
        "https://zoj.kr,https://www.zoj.kr,https://contest.zoj.kr,"
        "https://editor.zoj.kr,https://problems.zoj.kr,https://admin.zoj.kr"
    )
    database_url: str = "sqlite:////private/tmp/zerone_online_judge_demo_v5.db"
    database_pool_size: int = 6
    database_max_overflow: int = 0
    database_pool_timeout_seconds: float = 5.0
    database_statement_timeout_ms: int = Field(default=0, ge=0, le=600_000)
    database_lock_timeout_ms: int = Field(default=0, ge=0, le=600_000)
    redis_url: str | None = None
    scoreboard_cache_ttl_seconds: int = 2
    result_cache_max_entry_bytes: int = Field(default=16 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    session_touch_interval_seconds: int = Field(default=30, ge=0, le=300)
    api_max_inflight_requests: int = Field(default=64, ge=1)
    api_max_wait_requests: int = Field(default=128, ge=1)
    api_max_session_streams: int = Field(default=2048, ge=1)
    api_max_account_requests: int = Field(default=8, ge=1)
    api_server_timing: bool = False
    api_threadpool_tokens: int = Field(default=12, ge=1)
    access_stats_cache_ttl_seconds: int = 5
    access_log_retention_days: int = 365
    audit_log_retention_days: int = 365
    judge_log_retention_days: int = 90
    log_cleanup_batch_size: int = 1000
    notification_grace_hours: float = Field(default=12, ge=0)
    notification_cleanup_batch_size: int = 1000
    notification_cleanup_interval_seconds: float = Field(default=60, ge=1)
    enable_demo_seed: bool = False
    allow_empty_otp: bool = False
    bootstrap_service_master_email: str | None = None
    bootstrap_service_master_name: str = "Service Master"
    auth_token_secret: str = "dev-auth-token-secret-change-me"
    auth_token_issuer: str = "zerone-online-judge"
    staff_access_token_ttl_seconds: int = 900
    staff_refresh_token_ttl_seconds: int = 60 * 60 * 24 * 14
    participant_access_token_ttl_seconds: int = 60 * 60 * 6
    otp_ttl_seconds: int = 300
    otp_request_cooldown_seconds: int = 10
    object_storage_backend: str = "local"
    object_storage_endpoint: str = "localhost:9000"
    object_storage_bucket: str = "zerone"
    object_storage_access_key: str = "change-me"
    object_storage_secret_key: str = "change-me"
    object_storage_secure: bool = False
    object_storage_presign_ttl_seconds: int = 900
    local_object_storage_root: str = "/private/tmp/zerone_object_storage"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-5.4"
    verification_ai_enabled: bool = True
    verification_ai_max_input_chars: int = 400_000
    verification_ai_file_max_bytes: int = 64 * 1024
    verification_ai_max_output_tokens: int = 16_000
    verification_ai_timeout_seconds: int = 180
    verification_ai_daily_limit: int = 50
    verification_ai_poll_seconds: float = 3.0
    verification_ai_concurrency: int = 3
    verification_agent_enabled: bool = True
    verification_agent_model: str = "gpt-6-luna"
    verification_agent_max_cost_usd: float = 1.00
    verification_agent_max_calls: int = 48
    verification_agent_max_tools: int = 96
    verification_agent_max_runs: int = 16
    verification_agent_max_playground_runs: int = 24
    verification_agent_timeout_seconds: int = 1800
    verification_playground_url: str | None = None
    verification_playground_token: SecretStr | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str | None = None
    smtp_use_tls: bool = True
    smtp_timeout_seconds: int = 20
    mail_delivery_provider: str = "smtp"
    resend_api_key: str | None = None
    resend_from_email: str | None = None
    resend_api_url: str = "https://api.resend.com"
    mail_worker_poll_interval_seconds: float = 2.0
    mail_worker_batch_size: int = 20
    notice_worker_poll_interval_seconds: float = 2.0
    bundle_worker_poll_interval_seconds: float = 1.0
    bundle_worker_batch_size: int = 8
    bundle_worker_max_attempts: int = 5
    package_build_timeout_seconds: float = 3.0
    package_operation_root: str = "/tmp/zoj-package-operations"
    judge_claim_poll_interval_seconds: float = 0.5
    judge_claim_max_wait_seconds: float = 25.0
    judge_claim_max_batch_size: int = 100
    judge_claim_inline_testcase_max_bytes: int = 2 * 1024 * 1024
    judge_lease_timeout_seconds: int = 120
    judge_node_active_window_seconds: int = 30
    judge_node_prune_after_hours: int = 24
    feature_submission_runtime_metrics: bool = True
    feature_public_scoreboard_penalty: bool = True
    feature_emergency_notice_auto: bool = True
    feature_usage_analytics: bool = True

    @property
    def contest_reminder_allowed_origins(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            origin.strip().rstrip("/") for origin in self.contest_reminder_origins.split(",")
            if origin.strip()
        ))

    @model_validator(mode="after")
    def check_contest_reminder_origins(self):
        schemes = {"https"} if self.app_env == "production" else {"http", "https"}
        for origin in self.contest_reminder_allowed_origins:
            target = urlsplit(origin)
            if (
                target.scheme not in schemes or not target.hostname or target.username is not None
                or target.password is not None or target.path or target.query or target.fragment
                or "*" in origin or target.hostname == "sso.zoj.kr"
                or origin != f"{target.scheme}://{target.netloc}" or any(character.isspace() for character in origin)
            ):
                raise ValueError("Configure explicit ZOJ service origins for contest reminders")
        return self


settings = Settings()
