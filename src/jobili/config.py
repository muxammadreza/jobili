from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from jobili.config_sources import JobiliFileSecretSettingsSource

_PROJECT_ROOT: Final = Path(__file__).resolve().parents[2]

_PRODUCTION_SECRET_PLACEHOLDERS: Final = frozenset(
    {
        "change-me",
        "dev-insecure-fallback-secret-do-not-use",
    }
)
PROVIDER_IDS: Final[tuple[str, str, str]] = ("eluta", "jobbank", "workbc")


@dataclass(slots=True)
class RuntimeConfigurationError(ValueError):
    setting_name: str
    requirement: str

    def __str__(self) -> str:
        return f"{self.setting_name} {self.requirement}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_PROJECT_ROOT / ".env", _PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    jobili_env: str = "development"
    jobili_job_id_secret: str = ""
    jobili_log_level: str = "INFO"
    jobili_log_format: str = "text"
    jobili_log_tracebacks: bool = False
    jobili_fastmcp_log_payloads: bool = False
    jobili_dev_fail_loud: bool | None = None
    jobili_secrets_dir: str = "/run/secrets"

    # Local persistence
    jobili_data_path: Path = Path(".data/jobili.json")

    # BrowserOxide browser automation
    jobili_browser_oxide_profile_file: str | None = None
    jobili_browser_oxide_max_iterations: int = 5
    jobili_browser_oxide_connect_timeout_ms: int = Field(default=3000, ge=250, le=10000)
    jobili_browser_oxide_challenge_poll_ms: int = Field(default=12000, ge=0, le=90000)
    jobili_browser_oxide_concurrency: int = Field(
        default=16,
        ge=1,
        description="Maximum number of independent cold native BrowserOxide navigations in flight.",
    )
    jobili_browser_oxide_route_concurrency: int = Field(
        default=32,
        ge=1,
        le=256,
        description="Maximum concurrent route-affine native BrowserOxide operations.",
    )
    jobili_browser_oxide_warm_route_limit: int = Field(
        default=32,
        ge=1,
        le=256,
        description="Maximum number of retained route-affine BrowserOxide warm sessions.",
    )
    jobili_browser_oxide_route_connect_timeout_seconds: float = Field(
        default=2.0,
        gt=0,
        le=10.0,
        description=("Native TCP/proxy CONNECT timeout for already-admitted route-affine BrowserOxide sessions."),
    )
    jobili_browser_oxide_route_request_timeout_seconds: float = Field(
        default=25.0,
        gt=0,
        lt=30.0,
        description=(
            "Whole-request native deadline (connect, TLS, every redirect hop, headers and body) for one "
            "route-session fetch or redirect resolution. A route qualification probe makes two such calls, "
            "so two must fit in its 60 s deadline; this also stops a stalled proxy pinning a route "
            "session or its pool lease."
        ),
    )
    jobili_browser_oxide_raise_on_challenge: bool = True
    jobili_browser_oxide_retry_on_incomplete: bool = False
    jobili_browser_oxide_retry_initial_seconds: float = 0.75
    jobili_browser_oxide_retry_max_seconds: float = 20.0
    jobili_browser_attempt_budget_seconds: float = Field(default=4.0, gt=0)
    # Cold admission budget of the Eluta full-detail probe (slot wait included). A cold render
    # through Tor or a public proxy takes 5-15 s; at the general 4 s budget nearly every Tor and
    # public candidate came back "inconclusive" and was re-probed pass after pass, so the fleet
    # never gained fresh exits.
    jobili_eluta_full_detail_cold_budget_seconds: float = Field(default=20.0, gt=0, le=60.0)
    jobili_browse_page_budget_s: float = Field(default=30.0, gt=0)
    jobili_browse_page_concurrency: int = Field(default=4, ge=1, le=16)
    jobili_idle_shutdown_s: float | None = Field(default=None, ge=0)
    jobili_browser_hot_path_retry_attempts: int = Field(default=1, ge=1)
    # HTTP-first retrieval (API -> server-rendered HTML over HTTP -> BrowserOxide only when a page
    # needs JavaScript). Master rollout switch; each area below may override it ("auto" follows it).
    # "browser" restores the BrowserOxide route-session path of earlier releases for that area.
    jobili_http_first: bool = True
    jobili_eluta_retrieval: Literal["auto", "http", "browser"] = "auto"
    jobili_jobbank_retrieval: Literal["auto", "http", "browser"] = "auto"
    # browse_page fetch mode and the linked employer/ATS page reader (their render step stays BrowserOxide).
    jobili_page_fetch_retrieval: Literal["auto", "http", "browser"] = "auto"
    # Eluta search source: the OpenSearch RSS feed (structured, carries posting dates) or the
    # server-rendered /search listing (carries salaries, no dates). The other one serves as the
    # fallback when the first returns an unusable (drifted) payload, if the fallback is enabled.
    jobili_eluta_search_source: Literal["opensearch", "html"] = "opensearch"
    jobili_eluta_search_html_fallback: bool = True
    # Job Bank renders a page with BrowserOxide only when its HTTP answer is not a usable page, at
    # most this many times per operation, under this engine-wide concurrency ceiling.
    jobili_jobbank_browser_fallback: bool = True
    jobili_jobbank_browser_fallbacks_per_operation: int = Field(default=1, ge=0, le=3)
    jobili_browser_fallback_concurrency: int = Field(default=4, ge=1, le=32)
    # Route-affine HTTP sessions (one curl_cffi session per physical exit).
    jobili_http_route_session_limit: int = Field(default=128, ge=1, le=1024)
    jobili_http_route_concurrency: int = Field(default=64, ge=1, le=512)
    jobili_http_route_connect_timeout_seconds: float = Field(default=6.0, gt=0, le=30.0)
    jobili_http_route_request_timeout_seconds: float = Field(default=25.0, gt=0, lt=30.0)
    jobili_http_route_max_response_bytes: int = Field(default=5_000_000, ge=65_536, le=50_000_000)
    # Provider-neutral native egress runtime.
    nord_access_token: SecretStr | None = None
    jobili_egress_state_dir: Path = Path(".data/egress")
    jobili_egress_strict_sources: bool = False
    jobili_egress_probe_url: str = "https://api.ipify.org?format=json"
    jobili_egress_probe_timeout_seconds: float = Field(default=5.0, gt=0)
    jobili_egress_probe_concurrency: int = Field(default=32, ge=1, le=64)
    jobili_egress_startup_ready_exit_count: int = Field(default=5, ge=1, le=64)
    jobili_route_qualification_ttl_seconds: float = Field(default=900.0, gt=0)
    jobili_route_qualification_reputation_cooldown_seconds: float = Field(default=300.0, ge=0)
    jobili_route_qualification_concurrency: int = Field(default=8, ge=1, le=64)
    jobili_route_qualification_warm_target: int = Field(default=64, ge=1, le=1024)
    jobili_proxy_file: Path = Path("proxy.txt")
    jobili_public_proxy_enabled: bool = False
    jobili_public_proxy_feed_url: str = (
        "https://hproxy.com/api/proxy-list?format=json&protocol=http,https,socks5&max_latency_ms=10000&limit=3000"
    )
    jobili_public_proxy_feed_format: Literal["url_list", "hproxy_json"] = "hproxy_json"
    jobili_public_proxy_refresh_seconds: float = Field(default=300.0, ge=300.0)
    jobili_public_proxy_refresh_jitter_seconds: float = Field(default=30.0, ge=0.0)
    jobili_public_proxy_target_routes: int = Field(default=1024, ge=1)
    jobili_public_proxy_serving_min_routes: int = Field(default=12, ge=1)
    jobili_public_proxy_max_candidates_per_refresh: int = Field(default=3000, ge=1)
    jobili_public_proxy_probe_concurrency: int = Field(default=32, ge=1, le=64)
    jobili_public_proxy_cache_max_age_seconds: float = Field(default=1800.0, gt=0)
    jobili_public_proxy_failure_cooldown_seconds: float = Field(default=900.0, ge=0.0, le=86400.0)
    jobili_eluta_search_max_attempts: int = Field(default=3, ge=1, le=8)
    jobili_eluta_search_retry_timeout_seconds: float = Field(default=15.0, gt=0)
    jobili_eluta_detail_max_attempts: int = Field(default=4, ge=1, le=8)
    # Bounds both the retries and the wait for a usable exit; under sustained demand a detail
    # request queues for an exit with budget left, so this must cover that queue, and it stays
    # below jobili_detail_item_budget_seconds so the attempt bound at the end of it can finish.
    jobili_eluta_detail_retry_timeout_seconds: float = Field(default=120.0, gt=0)
    jobili_nord_egress_enabled: bool = False
    jobili_nord_openvpn_binary: str | None = None
    jobili_nord_openvpn_active_tunnels: int = Field(default=6, ge=1, le=10)
    jobili_nord_openvpn_serving_min_tunnels: int = Field(default=3, ge=1, le=10)
    # Least time between two Nord tunnel rotations caused by a spent provider exit budget.
    jobili_nord_openvpn_exit_budget_rotation_interval_seconds: float = Field(default=60.0, ge=0.0, le=3600.0)
    jobili_nord_openvpn_candidate_limit: int = Field(default=5000, ge=1, le=10000)
    jobili_nord_openvpn_base_port: int = Field(default=19200, ge=1024, le=65535)
    jobili_nord_openvpn_protocol: Literal["udp", "tcp"] = "tcp"
    jobili_nord_vpn_technology: Literal["nordlynx", "openvpn"] = "openvpn"
    jobili_nord_preferred_country_id: int | None = Field(default=None, ge=1)
    jobili_nord_openvpn_rotate_after_successes: int = Field(default=100, ge=1, le=10000)
    jobili_nord_openvpn_healthy_reuse_cooldown_seconds: float = Field(default=300.0, ge=0.0, le=86400.0)
    jobili_nord_openvpn_ready_timeout_seconds: float = Field(default=20.0, gt=0, le=60.0)
    jobili_nord_openvpn_refresh_seconds: float = Field(default=5.0, ge=1.0, le=300.0)
    jobili_nord_openvpn_server_failure_cooldown_seconds: float = Field(default=900.0, ge=0.0, le=86400.0)
    jobili_nord_openvpn_profile_cache_seconds: float = Field(default=86400.0, ge=0)
    jobili_nord_socks_fallback_enabled: bool = True
    jobili_nord_socks_max_routes: int = Field(default=512, ge=1, le=512)
    jobili_nord_socks_catalog_limit: int = Field(default=5000, ge=1, le=5000)
    jobili_nord_socks_qualification_concurrency: int = Field(default=4, ge=1, le=32)
    jobili_nord_socks_source_concurrency: int = Field(default=4, ge=1, le=16)
    jobili_nord_socks_refresh_seconds: float = Field(default=300.0, ge=60.0)
    jobili_tor_egress_enabled: bool = False
    jobili_tor_binary: str = "tor"
    jobili_tor_socks_port: int = Field(default=19050, ge=1024, le=65535)
    jobili_tor_egress_routes: int = Field(default=32, ge=1, le=64)
    jobili_tor_serving_min_routes: int = Field(default=1, ge=1, le=64)
    jobili_tor_refresh_seconds: float = Field(default=300.0, ge=30.0, le=3600.0)
    jobili_warp_egress_enabled: bool = False
    jobili_warp_binary: str = "usque"
    jobili_warp_egress_routes: int = Field(default=1, ge=1, le=8)
    jobili_warp_egress_base_port: int = Field(default=19100, ge=1024, le=65535)
    jobili_proxy_cooldown_seconds: float = Field(default=60.0, ge=0)
    jobili_proxy_reputation_cooldown_seconds: float = Field(default=86400.0, ge=0)
    jobili_proxy_exit_min_interval_seconds: float = Field(default=2.0, gt=0, le=300.0)
    jobili_proxy_failure_threshold: int = Field(default=3, ge=1)
    jobili_proxy_request_timeout_seconds: float = Field(default=20.0, gt=0)
    # A qualified route connects in about a second; a route that has not connected in this long
    # is dead for now, and waiting out the whole request timeout on it cost WorkBC items their
    # deadline (two routes x 20 s). The proxied-HTTP retry then moves to another route.
    jobili_proxy_request_connect_timeout_seconds: float = Field(default=8.0, gt=0)
    jobili_proxy_request_route_attempts: int = Field(default=3, ge=1, le=8)

    # Cache and tool budgets
    jobili_search_cache_ttl_seconds: float = Field(default=120.0, ge=0.0, le=300.0)
    jobili_search_cache_maxsize: int = Field(default=256, ge=1)
    jobili_detail_cache_ttl_seconds: int = 1209600
    jobili_detail_slo_rps: float = Field(default=3.0, ge=3.0)
    jobili_eluta_detail_operating_target_rps: float = Field(default=8.0, ge=3.0)
    jobili_search_tool_budget_seconds: float = Field(default=30.0, gt=0)
    jobili_search_provider_budget_seconds: float = Field(default=20.0, gt=0)
    # One detail item, route wait included. It must cover a paced wait for an exit with Eluta budget
    # left plus a retry on another route, and the slowest provider attempt (Job Bank's rendered
    # fallback, 30 s); it must also stay inside a caller's per-call timeout (career-ops: 180 s for a
    # batch of five fetched concurrently).
    jobili_detail_item_budget_seconds: float = Field(default=140.0, gt=0)
    # Extra time after a failed fetch for the employer-page fallback (resolve the employer/ATS URL,
    # read that page). Item budget + this stays inside the caller's 180 s per-call timeout.
    jobili_detail_fallback_budget_seconds: float = Field(default=30.0, gt=0)
    # A provider detail with fewer characters of job text than this (outside NOC, dates, apply
    # instructions, benefits) is a summary: its linked posting page is read for the description
    # within jobili_detail_fallback_budget_seconds, and it is never cached without that text.
    jobili_detail_min_job_text_chars: int = Field(default=200, ge=0)
    jobili_get_detail_max_ids: int = Field(default=5, ge=1, le=5)
    jobili_detail_fetch_concurrency: int = Field(default=5, ge=1)
    jobili_search_description_enrichment_enabled: bool = True
    jobili_search_description_enrichment_max_per_provider: int = Field(default=10, ge=0)
    jobili_search_description_enrichment_budget_seconds: float = Field(default=4.0, ge=0)
    jobili_search_description_enrichment_concurrency: int = Field(default=5, ge=1)
    jobili_search_snippet_max_chars: int = Field(default=420, ge=80, le=1200)
    jobili_job_retention_days: int = 5
    jobili_job_retention_cleanup_interval_seconds: int = 86400

    # Job Bank provider support data
    jobili_jobbank_municipality_refresh_enabled: bool = True
    jobili_jobbank_municipality_refresh_ttl_seconds: int = 21600

    # Provider availability. Read at startup; changing these values requires a restart.
    jobili_eluta_enabled: bool = True
    jobili_eluta_persist_data: bool = False
    jobili_jobbank_enabled: bool = True
    jobili_workbc_enabled: bool = True

    # Provider rate limits. All periods are in seconds and use aiolimiter.AsyncLimiter semantics.
    # Hot-path search/detail/apply defaults target 4-5 provider requests per second. Background support work is stricter.
    jobili_eluta_search_rate_limit_calls: int = Field(default=5, ge=1)
    jobili_eluta_search_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_eluta_detail_rate_limit_calls: int = Field(default=8, ge=1)
    jobili_eluta_detail_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_eluta_qualification_rate_limit_calls: int = Field(default=2, ge=1)
    jobili_eluta_qualification_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_eluta_detail_concurrency: int = Field(default=16, ge=1)
    # Per-exit Eluta origin-request budget: at most ``requests`` origin requests (Ajax detail,
    # /direct/i apply redirect, cache-busted page) per exit IP in any ``window_seconds``. Measured
    # live on 2026-10-18 over 16 fresh Tor exits and earlier Nord exits: Eluta counts origin
    # requests per IP however they are paced and gates the exit after 13 (11 at the lowest seen);
    # OpenSearch searches are not counted, and neighbouring IPs in one /24 each get the full quota.
    # A gated exit stayed gated for over two hours in 14 of 15 measured exits (one recovered
    # between 50 and 60 minutes), so the window is a conservative six hours.
    # 11 = a 3-request qualification probe + 4 full details (2 requests each). The HTTP-first probe
    # makes 2 (no cold admission), which leaves one request of headroom under the same budget rather
    # than a fifth detail. An exit with less than one full detail left is retired and its source
    # brings a fresh one; spend is persisted, so a restart does not hand a spent exit back to the fleet.
    jobili_eluta_detail_exit_requests: int = Field(default=11, ge=3, le=64)
    jobili_eluta_detail_exit_window_seconds: float = Field(default=21600.0, gt=0, le=86400.0)
    # Ceiling on Eluta origin requests across all exits (serving and qualification together).
    jobili_eluta_origin_rate_limit_calls: int = Field(default=2, ge=1)
    jobili_eluta_origin_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_jobbank_search_rate_limit_calls: int = Field(default=5, ge=1)
    jobili_jobbank_search_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_jobbank_detail_rate_limit_calls: int = Field(default=5, ge=1)
    jobili_jobbank_detail_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_jobbank_support_rate_limit_calls: int = Field(default=1, ge=1)
    jobili_jobbank_support_rate_limit_period_seconds: float = Field(default=5.0, gt=0)
    jobili_jobbank_route_max_attempts: int = Field(default=8, ge=1, le=10)
    # Total time a Job Bank fetch may spend across its route attempts. Stamina's own default (45 s)
    # ended the retries after the first slow route, whose rendered fallback alone can take 30-55 s,
    # so one bad route failed the item. Kept below jobili_detail_item_budget_seconds.
    jobili_jobbank_route_retry_timeout_seconds: float = Field(default=120.0, gt=0)
    jobili_jobbank_browser_attempt_budget_seconds: float = Field(default=30.0, gt=0)
    # A Job Bank search page that has not answered after this long gets a second, concurrent
    # attempt on another qualified exit; the first good answer wins and the other is cancelled.
    # Job Bank's latency through one exit swings from 0.5 s to past the 25 s request timeout, and a
    # search has only search_jobs' 20 s provider budget, so a single slow attempt (often on a Tor
    # exit, bound while the faster exits were busy) used to spend the whole budget and time the
    # provider out. 0 disables hedging (one attempt at a time, as for details). Up to three run at
    # once (attempts at 0, 4 and 8 s): with two, a hung exit plus an exit that fails its connect
    # every 6 s still spent the budget (live, production mix, 2026-10-19).
    jobili_jobbank_search_hedge_after_seconds: float = Field(default=4.0, ge=0)
    jobili_jobbank_search_hedge_parallel: int = Field(default=3, ge=1, le=4)
    # A search attempt cancelled after running this long (it lost to another exit, or the search
    # budget ran out) counts as a transport failure of its exit, as a request timeout would: the
    # next search binds a different exit first instead of the one that just hung.
    jobili_jobbank_search_slow_attempt_seconds: float = Field(default=10.0, gt=0)
    jobili_workbc_search_rate_limit_calls: int = Field(default=5, ge=1)
    jobili_workbc_search_rate_limit_period_seconds: float = Field(default=1.0, gt=0)
    jobili_workbc_detail_rate_limit_calls: int = Field(default=5, ge=1)
    jobili_workbc_detail_rate_limit_period_seconds: float = Field(default=1.0, gt=0)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        del cls, file_secret_settings
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            JobiliFileSecretSettingsSource(settings_cls),
        )

    def validate_runtime(self) -> None:
        if self.jobili_env != "production":
            return
        if len(self.jobili_job_id_secret) < 32 or self.jobili_job_id_secret in _PRODUCTION_SECRET_PLACEHOLDERS:
            raise RuntimeConfigurationError(
                "JOBILI_JOB_ID_SECRET", "must be non-placeholder text of at least 32 characters"
            )
        if self.jobili_log_format != "json":
            raise RuntimeConfigurationError("JOBILI_LOG_FORMAT", "must be json in production")
        if self.jobili_fastmcp_log_payloads:
            raise RuntimeConfigurationError("JOBILI_FASTMCP_LOG_PAYLOADS", "must be false in production")
        if self.jobili_log_tracebacks:
            raise RuntimeConfigurationError("JOBILI_LOG_TRACEBACKS", "must be false in production")

    @model_validator(mode="after")
    def validate_provider_enablement(self) -> Settings:
        if not self.enabled_provider_ids:
            msg = "at least one provider must be enabled"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_detail_slo_capacity(self) -> Settings:
        hard_floor_rps = self.jobili_detail_slo_rps
        hard_concurrency_floor = ceil(hard_floor_rps)

        if self.jobili_detail_fetch_concurrency < hard_concurrency_floor:
            raise ValueError(
                "detail fetch concurrency must be >= "
                f"{hard_concurrency_floor} to satisfy the {hard_floor_rps:g} RPS detail SLO"
            )

        def require_rate(name: str, calls: int, period_seconds: float, target_rps: float) -> None:
            if calls / period_seconds < target_rps:
                raise ValueError(f"{name} must be >= {target_rps:g} requests/second")

        if self.jobili_eluta_enabled:
            operating_rps = max(hard_floor_rps, self.jobili_eluta_detail_operating_target_rps)
            operating_concurrency = ceil(operating_rps)
            require_rate(
                "Eluta detail rate",
                self.jobili_eluta_detail_rate_limit_calls,
                self.jobili_eluta_detail_rate_limit_period_seconds,
                operating_rps,
            )
            for name, value in (
                ("Eluta detail concurrency", self.jobili_eluta_detail_concurrency),
                ("BrowserOxide concurrency", self.jobili_browser_oxide_concurrency),
                ("BrowserOxide route concurrency", self.jobili_browser_oxide_route_concurrency),
                ("BrowserOxide warm route limit", self.jobili_browser_oxide_warm_route_limit),
            ):
                if value < operating_concurrency:
                    raise ValueError(
                        f"{name} must be >= {operating_concurrency} for the "
                        f"{operating_rps:g} RPS Eluta operating target"
                    )

        if self.jobili_jobbank_enabled:
            require_rate(
                "Job Bank detail rate",
                self.jobili_jobbank_detail_rate_limit_calls,
                self.jobili_jobbank_detail_rate_limit_period_seconds,
                hard_floor_rps,
            )

        if self.jobili_workbc_enabled:
            require_rate(
                "WorkBC detail rate",
                self.jobili_workbc_detail_rate_limit_calls,
                self.jobili_workbc_detail_rate_limit_period_seconds,
                hard_floor_rps,
            )
        return self

    @model_validator(mode="after")
    def validate_egress_settings(self) -> Settings:
        if self.jobili_nord_egress_enabled and self.nord_access_token is None:
            msg = "NORD_ACCESS_TOKEN is required when Nord egress is enabled"
            raise ValueError(msg)
        if self.jobili_nord_openvpn_candidate_limit < self.jobili_nord_openvpn_active_tunnels:
            msg = "Nord OpenVPN candidate limit cannot be lower than the active tunnel target"
            raise ValueError(msg)
        if self.jobili_nord_openvpn_serving_min_tunnels > self.jobili_nord_openvpn_active_tunnels:
            msg = "Nord serving tunnel floor cannot exceed active tunnel count"
            raise ValueError(msg)
        if self.jobili_nord_socks_max_routes > self.jobili_nord_socks_catalog_limit:
            msg = "Nord SOCKS catalog limit cannot be lower than the qualified route target"
            raise ValueError(msg)

        if self.jobili_tor_serving_min_routes > self.jobili_tor_egress_routes:
            msg = "Tor serving minimum cannot exceed the route target"
            raise ValueError(msg)

        if self.jobili_public_proxy_target_routes > self.jobili_public_proxy_max_candidates_per_refresh:
            msg = "public proxy target routes cannot exceed the per-refresh candidate budget"
            raise ValueError(msg)
        if self.jobili_public_proxy_serving_min_routes > self.jobili_public_proxy_target_routes:
            msg = "public proxy serving minimum cannot exceed the active route target"
            raise ValueError(msg)

        if urlparse(self.jobili_public_proxy_feed_url).scheme.lower() != "https":
            msg = "public proxy feed URL must use https"
            raise ValueError(msg)

        warp_last_port = self.jobili_warp_egress_base_port + self.jobili_warp_egress_routes - 1
        if warp_last_port > 65535:
            msg = "WARP egress port range must remain within valid TCP ports"
            raise ValueError(msg)

        warp_ports = range(self.jobili_warp_egress_base_port, warp_last_port + 1)
        if self.jobili_tor_socks_port in warp_ports:
            msg = "Tor and WARP egress port ranges must not overlap"
            raise ValueError(msg)

        nord_last_port = self.jobili_nord_openvpn_base_port + self.jobili_nord_openvpn_active_tunnels - 1
        if nord_last_port > 65535:
            msg = "Nord OpenVPN port range must remain within valid TCP ports"
            raise ValueError(msg)
        nord_ports = range(self.jobili_nord_openvpn_base_port, nord_last_port + 1)
        if self.jobili_tor_socks_port in nord_ports or any(port in warp_ports for port in nord_ports):
            msg = "Nord OpenVPN, Tor, and WARP egress port ranges must not overlap"
            raise ValueError(msg)
        return self

    @property
    def enabled_provider_ids(self) -> tuple[str, ...]:
        enabled = (
            self.jobili_eluta_enabled,
            self.jobili_jobbank_enabled,
            self.jobili_workbc_enabled,
        )
        return tuple(provider_id for provider_id, is_enabled in zip(PROVIDER_IDS, enabled, strict=True) if is_enabled)

    @property
    def jobili_eluta_full_detail_capacity_target(self) -> int:
        """Minimum warm qualified-exit floor for the Eluta operating target.

        Full-detail serving allows one transaction per physical exit. The operating
        target therefore owns the warm-fleet headroom budget; measured capability
        throughput and source diversity remain independent readiness gates.
        """
        operating_rps = max(
            self.jobili_detail_slo_rps,
            self.jobili_eluta_detail_operating_target_rps,
        )
        return max(ceil(operating_rps * 2), ceil(operating_rps) + 2)

    @property
    def dev_fail_loud(self) -> bool:
        if self.jobili_dev_fail_loud is not None:
            return self.jobili_dev_fail_loud
        return self.jobili_env == "development"

    @field_validator("jobili_browser_oxide_profile_file", "jobili_nord_openvpn_binary", mode="before")
    @classmethod
    def normalize_blank_optional_runtime_value(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


settings = Settings()
