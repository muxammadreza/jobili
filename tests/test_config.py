from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from jobili.config import Settings
from jobili.config import settings as runtime_settings

VALID_SECRET = "s" * 32
CONFIG_ENV_VARS = (
    "FASTMCP_HOST",
    "FASTMCP_MASK_ERROR_DETAILS",
    "FASTMCP_PORT",
    "FASTMCP_STATELESS_HTTP",
    "FASTMCP_STRICT_INPUT_VALIDATION",
    "FASTMCP_TRANSPORT",
    "JOBILI_BROWSER_OXIDE_CONCURRENCY",
    "JOBILI_BROWSER_OXIDE_WARM_ROUTE_LIMIT",
    "JOBILI_BROWSER_OXIDE_MAX_ITERATIONS",
    "JOBILI_BROWSER_OXIDE_PROFILE",
    "JOBILI_BROWSER_OXIDE_PROFILE_FILE",
    "JOBILI_BROWSER_OXIDE_RAISE_ON_CHALLENGE",
    "JOBILI_BROWSER_OXIDE_RETRY_ATTEMPTS",
    "JOBILI_BROWSER_OXIDE_RETRY_INITIAL_SECONDS",
    "JOBILI_BROWSER_OXIDE_RETRY_MAX_SECONDS",
    "JOBILI_BROWSER_ATTEMPT_BUDGET_SECONDS",
    "JOBILI_BROWSER_HOT_PATH_RETRY_ATTEMPTS",
    "JOBILI_BROWSER_BACKGROUND_RETRY_ATTEMPTS",
    "JOBILI_BROWSER_OXIDE_RETRY_ON_INCOMPLETE",
    "JOBILI_BROWSER_OXIDE_TIMEOUT_SECONDS",
    "JOBILI_DETAIL_CACHE_TTL_SECONDS",
    "JOBILI_DETAIL_FETCH_CONCURRENCY",
    "JOBILI_DETAIL_FETCH_TIMEOUT_SECONDS",
    "JOBILI_DETAIL_ITEM_BUDGET_SECONDS",
    "JOBILI_DETAIL_SLO_RPS",
    "JOBILI_ELUTA_DETAIL_OPERATING_TARGET_RPS",
    "JOBILI_DETAIL_TOOL_BUDGET_SECONDS",
    "JOBILI_EGRESS_STARTUP_READY_EXIT_COUNT",
    "JOBILI_ENV",
    "JOBILI_ELUTA_ENABLED",
    "JOBILI_ELUTA_SEARCH_RATE_LIMIT_CALLS",
    "JOBILI_ELUTA_SEARCH_RATE_LIMIT_PERIOD_SECONDS",
    "JOBILI_ELUTA_DETAIL_RATE_LIMIT_CALLS",
    "JOBILI_ELUTA_DETAIL_RATE_LIMIT_PERIOD_SECONDS",
    "JOBILI_ELUTA_FEED_THROTTLE_RETRY_DELAY_SECONDS",
    "JOBILI_FASTMCP_LOG_PAYLOADS",
    "JOBILI_GET_DETAIL_MAX_IDS",
    "JOBILI_JOB_ID_SECRET",
    "JOBILI_JOB_RETENTION_CLEANUP_INTERVAL_SECONDS",
    "JOBILI_JOB_RETENTION_DAYS",
    "JOBILI_JOBBANK_ENABLED",
    "JOBILI_JOBBANK_DETAIL_RATE_LIMIT_CALLS",
    "JOBILI_JOBBANK_DETAIL_RATE_LIMIT_PERIOD_SECONDS",
    "JOBILI_JOBBANK_MUNICIPALITY_REFRESH_ENABLED",
    "JOBILI_JOBBANK_MUNICIPALITY_REFRESH_TTL_SECONDS",
    "JOBILI_JOBBANK_SEARCH_RATE_LIMIT_CALLS",
    "JOBILI_JOBBANK_SEARCH_RATE_LIMIT_PERIOD_SECONDS",
    "JOBILI_JOBBANK_SUPPORT_RATE_LIMIT_CALLS",
    "JOBILI_JOBBANK_SUPPORT_RATE_LIMIT_PERIOD_SECONDS",
    "JOBILI_LOG_FORMAT",
    "JOBILI_LOG_LEVEL",
    "JOBILI_LOG_TRACEBACKS",
    "JOBILI_DEV_FAIL_LOUD",
    "JOBILI_PROXY_ENABLED",
    "JOBILI_PROXY_ENDPOINTS",
    "JOBILI_PROXY_ALLOW_DIRECT_FALLBACK",
    "JOBILI_PROXY_STICKY_TTL_SECONDS",
    "JOBILI_PROXY_COOLDOWN_SECONDS",
    "JOBILI_PROXY_FAILURE_THRESHOLD",
    "JOBILI_PROXY_DEFAULT_MAX_CONCURRENCY",
    "JOBILI_PROXY_DEFAULT_RPS",
    "JOBILI_PROXY_CONNECT_TIMEOUT_SECONDS",
    "JOBILI_PROXY_REQUEST_TIMEOUT_SECONDS",
    "JOBILI_SEARCH_CACHE_TTL_SECONDS",
    "JOBILI_SEARCH_CACHE_MAXSIZE",
    "JOBILI_SEARCH_PROVIDER_BUDGET_SECONDS",
    "JOBILI_SEARCH_PROVIDER_CACHE_STALE_TTL_SECONDS",
    "JOBILI_SEARCH_PROVIDER_CACHE_TTL_SECONDS",
    "JOBILI_SEARCH_PROVIDER_TIMEOUT_SECONDS",
    "JOBILI_SEARCH_TOOL_BUDGET_SECONDS",
    "JOBILI_SECRETS_DIR",
    "JOBILI_WORKBC_ENABLED",
    "JOBILI_WORKBC_DETAIL_RATE_LIMIT_CALLS",
    "JOBILI_WORKBC_DETAIL_RATE_LIMIT_PERIOD_SECONDS",
    "JOBILI_WORKBC_SEARCH_RATE_LIMIT_CALLS",
    "JOBILI_WORKBC_SEARCH_RATE_LIMIT_PERIOD_SECONDS",
)


