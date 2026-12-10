"""Параметры приложения и их проверка при запуске."""

from typing import Annotated, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class VKBotSettings(BaseSettings):
    """Настройки сообщества, очереди и политик VK-бота."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    vk_group_token: str
    vk_group_id: str
    vk_proxy_url: str | None = None

    anti_spam_time: int

    domofomka_api_host: str
    domofomka_api_port: int
    search_api_version: Literal["v1", "v2"] = "v2"
    search_max_query_length: int = Field(default=500, ge=20, le=2000)

    queue_database_url: str
    queue_workers: int = 2
    incident_muted_peers: frozenset[Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]] = Field(
        default_factory=frozenset, max_length=10000
    )
    queue_max_pending_messages_per_peer: int = Field(default=3, ge=1, le=100)
    outbox_peer_min_interval_seconds: float = Field(default=2, gt=0)
    message_rate_interval_seconds: float = Field(default=5, ge=0, le=60)
    message_rate_burst: int = Field(default=2, ge=1, le=10)
    message_rate_sustained_interval_seconds: float = Field(default=60, ge=0, le=300)
    message_hint_interval_seconds: float = Field(default=15, ge=0, le=300)
    vk_negative_membership_ttl_seconds: float = Field(default=20, ge=0, le=120)
    reply_poll_attachment: str = Field(default="", pattern=r"^(?:wall-[1-9]\d*_[1-9]\d*)?$")
    reply_poll_text: str = Field(default="пройди, пожалуйста, опроc 💜", min_length=1, max_length=160)
    reply_poll_until_epoch: int = Field(default=0, ge=0)
    reply_poll_excluded_peer_id: int = Field(default=0, ge=0, le=2**63 - 1)
    geo_retry_delay_seconds: float = Field(default=60, gt=0)
    geo_retry_max_age_seconds: float = Field(default=1800, gt=0)
    queue_retention_days: int = Field(default=180, ge=1)
    queue_context_retention_days: int = Field(default=90, ge=1)
    queue_maintenance_interval_seconds: float = Field(default=300, gt=0)
    queue_maintenance_batch: int = Field(default=500, ge=1, le=10000)
    queue_disk_free_min_bytes: int = Field(default=268435456, gt=0)
    queue_database_warn_bytes: int = Field(default=134217728, gt=0)
    queue_oldest_pending_warn_seconds: float = Field(default=120, gt=0)
    queue_overload_wait_seconds: float = Field(default=5, ge=0)
    queue_poll_seconds: float = 1
    queue_lease_seconds: int = 120
    queue_retry_base_seconds: float = 5
    queue_retry_max_seconds: float = 300
    callback_notice_interval_seconds: float = 10
    callback_ack_interval_seconds: float = 1
    vk_min_interval_seconds: float = 0.4
    recovery_interval_seconds: float = 300
    recovery_request_interval_seconds: float = Field(default=2, ge=0, le=60)
    recovery_overlap_seconds: int = 900
    recovery_bootstrap_seconds: int = Field(default=86400, ge=0)
    recovery_not_before_epoch: int = Field(default=0, ge=0)
    app_environment: str = "production"
    expected_vk_group_id: str
    dev_faults_enabled: bool = False

    queue_guard_interval_seconds: float = Field(default=2, gt=0)
    queue_heartbeat_min_seconds: float = Field(default=1, gt=0)
    vk_error_pause_seconds: float = Field(default=30, gt=0)


settings = VKBotSettings()