@pytest.fixture(autouse=True)
def isolate_config_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_non_live_tests_disable_external_egress() -> None:
    assert runtime_settings.jobili_nord_egress_enabled is False
    assert runtime_settings.jobili_tor_egress_enabled is False
    assert runtime_settings.jobili_warp_egress_enabled is False
    assert runtime_settings.jobili_public_proxy_enabled is False


def _write_secret(directory: Path, name: str, value: str, mode: int = 0o600) -> Path:
    path = directory / name
    path.write_text(value, encoding="utf-8")
    path.chmod(mode)
    return path


def _production_settings(tmp_path: Path, **overrides: str | bool) -> Settings:
    values: dict[str, str | bool] = {
        "jobili_env": "production",
        "jobili_log_format": "json",
        "jobili_job_id_secret": VALID_SECRET,
        "jobili_secrets_dir": str(tmp_path),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_development_settings_keep_local_runtime_defaults() -> None:
    settings = Settings(_env_file=None)

    assert settings.jobili_env == "development"
    assert settings.jobili_log_format == "text"
    assert settings.jobili_browser_attempt_budget_seconds == 4.0
    assert settings.jobili_eluta_detail_operating_target_rps == 8.0
    assert settings.jobili_eluta_detail_rate_limit_calls == 8

    assert settings.jobili_eluta_detail_concurrency == 16
    assert settings.jobili_browser_oxide_concurrency == 16
    assert settings.jobili_browser_oxide_route_concurrency == 32
    assert settings.jobili_browser_oxide_warm_route_limit == 32
    assert settings.jobili_nord_openvpn_active_tunnels == 6
    assert settings.jobili_nord_openvpn_candidate_limit == 5000
    assert settings.jobili_nord_openvpn_base_port == 19200
    assert settings.jobili_nord_openvpn_protocol == "tcp"
    assert settings.jobili_nord_openvpn_rotate_after_successes == 100
    assert settings.jobili_nord_openvpn_ready_timeout_seconds == 20.0
    assert settings.jobili_nord_socks_fallback_enabled is True
    assert settings.jobili_egress_startup_ready_exit_count == 5
    assert settings.jobili_nord_socks_max_routes == 512
    assert settings.jobili_nord_socks_catalog_limit == 5000
    assert settings.jobili_nord_socks_qualification_concurrency == 4
    assert settings.jobili_nord_socks_source_concurrency == 4
    assert settings.jobili_tor_egress_routes == 32
    assert settings.jobili_public_proxy_target_routes == 1024
    assert settings.jobili_proxy_file == Path("proxy.txt")
    assert "jobili_proxy_enabled" not in Settings.model_fields
    assert "jobili_proxy_endpoints" not in Settings.model_fields
    assert "jobili_proxy_allow_direct_fallback" not in Settings.model_fields


def test_browseroxide_warm_route_limit_is_bounded() -> None:
    assert Settings(_env_file=None, jobili_browser_oxide_warm_route_limit=8).jobili_browser_oxide_warm_route_limit == 8
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_browser_oxide_warm_route_limit=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_browser_oxide_warm_route_limit=257)


def test_nord_openvpn_and_socks_reserves_are_bounded() -> None:
    settings = Settings(
        _env_file=None,
        jobili_nord_openvpn_active_tunnels=8,
        jobili_nord_openvpn_candidate_limit=512,
        jobili_nord_openvpn_base_port=19300,
        jobili_nord_openvpn_protocol="tcp",
        jobili_nord_openvpn_rotate_after_successes=3,
        jobili_nord_socks_max_routes=24,
        jobili_nord_socks_catalog_limit=300,
    )
    assert settings.jobili_nord_openvpn_active_tunnels == 8
    assert settings.jobili_nord_openvpn_candidate_limit == 512
    assert settings.jobili_nord_openvpn_protocol == "tcp"
    assert settings.jobili_nord_socks_max_routes == 24

    with pytest.raises(ValidationError, match="candidate limit"):
        Settings(
            _env_file=None,
            jobili_nord_openvpn_active_tunnels=8,
            jobili_nord_openvpn_candidate_limit=7,
        )

    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_nord_openvpn_active_tunnels=11)


def test_search_cache_settings_are_short_lived_and_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.jobili_search_cache_ttl_seconds == 120.0
    assert defaults.jobili_search_cache_maxsize == 256

    bounded = Settings(
        _env_file=None,
        jobili_search_cache_ttl_seconds=300,
        jobili_search_cache_maxsize=512,
    )
    assert bounded.jobili_search_cache_ttl_seconds == 300.0
    assert bounded.jobili_search_cache_maxsize == 512

    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_search_cache_ttl_seconds=301)

    monkeypatch.setenv("JOBILI_SEARCH_CACHE_TTL_SECONDS", "45")
    monkeypatch.setenv("JOBILI_SEARCH_CACHE_MAXSIZE", "64")
    env_settings = Settings(_env_file=None)
    assert env_settings.jobili_search_cache_ttl_seconds == 45.0
    assert env_settings.jobili_search_cache_maxsize == 64


def test_fastmcp_runtime_settings_are_owned_by_fastmcp() -> None:
    for field in {
        "fastmcp_transport",
        "fastmcp_host",
        "fastmcp_port",
        "fastmcp_stateless_http",
        "fastmcp_mask_error_details",
        "fastmcp_strict_input_validation",
    }:
        assert field not in Settings.model_fields


def test_example_binds_fastmcp_http_to_loopback() -> None:
    env_example = (Path(__file__).parents[1] / ".env.example").read_text(encoding="utf-8")

    assert "FASTMCP_HOST=127.0.0.1" in env_example


def test_example_uses_fastmcp_flexible_input_validation_without_exposing_pinned_error_masking() -> None:
    env_example = (Path(__file__).parents[1] / ".env.example").read_text(encoding="utf-8")

    assert "FASTMCP_MASK_ERROR_DETAILS" not in env_example
    assert "FASTMCP_STRICT_INPUT_VALIDATION=false" in env_example


def test_env_example_documents_current_jobili_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    env_example_path = Path(__file__).parents[1] / ".env.example"
    env_example = env_example_path.read_text(encoding="utf-8")
    documented_names = {
        line.split("=", 1)[0]
        for raw_line in env_example.splitlines()
        if (line := raw_line.strip()) and not line.startswith("#") and "=" in line
    }
    setting_names = {
        name.upper()
        for name, field in Settings.model_fields.items()
        if field.default is not None or name in {"jobili_browser_oxide_profile_file", "nord_access_token"}
    }

    assert setting_names <= documented_names
    assert "JOBILI_DEV_FAIL_LOUD" in env_example

    for name in setting_names:
        monkeypatch.delenv(name, raising=False)

    defaults = Settings(_env_file=None)
    documented = Settings(_env_file=env_example_path)

    # These are deliberate copyable-example placeholders rather than runtime defaults.
    exceptions = {"jobili_job_id_secret", "nord_access_token"}
    for field_name in Settings.model_fields:
        if field_name in exceptions:
            continue
        assert getattr(documented, field_name) == getattr(defaults, field_name), field_name


@pytest.mark.parametrize(
    "removed_field",
    [
        "jobili_proxy_enabled",
        "jobili_proxy_endpoints",
        "jobili_proxy_allow_direct_fallback",
    ],
)
def test_legacy_proxy_policy_settings_are_not_part_of_model(removed_field: str) -> None:
    assert removed_field not in Settings.model_fields


def test_example_configuration_is_bootable_without_proxy_routes() -> None:
    settings = Settings(_env_file=Path(__file__).parents[1] / ".env.example")

    assert settings.jobili_proxy_file == Path("proxy.txt")
    assert "jobili_proxy_enabled" not in Settings.model_fields
    assert "jobili_proxy_endpoints" not in Settings.model_fields
    assert "jobili_proxy_allow_direct_fallback" not in Settings.model_fields


@pytest.mark.parametrize(
    "removed_field",
    [
        "jobili_search_provider_cache_ttl_seconds",
        "jobili_search_provider_cache_stale_ttl_seconds",
        "jobili_search_provider_timeout_seconds",
        "jobili_detail_fetch_timeout_seconds",
        "jobili_proxy_default_max_concurrency",
        "jobili_proxy_default_rps",
        "jobili_proxy_connect_timeout_seconds",
        "jobili_eluta_feed_throttle_retry_delay_seconds",
    ],
)
def test_removed_compatibility_settings_are_not_part_of_model(removed_field: str) -> None:
    assert removed_field not in Settings.model_fields


def test_default_dotenv_files_include_dev_then_local_override() -> None:
    env_files = Settings.model_config["env_file"]
    assert tuple(path.name for path in env_files) == (".env", ".env")
    assert all(path.is_absolute() for path in env_files)


@pytest.mark.parametrize("mode", [0o400, 0o440, 0o444, 0o600])
def test_missing_values_are_loaded_from_accepted_secret_files(tmp_path: Path, mode: int) -> None:
    _write_secret(tmp_path, "jobili_job_id_secret", VALID_SECRET, mode)

    settings = Settings(
        _env_file=None,
        jobili_env="production",
        jobili_log_format="json",
        jobili_secrets_dir=str(tmp_path),
    )
    settings.validate_runtime()

    assert settings.jobili_job_id_secret == VALID_SECRET


def test_environment_values_take_precedence_over_secret_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_secret(tmp_path, "jobili_job_id_secret", "f" * 32)
    monkeypatch.setenv("JOBILI_JOB_ID_SECRET", VALID_SECRET)
    monkeypatch.setenv("JOBILI_SECRETS_DIR", str(tmp_path))

    settings = Settings(_env_file=None)

    assert settings.jobili_job_id_secret == VALID_SECRET


def test_dotenv_values_take_precedence_over_secret_files(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    _write_secret(secrets_dir, "jobili_job_id_secret", "f" * 32)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            (
                f"JOBILI_JOB_ID_SECRET={VALID_SECRET}",
                f"JOBILI_SECRETS_DIR={secrets_dir}",
            )
        ),
        encoding="utf-8",
    )

    settings = Settings(_env_file=env_file)

    assert settings.jobili_job_id_secret == VALID_SECRET


def test_environment_precedence_is_unchanged_after_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_secret = _write_secret(tmp_path, "jobili_job_id_secret", "f" * 32)
    monkeypatch.setenv("JOBILI_JOB_ID_SECRET", VALID_SECRET)
    monkeypatch.setenv("JOBILI_SECRETS_DIR", str(tmp_path))
    first = Settings(_env_file=None)
    file_secret.write_text("x" * 32, encoding="utf-8")

    second = Settings(_env_file=None)

    assert first.jobili_job_id_secret == VALID_SECRET
    assert second.jobili_job_id_secret == VALID_SECRET


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o660, 0o666])
def test_writable_secret_file_modes_are_rejected(tmp_path: Path, mode: int) -> None:
    _write_secret(tmp_path, "jobili_job_id_secret", VALID_SECRET, mode)

    with pytest.raises(Exception, match="jobili_job_id_secret") as error:
        Settings(_env_file=None, jobili_secrets_dir=str(tmp_path))

    assert VALID_SECRET not in str(error.value)
    assert str(tmp_path) not in str(error.value)


@pytest.mark.parametrize("invalid_content", [b"", b" \n\t", b"x" * 65537, b"\xff"])
def test_invalid_secret_file_content_is_rejected(tmp_path: Path, invalid_content: bytes) -> None:
    path = tmp_path / "jobili_job_id_secret"
    path.write_bytes(invalid_content)
    path.chmod(0o600)

    with pytest.raises(Exception, match="jobili_job_id_secret") as error:
        Settings(_env_file=None, jobili_secrets_dir=str(tmp_path))

    assert str(tmp_path) not in str(error.value)


def test_symlink_secret_is_rejected_without_revealing_path(tmp_path: Path) -> None:
    target = _write_secret(tmp_path, "target", VALID_SECRET)
    (tmp_path / "jobili_job_id_secret").symlink_to(target)

    with pytest.raises(Exception, match="jobili_job_id_secret") as error:
        Settings(_env_file=None, jobili_secrets_dir=str(tmp_path))

    assert str(tmp_path) not in str(error.value)


def test_directory_secret_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "jobili_job_id_secret").mkdir()

    with pytest.raises(Exception, match="jobili_job_id_secret"):
        Settings(_env_file=None, jobili_secrets_dir=str(tmp_path))


def test_fifo_secret_is_rejected(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "jobili_job_id_secret", mode=0o600)

    with pytest.raises(Exception, match="jobili_job_id_secret"):
        Settings(_env_file=None, jobili_secrets_dir=str(tmp_path))


@pytest.mark.parametrize(
    ("overrides", "expected_field"),
    [
        ({"jobili_job_id_secret": "short"}, "JOBILI_JOB_ID_SECRET"),
        ({"jobili_job_id_secret": "change-me"}, "JOBILI_JOB_ID_SECRET"),
        ({"jobili_log_format": "text"}, "JOBILI_LOG_FORMAT"),
        ({"jobili_fastmcp_log_payloads": True}, "JOBILI_FASTMCP_LOG_PAYLOADS"),
        ({"jobili_log_tracebacks": True}, "JOBILI_LOG_TRACEBACKS"),
    ],
)
def test_production_runtime_rejects_unsafe_settings(
    tmp_path: Path, overrides: dict[str, str | bool], expected_field: str
) -> None:
    settings = _production_settings(tmp_path, **overrides)

    with pytest.raises(ValueError, match=expected_field) as error:
        settings.validate_runtime()

    assert VALID_SECRET not in str(error.value)


def test_development_runtime_retains_insecure_defaults() -> None:
    settings = Settings(_env_file=None, jobili_env="development", jobili_job_id_secret="")

    settings.validate_runtime()


def test_serve_validates_before_configuring_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    import jobili.__main__ as serve
    import jobili.app
    import jobili.log_setup

    calls: list[str] = []
    monkeypatch.setattr(
        jobili.config.Settings,
        "validate_runtime",
        lambda self: calls.append("validate"),
        raising=False,
    )
    monkeypatch.setattr(jobili.log_setup, "configure_logging", lambda: calls.append("logging"))
    monkeypatch.setattr(jobili.app, "run", lambda: calls.append("run"))

    serve.main()

    assert calls == ["validate", "logging", "run"]


def test_blank_browser_oxide_profile_file_is_normalized_to_none() -> None:
    settings = Settings(JOBILI_BROWSER_OXIDE_PROFILE_FILE="")

    assert settings.jobili_browser_oxide_profile_file is None


def test_whitespace_browser_oxide_profile_file_is_normalized_to_none() -> None:
    settings = Settings(JOBILI_BROWSER_OXIDE_PROFILE_FILE="   ")

    assert settings.jobili_browser_oxide_profile_file is None


def test_browser_oxide_uses_managed_packaged_profile_by_default() -> None:
    configured = Settings(_env_file=None)

    assert configured.jobili_browser_oxide_profile_file is None
    assert not hasattr(configured, "jobili_browser_oxide_profile")


def test_browser_oxide_custom_profile_file_is_the_only_base_profile_override(tmp_path: Path) -> None:
    profile = tmp_path / "custom.json"
    configured = Settings(
        _env_file=None,
        jobili_browser_oxide_profile_file=str(profile),
    )

    assert configured.jobili_browser_oxide_profile_file == str(profile)


def test_local_json_storage_defaults_replace_database_configuration() -> None:
    configured = Settings(_env_file=None)

    assert configured.jobili_data_path == Path(".data/jobili.json")
    assert configured.jobili_job_retention_days == 5
    assert not hasattr(configured, "database_url")


def test_provider_enablement_defaults_to_all_providers() -> None:
    configured = Settings(_env_file=None)

    assert configured.jobili_eluta_enabled is True
    assert configured.jobili_jobbank_enabled is True
    assert configured.jobili_workbc_enabled is True
    assert configured.enabled_provider_ids == ("eluta", "jobbank", "workbc")


def test_provider_enablement_reads_boolean_environment_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBILI_ELUTA_ENABLED", "false")
    monkeypatch.setenv("JOBILI_JOBBANK_ENABLED", "0")
    monkeypatch.setenv("JOBILI_WORKBC_ENABLED", "off")

    with pytest.raises(ValueError, match="at least one provider must be enabled"):
        Settings(_env_file=None)


def test_provider_enablement_can_disable_each_provider_independently() -> None:
    assert Settings(_env_file=None, jobili_eluta_enabled=False).enabled_provider_ids == ("jobbank", "workbc")
    assert Settings(_env_file=None, jobili_jobbank_enabled=False).enabled_provider_ids == ("eluta", "workbc")
    assert Settings(_env_file=None, jobili_workbc_enabled=False).enabled_provider_ids == ("eluta", "jobbank")


def test_provider_enablement_rejects_all_disabled() -> None:
    with pytest.raises(ValueError, match="at least one provider must be enabled"):
        Settings(
            _env_file=None,
            jobili_eluta_enabled=False,
            jobili_jobbank_enabled=False,
            jobili_workbc_enabled=False,
        )


def test_rate_limit_and_parallelism_settings_are_tunable() -> None:
    settings = Settings(
        _env_file=None,
        jobili_browser_oxide_concurrency=5,
        jobili_browser_oxide_warm_route_limit=5,
        jobili_eluta_detail_operating_target_rps=3.0,
        jobili_browser_attempt_budget_seconds=1.5,
        jobili_browser_hot_path_retry_attempts=2,
        jobili_detail_fetch_concurrency=4,
        jobili_search_tool_budget_seconds=4.25,
        jobili_search_provider_budget_seconds=3.75,
        jobili_detail_item_budget_seconds=3.75,
        jobili_eluta_detail_rate_limit_calls=8,
        jobili_eluta_detail_rate_limit_period_seconds=2.5,
        jobili_jobbank_search_rate_limit_calls=8,
        jobili_workbc_detail_rate_limit_period_seconds=1.5,
    )

    assert settings.jobili_browser_oxide_concurrency == 5
    assert settings.jobili_browser_attempt_budget_seconds == 1.5
    assert settings.jobili_browser_hot_path_retry_attempts == 2
    assert settings.jobili_detail_fetch_concurrency == 4
    assert settings.jobili_search_tool_budget_seconds == 4.25
    assert settings.jobili_search_provider_budget_seconds == 3.75
    assert settings.jobili_detail_item_budget_seconds == 3.75
    assert settings.jobili_eluta_detail_rate_limit_calls == 8
    assert settings.jobili_eluta_detail_rate_limit_period_seconds == 2.5
    assert settings.jobili_jobbank_search_rate_limit_calls == 8
    assert settings.jobili_workbc_detail_rate_limit_period_seconds == 1.5


def test_nord_token_is_secret_and_required_when_enabled() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_nord_egress_enabled=True, nord_access_token=None)

    configured = Settings(
        _env_file=None,
        jobili_nord_egress_enabled=True,
        nord_access_token="secret-token",
    )
    assert isinstance(configured.nord_access_token, SecretStr)
    assert "secret-token" not in repr(configured)


def test_public_proxy_limits_are_bounded() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            jobili_public_proxy_enabled=True,
            jobili_public_proxy_target_routes=201,
            jobili_public_proxy_max_candidates_per_refresh=200,
        )

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            jobili_public_proxy_enabled=True,
            jobili_public_proxy_serving_min_routes=151,
            jobili_public_proxy_target_routes=120,
            jobili_public_proxy_max_candidates_per_refresh=3000,
        )

    configured = Settings(_env_file=None)
    assert configured.jobili_public_proxy_feed_format == "hproxy_json"
    assert "hproxy.com/api/proxy-list" in configured.jobili_public_proxy_feed_url
    assert "protocol=http,https,socks5" in configured.jobili_public_proxy_feed_url
    assert "limit=3000" in configured.jobili_public_proxy_feed_url
    assert configured.jobili_public_proxy_refresh_seconds == 300.0


def test_egress_route_count_retry_and_refresh_bounds() -> None:
    invalid_values = (
        {"jobili_nord_openvpn_candidate_limit": 10001},
        {"jobili_tor_egress_routes": 65},
        {"jobili_warp_egress_routes": 9},
        {"jobili_egress_probe_concurrency": 65},
        {"jobili_public_proxy_probe_concurrency": 65},
        {"jobili_public_proxy_refresh_seconds": 299.0},
        {"jobili_eluta_search_max_attempts": 9},
        {"jobili_eluta_detail_max_attempts": 0},
    )
    for values in invalid_values:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **values)


def test_public_proxy_feed_requires_https() -> None:
    with pytest.raises(ValidationError, match="https"):
        Settings(_env_file=None, jobili_public_proxy_feed_url="http://example.com/proxies.txt")


def test_tor_and_warp_port_ranges_must_not_overlap_or_overflow() -> None:
    with pytest.raises(ValidationError, match="overlap"):
        Settings(
            _env_file=None,
            jobili_tor_socks_port=19100,
            jobili_warp_egress_base_port=19100,
        )

    with pytest.raises(ValidationError, match="port"):
        Settings(
            _env_file=None,
            jobili_warp_egress_base_port=65535,
            jobili_warp_egress_routes=2,
        )


def test_egress_defaults_match_approved_contract() -> None:
    configured = Settings(_env_file=None)

    assert configured.jobili_egress_state_dir == Path(".data/egress")
    assert configured.jobili_proxy_file == Path("proxy.txt")
    assert configured.jobili_tor_socks_port == 19050
    assert configured.jobili_tor_serving_min_routes == 1
    assert configured.jobili_tor_refresh_seconds == 300.0
    assert configured.jobili_public_proxy_feed_format == "hproxy_json"
    assert "hproxy.com/api/proxy-list" in configured.jobili_public_proxy_feed_url
    assert configured.jobili_public_proxy_refresh_seconds == 300.0
    assert configured.jobili_public_proxy_refresh_jitter_seconds == 30.0
    assert configured.jobili_egress_startup_ready_exit_count == 5
    assert configured.jobili_public_proxy_target_routes == 1024
    assert configured.jobili_nord_socks_max_routes == 512
    assert configured.jobili_nord_socks_catalog_limit == 5000
    assert configured.jobili_nord_socks_qualification_concurrency == 4
    assert configured.jobili_nord_socks_source_concurrency == 4
    assert configured.jobili_tor_egress_routes == 32
    assert configured.jobili_public_proxy_serving_min_routes == 12
    assert configured.jobili_public_proxy_max_candidates_per_refresh == 3000
    assert configured.jobili_public_proxy_probe_concurrency == 32
    assert configured.jobili_public_proxy_cache_max_age_seconds == 1800.0
    assert configured.jobili_public_proxy_failure_cooldown_seconds == 900.0
    assert configured.jobili_eluta_search_max_attempts == 3
    assert configured.jobili_eluta_detail_max_attempts == 4


def test_proxy_exit_spacing_and_reputation_quarantine_defaults_are_bounded() -> None:
    configured = Settings(_env_file=None)
    assert configured.jobili_proxy_exit_min_interval_seconds == 2.0
    assert configured.jobili_proxy_reputation_cooldown_seconds == 86400.0

    tuned = Settings(
        _env_file=None,
        jobili_proxy_exit_min_interval_seconds=0.5,
        jobili_proxy_reputation_cooldown_seconds=43200,
    )
    assert tuned.jobili_proxy_exit_min_interval_seconds == 0.5
    assert tuned.jobili_proxy_reputation_cooldown_seconds == 43200.0

    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_proxy_exit_min_interval_seconds=0.0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jobili_proxy_reputation_cooldown_seconds=-1)


def test_detail_slo_defaults_and_eluta_operating_target_are_distinct() -> None:
    configured = Settings(_env_file=None)
    assert configured.jobili_detail_slo_rps == 3.0
    assert configured.jobili_eluta_detail_operating_target_rps == 8.0


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"jobili_detail_fetch_concurrency": 2}, "detail fetch concurrency"),
        ({"jobili_eluta_detail_rate_limit_calls": 7}, "Eluta detail rate"),
        ({"jobili_eluta_detail_concurrency": 7}, "Eluta detail concurrency"),
        ({"jobili_browser_oxide_concurrency": 7}, "BrowserOxide concurrency"),
        ({"jobili_browser_oxide_route_concurrency": 7}, "BrowserOxide route concurrency"),
        ({"jobili_browser_oxide_warm_route_limit": 7}, "BrowserOxide warm route limit"),
    ],
)
def test_enabled_eluta_configuration_enforces_floor_and_operating_target(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **overrides)


def test_eluta_slo_validation_is_source_agnostic() -> None:
    configured = Settings(
        _env_file=None,
        jobili_nord_egress_enabled=False,
        jobili_tor_egress_enabled=False,
        jobili_warp_egress_enabled=False,
        jobili_public_proxy_enabled=True,
    )
    assert configured.jobili_detail_slo_rps == 3.0
    assert configured.jobili_eluta_detail_operating_target_rps == 8.0


def test_nord_active_budget_and_rotation_reservoir_are_separate() -> None:
    configured = Settings(_env_file=None)
    assert configured.jobili_nord_openvpn_active_tunnels == 6
    assert configured.jobili_nord_openvpn_serving_min_tunnels == 3
    assert configured.jobili_nord_openvpn_candidate_limit == 5000
    assert configured.jobili_nord_openvpn_candidate_limit > configured.jobili_nord_openvpn_active_tunnels

    with pytest.raises(ValidationError, match="serving tunnel floor"):
        Settings(
            _env_file=None,
            jobili_nord_openvpn_active_tunnels=5,
            jobili_nord_openvpn_serving_min_tunnels=6,
        )


def test_enabled_jobbank_detail_rate_cannot_drop_below_detail_slo() -> None:
    with pytest.raises(ValidationError, match="Job Bank detail rate"):
        Settings(
            _env_file=None,
            jobili_eluta_enabled=False,
            jobili_workbc_enabled=False,
            jobili_jobbank_detail_rate_limit_calls=2,
        )


def test_enabled_workbc_detail_rate_cannot_drop_below_detail_slo() -> None:
    with pytest.raises(ValidationError, match="WorkBC detail rate"):
        Settings(
            _env_file=None,
            jobili_eluta_enabled=False,
            jobili_jobbank_enabled=False,
            jobili_workbc_detail_rate_limit_calls=2,
        )


def test_disabled_provider_does_not_apply_its_operating_target() -> None:
    configured = Settings(
        _env_file=None,
        jobili_eluta_enabled=False,
        jobili_eluta_detail_rate_limit_calls=1,
        jobili_eluta_detail_concurrency=1,
        jobili_browser_oxide_concurrency=1,
        jobili_browser_oxide_warm_route_limit=1,
        jobili_jobbank_enabled=True,
        jobili_workbc_enabled=True,
    )
    assert configured.jobili_eluta_enabled is False


def test_detail_slo_scales_hard_floor_above_three_rps() -> None:
    configured = Settings(
        _env_file=None,
        jobili_detail_slo_rps=5.0,
        jobili_detail_fetch_concurrency=5,
        jobili_jobbank_detail_rate_limit_calls=5,
        jobili_workbc_detail_rate_limit_calls=5,
    )
    assert configured.jobili_detail_slo_rps == 5.0

    with pytest.raises(ValidationError, match="detail fetch concurrency"):
        Settings(_env_file=None, jobili_detail_slo_rps=5.0, jobili_detail_fetch_concurrency=4)


def test_eluta_operating_target_scales_its_own_capacity() -> None:
    configured = Settings(
        _env_file=None,
        jobili_eluta_detail_operating_target_rps=10.0,
        jobili_eluta_detail_rate_limit_calls=10,
        jobili_eluta_detail_concurrency=10,
        jobili_browser_oxide_concurrency=10,
        jobili_browser_oxide_warm_route_limit=10,
    )
    assert configured.jobili_eluta_detail_operating_target_rps == 10.0
    assert configured.jobili_eluta_full_detail_capacity_target == 20


def test_eluta_default_warm_fleet_headroom_tracks_eight_rps_operating_target() -> None:
    configured = Settings(_env_file=None)

    assert configured.jobili_detail_slo_rps == 3.0
    assert configured.jobili_eluta_detail_operating_target_rps == 8.0
    assert configured.jobili_eluta_full_detail_capacity_target == 16


def test_tor_serving_minimum_cannot_exceed_route_target() -> None:
    with pytest.raises(ValidationError, match="Tor serving minimum"):
        Settings(
            _env_file=None,
            jobili_tor_egress_routes=2,
            jobili_tor_serving_min_routes=3,
        )


def test_route_qualification_defaults_and_validation() -> None:
    configured = Settings(_env_file=None)
    assert configured.jobili_route_qualification_ttl_seconds == 900.0
    assert configured.jobili_route_qualification_reputation_cooldown_seconds == 300.0
    assert configured.jobili_route_qualification_concurrency == 8
    assert configured.jobili_route_qualification_warm_target == 64

    with pytest.raises(ValueError):
        Settings(_env_file=None, jobili_route_qualification_ttl_seconds=0)
    with pytest.raises(ValueError):
        Settings(_env_file=None, jobili_route_qualification_concurrency=0)
    with pytest.raises(ValueError):
        Settings(_env_file=None, jobili_route_qualification_warm_target=0)


def test_route_session_connect_timeout_defaults_to_fast_failover_budget() -> None:
    configured = Settings(_env_file=None)

    assert configured.jobili_browser_oxide_route_connect_timeout_seconds == 2.0
    with pytest.raises(ValueError):
        Settings(_env_file=None, jobili_browser_oxide_route_connect_timeout_seconds=0)
    with pytest.raises(ValueError):
        Settings(_env_file=None, jobili_browser_oxide_route_connect_timeout_seconds=10.1)


def test_jobbank_browser_budget_defaults_to_heavy_page_budget() -> None:
    configured = Settings(_env_file=None)
    assert configured.jobili_jobbank_browser_attempt_budget_seconds == 30.0
    with pytest.raises(ValueError):
        Settings(_env_file=None, jobili_jobbank_browser_attempt_budget_seconds=0)
