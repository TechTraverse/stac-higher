"""Settings env contract."""

import pytest

from pipeline.config import (
    DEFAULT_DATABASE_URL,
    DEFAULT_HEALTH_PORT,
    DEFAULT_JOB_TIMEOUT_SECONDS,
    DEFAULT_PGSTAC_QUEUE_HISTORY_DAYS,
    DEFAULT_PGSTAC_QUEUE_STALE_SECONDS,
    DEFAULT_PROCESS_JOB_TIMEOUT_SECONDS,
    DEFAULT_QUEUE_SCHEMA,
    DEFAULT_TRANSFER_JOB_TIMEOUT_SECONDS,
    Settings,
)


def test_defaults():
    settings = Settings.from_env(env={})
    assert settings.database_url == DEFAULT_DATABASE_URL
    assert settings.database_url == "postgresql://username:password@localhost:5433/postgis"
    assert settings.health_port == DEFAULT_HEALTH_PORT == 8083
    assert settings.queue_schema == DEFAULT_QUEUE_SCHEMA == "procrastinate"
    assert settings.log_level == "INFO"
    # connection-job settings default to absent/empty (jobs fail their tick
    # loudly rather than crash the process at startup).
    assert settings.credentials_master_key is None
    assert settings.egress_allow_hosts == frozenset()


def test_connection_env_overrides():
    settings = Settings.from_env(
        env={
            "CREDENTIALS_MASTER_KEY": "abc123==",
            "EGRESS_ALLOW_HOSTS": "MinIO, sftp-test ,ftp-test,",
        }
    )
    assert settings.credentials_master_key == "abc123=="
    # comma-split, trimmed, lowercased, empties dropped.
    assert settings.egress_allow_hosts == frozenset({"minio", "sftp-test", "ftp-test"})


def test_blank_credentials_key_is_none():
    settings = Settings.from_env(env={"CREDENTIALS_MASTER_KEY": ""})
    assert settings.credentials_master_key is None


def test_env_overrides():
    settings = Settings.from_env(
        env={
            "DATABASE_URL": "postgresql://username:password@database:5432/postgis",
            "HEALTH_PORT": "9999",
            "QUEUE_SCHEMA": "queue",
            "LOG_LEVEL": "debug",
        }
    )
    assert settings.database_url == "postgresql://username:password@database:5432/postgis"
    assert settings.health_port == 9999
    assert settings.queue_schema == "queue"
    assert settings.log_level == "DEBUG"


def test_asset_href_base_defaults_and_env(monkeypatch):
    from pipeline.config import Settings

    assert Settings.from_env({}).asset_href_base == "/api/assets"
    assert Settings.from_env({"ASSET_HREF_BASE": "/assets"}).asset_href_base == "/assets"


def test_catalog_href_base_defaults_and_env():
    """D-1: `derived_from` hrefs are root-relative by default (mirroring
    ASSET_HREF_BASE); an absolute base makes them absolute."""
    assert Settings.from_env({}).catalog_href_base == "/"
    assert (
        Settings.from_env({"CATALOG_HREF_BASE": "https://c.example/stac"}).catalog_href_base
        == "https://c.example/stac"
    )


def test_pgstac_queue_defaults():
    settings = Settings.from_env(env={})
    # Local/self-hosted default: the pipeline drains (pg_cron is not in the
    # pgstac image — spec §4.3). Cloud sets "database" once pg_cron owns it.
    assert settings.pgstac_queue_drainer == "pipeline"
    assert settings.pgstac_queue_stale_seconds == DEFAULT_PGSTAC_QUEUE_STALE_SECONDS == 300
    assert settings.pgstac_queue_history_days == DEFAULT_PGSTAC_QUEUE_HISTORY_DAYS == 7


def test_pgstac_queue_env_overrides():
    settings = Settings.from_env(
        env={
            "PGSTAC_QUEUE_DRAINER": " Database ",
            "PGSTAC_QUEUE_STALE_SECONDS": "120",
            "PGSTAC_QUEUE_HISTORY_DAYS": "30",
        }
    )
    assert settings.pgstac_queue_drainer == "database"
    assert settings.pgstac_queue_stale_seconds == 120
    assert settings.pgstac_queue_history_days == 30


def test_pgstac_queue_drainer_rejects_unknown_value():
    with pytest.raises(ValueError, match="PGSTAC_QUEUE_DRAINER"):
        Settings.from_env(env={"PGSTAC_QUEUE_DRAINER": "cron"})


def test_db_pool_defaults():
    """M3-B: the async repo pool is sized from env, with a default that already
    clears M3-D's concurrency (12) plus the periodic ticks that overlap it."""
    from pipeline.config import DEFAULT_DB_POOL_MAX, DEFAULT_DB_POOL_MIN, Settings

    settings = Settings.from_env(env={})
    assert settings.db_pool_min == DEFAULT_DB_POOL_MIN == 2
    assert settings.db_pool_max == DEFAULT_DB_POOL_MAX == 18
    # The sizing invariant the README documents: a pool smaller than the
    # concurrent checkouts makes callers wait and then raise PoolTimeout.
    assert settings.db_pool_max > 12


def test_db_pool_env_overrides():
    from pipeline.config import Settings

    settings = Settings.from_env(env={"DB_POOL_MIN": "1", "DB_POOL_MAX": "32"})
    assert settings.db_pool_min == 1
    assert settings.db_pool_max == 32


def test_memory_envelope_settings_default_to_the_s_e_envelope():
    from pipeline.config import (
        DEFAULT_FETCH_CHUNK_BYTES,
        DEFAULT_FETCH_TRANSFER_CONCURRENCY,
        DEFAULT_GDAL_CACHEMAX_MB,
    )

    settings = Settings.from_env(env={})
    assert settings.gdal_cachemax_mb == DEFAULT_GDAL_CACHEMAX_MB == 64
    assert settings.fetch_chunk_bytes == DEFAULT_FETCH_CHUNK_BYTES == 8 * 1024 * 1024
    assert settings.fetch_transfer_concurrency == DEFAULT_FETCH_TRANSFER_CONCURRENCY == 4


def test_memory_envelope_settings_read_their_env_names():
    settings = Settings.from_env(
        env={
            "GDAL_CACHEMAX": "128",
            "FETCH_CHUNK_BYTES": "16777216",
            "FETCH_TRANSFER_CONCURRENCY": "2",
        }
    )
    assert settings.gdal_cachemax_mb == 128
    assert settings.fetch_chunk_bytes == 16 * 1024 * 1024
    assert settings.fetch_transfer_concurrency == 2


def test_hardware_profiles_file_setting():
    """K-1: unset means the repo checkout's infra/hardware-profiles/local.json."""
    assert Settings.from_env(env={}).process_hardware_profiles_file is None
    settings = Settings.from_env(env={"PROCESS_HARDWARE_PROFILES_FILE": "/app/share/hp.json"})
    assert settings.process_hardware_profiles_file == "/app/share/hp.json"


def test_worker_concurrency_defaults_to_the_settled_split():
    """M3-D (spec §7 decision 2): 12 slots total, 4 of them for the bytes queue."""
    from pipeline.config import (
        DEFAULT_FLOW_STATS_FLUSH_SECONDS,
        DEFAULT_WORKER_BYTES_CONCURRENCY,
        DEFAULT_WORKER_CONCURRENCY,
        Settings,
    )

    settings = Settings.from_env(env={})
    assert settings.worker_concurrency == DEFAULT_WORKER_CONCURRENCY == 12
    assert settings.worker_bytes_concurrency == DEFAULT_WORKER_BYTES_CONCURRENCY == 4
    assert settings.default_queue_concurrency == 8
    assert settings.flow_stats_flush_seconds == DEFAULT_FLOW_STATS_FLUSH_SECONDS == 2.0
    # The README invariant M3-B documented: the pool clears the slots + ticks.
    assert settings.db_pool_max >= settings.worker_concurrency + 6


def test_worker_concurrency_reads_its_env_names():
    settings = Settings.from_env(
        env={
            "WORKER_CONCURRENCY": "6",
            "WORKER_BYTES_CONCURRENCY": "2",
            "FLOW_STATS_FLUSH_SECONDS": "0.5",
        }
    )
    assert settings.worker_concurrency == 6
    assert settings.worker_bytes_concurrency == 2
    assert settings.default_queue_concurrency == 4
    assert settings.flow_stats_flush_seconds == 0.5


def test_worker_concurrency_rejects_an_impossible_split():
    import pytest

    with pytest.raises(ValueError, match="WORKER_BYTES_CONCURRENCY"):
        Settings.from_env(env={"WORKER_CONCURRENCY": "4", "WORKER_BYTES_CONCURRENCY": "4"})
    with pytest.raises(ValueError, match="WORKER_BYTES_CONCURRENCY"):
        Settings.from_env(env={"WORKER_BYTES_CONCURRENCY": "0"})
    with pytest.raises(ValueError, match="WORKER_CONCURRENCY"):
        Settings.from_env(env={"WORKER_CONCURRENCY": "0"})
    with pytest.raises(ValueError, match="FLOW_STATS_FLUSH_SECONDS"):
        Settings.from_env(env={"FLOW_STATS_FLUSH_SECONDS": "0"})


def test_sizing_warnings_flag_an_undersized_pool():
    from pipeline.config import sizing_warnings

    assert sizing_warnings(Settings.from_env(env={})) == []
    warnings = sizing_warnings(Settings.from_env(env={"DB_POOL_MAX": "10"}))
    assert len(warnings) == 1
    assert "DB_POOL_MAX" in warnings[0].message
    assert warnings[0].extra == {"db_pool_max": 10, "worker_concurrency": 12, "required": 18}
    # K-4: the watcher and cancel listener are two more pool users.
    assert len(sizing_warnings(Settings.from_env(env={"DB_POOL_MAX": "17"}))) == 1


# ---------------------------------------------------------------------------
# C-2: the scanner, the scan drain and the Docker Hub credential
# ---------------------------------------------------------------------------


def test_c2_settings_defaults():
    s = Settings.from_env({})
    assert s.image_scanner_image == "stac-higher-image-scanner:local"
    # No scanner network in code: a deployment that has not decided on
    # scanner egress gets scans that fail, never scans on the default bridge.
    assert s.process_scanner_network == "none"
    assert s.image_scanner_db_update is True
    assert s.grype_db_update_url is None
    assert s.registry_dockerhub_user is None and s.registry_dockerhub_token is None
    assert s.image_scan_concurrency == 1


def test_c2_settings_parse_and_blank_means_unset():
    s = Settings.from_env(
        {
            "IMAGE_SCANNER_IMAGE": "ghcr.io/org/scanner:20260927",
            "PROCESS_SCANNER_NETWORK": "stac-higher_scanner-egress",
            "IMAGE_SCANNER_DB_UPDATE": "false",
            "GRYPE_DB_UPDATE_URL": " https://mirror.example/listing.json ",
            "REGISTRY_DOCKERHUB_USER": "robot",
            "REGISTRY_DOCKERHUB_TOKEN": "dckr_pat_x",
            "IMAGE_SCAN_CONCURRENCY": "2",
        }
    )
    assert s.image_scanner_image == "ghcr.io/org/scanner:20260927"
    assert s.process_scanner_network == "stac-higher_scanner-egress"
    assert s.image_scanner_db_update is False
    assert s.grype_db_update_url == "https://mirror.example/listing.json"
    assert (s.registry_dockerhub_user, s.registry_dockerhub_token) == ("robot", "dckr_pat_x")
    assert s.image_scan_concurrency == 2
    blank = Settings.from_env(
        {
            "REGISTRY_DOCKERHUB_USER": "  ",
            "GRYPE_DB_UPDATE_URL": "",
            "PROCESS_SCANNER_NETWORK": "",
            "IMAGE_SCANNER_IMAGE": "",
        }
    )
    assert blank.registry_dockerhub_user is None
    assert blank.grype_db_update_url is None
    assert blank.process_scanner_network == "none"
    # Item 4: blank means unset, same as its siblings above -- a deployment
    # passing `${IMAGE_SCANNER_IMAGE:-}` must get the default image, not an
    # empty reference the executor would then refuse to launch.
    assert blank.image_scanner_image == "stac-higher-image-scanner:local"


def test_the_docker_hub_token_never_prints():
    s = Settings.from_env(
        {"REGISTRY_DOCKERHUB_USER": "robot", "REGISTRY_DOCKERHUB_TOKEN": "dckr_pat_x"}
    )
    assert "dckr_pat_x" not in repr(s)


def test_image_scan_concurrency_must_be_positive():
    with pytest.raises(ValueError, match="IMAGE_SCAN_CONCURRENCY"):
        Settings.from_env({"IMAGE_SCAN_CONCURRENCY": "0"})


def test_cube_maintenance_defaults_and_overrides():
    from pipeline.config import (
        DEFAULT_CUBE_REPO_WARN_BYTES,
        DEFAULT_CUBE_SNAPSHOT_RETENTION_SECONDS,
    )

    settings = Settings.from_env(env={})
    assert settings.cube_snapshot_retention_seconds == DEFAULT_CUBE_SNAPSHOT_RETENTION_SECONDS
    assert DEFAULT_CUBE_SNAPSHOT_RETENTION_SECONDS == 3600
    assert settings.cube_repo_warn_bytes == DEFAULT_CUBE_REPO_WARN_BYTES == 1024**3
    custom = Settings.from_env(
        env={"CUBE_SNAPSHOT_RETENTION_SECONDS": "7200", "CUBE_REPO_WARN_BYTES": "1000"}
    )
    assert (custom.cube_snapshot_retention_seconds, custom.cube_repo_warn_bytes) == (7200, 1000)
    blank = Settings.from_env(
        env={"CUBE_SNAPSHOT_RETENTION_SECONDS": "", "CUBE_REPO_WARN_BYTES": ""}
    )
    assert blank.cube_snapshot_retention_seconds == 3600


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CUBE_SNAPSHOT_RETENTION_SECONDS", "0"),
        ("CUBE_SNAPSHOT_RETENTION_SECONDS", "299"),
        ("CUBE_REPO_WARN_BYTES", "0"),
    ],
)
def test_cube_maintenance_settings_refuse_dangerous_values(name, value):
    with pytest.raises(ValueError, match=name):
        Settings.from_env(env={name: value})


@pytest.mark.parametrize(
    "env", [{}, {"STAGING_S3_ACCESS_KEY_ID": "", "STAGING_S3_SECRET_ACCESS_KEY": "  "}]
)
def test_staging_s3_keys_unset_or_blank_mean_the_default_chain(env):
    s = Settings.from_env(env=env)
    assert s.staging_s3_access_key is None and s.staging_s3_secret_key is None


@pytest.mark.parametrize(
    "env", [{"STAGING_S3_ACCESS_KEY_ID": "AK"}, {"STAGING_S3_SECRET_ACCESS_KEY": "SK"}]
)
def test_staging_s3_keys_must_be_set_together(env):
    with pytest.raises(
        ValueError, match="STAGING_S3_ACCESS_KEY_ID and STAGING_S3_SECRET_ACCESS_KEY"
    ):
        Settings.from_env(env=env)


def test_explicit_staging_keys_are_kept_and_the_secret_never_prints():
    s = Settings.from_env(
        env={"STAGING_S3_ACCESS_KEY_ID": "AK", "STAGING_S3_SECRET_ACCESS_KEY": "SK-secret"}
    )
    assert (s.staging_s3_access_key, s.staging_s3_secret_key) == ("AK", "SK-secret")
    assert "SK-secret" not in repr(s)


@pytest.mark.parametrize(
    "env", [{}, {"PROCESS_MAX_CREDENTIAL_SECONDS": ""}, {"PROCESS_MAX_CREDENTIAL_SECONDS": " "}]
)
def test_max_credential_seconds_unset_or_blank_is_no_limit(env):
    assert Settings.from_env(env=env).process_max_credential_seconds is None


@pytest.mark.parametrize(("raw", "want"), [("3600", 3600), ("900", 900)])
def test_max_credential_seconds_parses(raw, want):
    s = Settings.from_env(env={"PROCESS_MAX_CREDENTIAL_SECONDS": raw})
    assert s.process_max_credential_seconds == want


@pytest.mark.parametrize("raw", ["0", "-1", "899", "1h", "3600.5"])
def test_max_credential_seconds_refuses_anything_but_an_integer_of_at_least_900(raw):
    with pytest.raises(ValueError, match="PROCESS_MAX_CREDENTIAL_SECONDS"):
        Settings.from_env(env={"PROCESS_MAX_CREDENTIAL_SECONDS": raw})


# -- K-5: PROCESS_EXECUTOR and the Kubernetes executor settings ---------------


def test_process_executor_defaults_to_docker():
    from pipeline.config import DEFAULT_PROCESS_EXECUTOR

    assert Settings.from_env(env={}).process_executor == DEFAULT_PROCESS_EXECUTOR == "docker"
    assert Settings().process_executor == "docker"


def test_process_executor_is_case_and_space_tolerant():
    assert Settings.from_env(env={"PROCESS_EXECUTOR": " Kubernetes "}).process_executor == (
        "kubernetes"
    )
    assert Settings.from_env(env={"PROCESS_EXECUTOR": ""}).process_executor == "docker"


def test_an_unknown_process_executor_fails_startup():
    with pytest.raises(ValueError, match="PROCESS_EXECUTOR") as err:
        Settings.from_env(env={"PROCESS_EXECUTOR": "ecs"})
    assert "docker" in str(err.value) and "kubernetes" in str(err.value)


def test_the_api_url_comes_from_the_in_cluster_variables():
    def url(env):
        return Settings.from_env(env={"PROCESS_EXECUTOR": "kubernetes", **env}).process_k8s_api_url

    in_cluster = {"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"}
    assert url(in_cluster) == "https://10.0.0.1:443"
    assert url({"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "443"}) == (
        "https://[fd00::1]:443"
    )
    assert url({}) is None
    assert url({**in_cluster, "PROCESS_K8S_API_URL": "https://api.example.test:6443"}) == (
        "https://api.example.test:6443"
    )
    assert Settings().process_k8s_api_url is None


@pytest.mark.parametrize("raw", ["http://127.0.0.1:8001", "http://localhost:8001", "http://[::1]:8001"])
def test_plain_http_is_accepted_only_to_loopback(raw):
    env = {"PROCESS_EXECUTOR": "kubernetes", "PROCESS_K8S_API_URL": raw}
    assert Settings.from_env(env=env).process_k8s_api_url == raw


@pytest.mark.parametrize("raw", ["http://10.0.0.1", "ftp://10.0.0.1", "https://", "api:443"])
def test_plain_http_is_refused_except_to_loopback(raw):
    with pytest.raises(ValueError, match="PROCESS_K8S_API_URL"):
        Settings.from_env(env={"PROCESS_EXECUTOR": "kubernetes", "PROCESS_K8S_API_URL": raw})


def test_registry_mirrors_parse():
    def mirrors(raw):
        settings = Settings.from_env(
            env={"PROCESS_EXECUTOR": "kubernetes", "PROCESS_K8S_REGISTRY_MIRRORS": raw}
        )
        return settings.process_k8s_registry_mirrors

    assert mirrors('{"ghcr.io": "mirror.example.test/ghcr/"}') == {
        "ghcr.io": "mirror.example.test/ghcr"
    }
    assert mirrors('{"docker.io": "mirror.example.test/hub", "localhost:5000": "m.test/l"}') == {
        "docker.io": "mirror.example.test/hub",
        "localhost:5000": "m.test/l",
    }
    assert mirrors("") == {}
    assert mirrors(" ") == {}
    assert Settings.from_env(env={}).process_k8s_registry_mirrors == {}


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "not json",
        '{"ghcr.io": 1}',
        '{"https://ghcr.io": "m.test/ghcr"}',
        '{"ghcr.io/x": "m.test/ghcr"}',
        '{"GHCR": "m.test/ghcr"}',
        '{"ghcr.io": "https://m.test/ghcr"}',
        '{"ghcr.io": ""}',
    ],
)
def test_bad_registry_mirrors_fail_startup(raw):
    with pytest.raises(ValueError, match="PROCESS_K8S_REGISTRY_MIRRORS"):
        Settings.from_env(
            env={"PROCESS_EXECUTOR": "kubernetes", "PROCESS_K8S_REGISTRY_MIRRORS": raw}
        )


def test_k8s_settings_default():
    from pipeline.config import (
        DEFAULT_PROCESS_K8S_CA_FILE,
        DEFAULT_PROCESS_K8S_DEFAULT_QUEUE,
        DEFAULT_PROCESS_K8S_NAMESPACE,
        DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT,
        DEFAULT_PROCESS_K8S_TOKEN_FILE,
    )

    s = Settings.from_env(env={})
    assert s.process_k8s_namespace == DEFAULT_PROCESS_K8S_NAMESPACE == "stac-higher-runs"
    assert s.process_k8s_token_file == DEFAULT_PROCESS_K8S_TOKEN_FILE == (
        "/var/run/secrets/kubernetes.io/serviceaccount/token"
    )
    assert s.process_k8s_ca_file == DEFAULT_PROCESS_K8S_CA_FILE == (
        "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    )
    assert s.process_k8s_run_service_account == DEFAULT_PROCESS_K8S_RUN_SERVICE_ACCOUNT == (
        "stac-higher-run"
    )
    assert s.process_k8s_default_queue == DEFAULT_PROCESS_K8S_DEFAULT_QUEUE == "process-runs"


def test_k8s_settings_read_their_env_names():
    s = Settings.from_env(
        env={
            "PROCESS_EXECUTOR": "kubernetes",
            "PROCESS_K8S_NAMESPACE": "runs",
            "PROCESS_K8S_TOKEN_FILE": "/t",
            "PROCESS_K8S_CA_FILE": "/c",
            "PROCESS_K8S_RUN_SERVICE_ACCOUNT": "sa",
            "PROCESS_K8S_DEFAULT_QUEUE": "q",
        }
    )
    assert (
        s.process_k8s_namespace,
        s.process_k8s_token_file,
        s.process_k8s_ca_file,
        s.process_k8s_run_service_account,
        s.process_k8s_default_queue,
    ) == ("runs", "/t", "/c", "sa", "q")



# -- review C9 --------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["Runs", "runs_ns", "-runs", "runs-", "a" * 64, "a.b"])
def test_the_runs_namespace_must_be_a_dns_label(bad):
    with pytest.raises(ValueError, match="PROCESS_K8S_NAMESPACE"):
        Settings.from_env(env={"PROCESS_EXECUTOR": "kubernetes", "PROCESS_K8S_NAMESPACE": bad})


def test_k8s_settings_are_not_read_on_docker():
    """A malformed PROCESS_K8S_* value must not stop a Docker deployment."""
    s = Settings.from_env(env={
        "PROCESS_K8S_NAMESPACE": "Bad_NS",
        "PROCESS_K8S_API_URL": "http://10.0.0.1",
        "PROCESS_K8S_REGISTRY_MIRRORS": "not json",
        "PROCESS_K8S_PRIORITY_CLASSES": "not json",
        "PROCESS_K8S_DEFAULT_DENY_POLICY": "Bad_Name",
    })
    assert s.process_executor == "docker"
    assert s.process_k8s_namespace == "stac-higher-runs"
    assert s.process_k8s_registry_mirrors == {}
    assert dict(s.process_k8s_priority_classes) == {
        "interactive": "interactive", "triggered": "triggered",
    }
    assert s.process_k8s_default_deny_policy == "stac-higher-runs-default-deny"


# -- K-10: PROCESS_K8S_ADMISSION and PROCESS_K8S_SCAN_PLACEMENT --------------------

K8S = {"PROCESS_EXECUTOR": "kubernetes"}
SCAN_PLACEMENT = (
    '{"node_selector":{"stac-higher.io/flavor":"cpu-default"},'
    '"tolerations":[{"key":"stac-higher.io/runs","operator":"Equal","value":"true",'
    '"effect":"NoSchedule"}]}'
)


def test_the_admission_mode_defaults_to_kueue():
    from pipeline.config import DEFAULT_PROCESS_K8S_ADMISSION, PROCESS_K8S_ADMISSIONS

    assert PROCESS_K8S_ADMISSIONS == ("kueue", "postgres")
    assert DEFAULT_PROCESS_K8S_ADMISSION == "kueue"
    assert Settings().process_k8s_admission == "kueue"
    assert Settings.from_env(env=K8S).process_k8s_admission == "kueue"
    assert Settings.from_env(env={**K8S, "PROCESS_K8S_ADMISSION": ""}).process_k8s_admission == (
        "kueue"
    )


def test_postgres_admission_is_read():
    s = Settings.from_env(env={**K8S, "PROCESS_K8S_ADMISSION": "postgres"})
    assert s.process_k8s_admission == "postgres"
    assert s.process_k8s_scan_placement is None


@pytest.mark.parametrize("raw", ["Kueue", "none", " ", " postgres "])
def test_an_unknown_admission_mode_fails_startup(raw):
    with pytest.raises(ValueError, match="PROCESS_K8S_ADMISSION") as err:
        Settings.from_env(env={**K8S, "PROCESS_K8S_ADMISSION": raw})
    assert "kueue" in str(err.value) and "postgres" in str(err.value)


def test_the_scan_placement_is_parsed_in_postgres_mode():
    from pipeline.process.hardware import KubernetesBackend

    s = Settings.from_env(env={
        **K8S, "PROCESS_K8S_ADMISSION": "postgres", "PROCESS_K8S_SCAN_PLACEMENT": SCAN_PLACEMENT,
    })
    assert s.process_k8s_scan_placement == KubernetesBackend(
        node_selector={"stac-higher.io/flavor": "cpu-default"},
        tolerations=({
            "key": "stac-higher.io/runs", "operator": "Equal", "value": "true",
            "effect": "NoSchedule",
        },),
    )
    blank = Settings.from_env(env={
        **K8S, "PROCESS_K8S_ADMISSION": "postgres", "PROCESS_K8S_SCAN_PLACEMENT": " ",
    })
    assert blank.process_k8s_scan_placement is None


def test_a_scan_placement_in_kueue_mode_fails_startup():
    with pytest.raises(ValueError, match="PROCESS_K8S_SCAN_PLACEMENT") as err:
        Settings.from_env(env={**K8S, "PROCESS_K8S_SCAN_PLACEMENT": SCAN_PLACEMENT})
    assert "PROCESS_K8S_ADMISSION" in str(err.value)


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"queue": "process-runs"}',
        '{"capacity": 1}',
        '{"extended_resources": {}}',
        '{"tolerations": [{"key": "x", "operator": "Like"}]}',
        '{"tolerations": [{"key": "x", "colour": "red"}]}',
        '{"node_selector": {"a": 1}}',
        '{"runtime_class": ""}',
    ],
)
def test_a_bad_scan_placement_fails_startup(raw):
    with pytest.raises(ValueError, match="PROCESS_K8S_SCAN_PLACEMENT"):
        Settings.from_env(env={
            **K8S, "PROCESS_K8S_ADMISSION": "postgres", "PROCESS_K8S_SCAN_PLACEMENT": raw,
        })


def test_the_admission_settings_are_not_read_on_docker():
    s = Settings.from_env(env={"PROCESS_K8S_ADMISSION": "bogus",
                               "PROCESS_K8S_SCAN_PLACEMENT": "not json"})
    assert s.process_k8s_admission == "kueue"
    assert s.process_k8s_scan_placement is None


# -- R-12: PROCESS_K8S_PRIORITY_CLASSES and PROCESS_K8S_DEFAULT_DENY_POLICY ---------

DEFAULT_CLASSES = {"interactive": "interactive", "triggered": "triggered"}


def test_priority_classes_default_to_the_logical_names():
    from pipeline.config import DEFAULT_PROCESS_K8S_PRIORITY_CLASSES

    assert dict(DEFAULT_PROCESS_K8S_PRIORITY_CLASSES) == DEFAULT_CLASSES
    with pytest.raises(TypeError):
        DEFAULT_PROCESS_K8S_PRIORITY_CLASSES["interactive"] = "x"  # type: ignore[index]
    assert dict(Settings().process_k8s_priority_classes) == DEFAULT_CLASSES
    assert dict(Settings.from_env(env=K8S).process_k8s_priority_classes) == DEFAULT_CLASSES
    blank = Settings.from_env(env={**K8S, "PROCESS_K8S_PRIORITY_CLASSES": ""})
    assert dict(blank.process_k8s_priority_classes) == DEFAULT_CLASSES


def test_priority_classes_are_read():
    s = Settings.from_env(env={
        **K8S,
        "PROCESS_K8S_PRIORITY_CLASSES":
            '{"interactive":"second-runs-interactive","triggered":"second-runs-triggered"}',
    })
    assert dict(s.process_k8s_priority_classes) == {
        "interactive": "second-runs-interactive", "triggered": "second-runs-triggered",
    }


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '["interactive", "triggered"]',
        '{"interactive": "a"}',
        '{"interactive": "a", "triggered": "b", "urgent": "c"}',
        '{"interactive": 1, "triggered": "b"}',
        '{"interactive": "", "triggered": "b"}',
        '{"interactive": "Interactive", "triggered": "b"}',
        '{"interactive": "' + "a" * 64 + '", "triggered": "b"}',
    ],
)
def test_bad_priority_classes_fail_startup(raw):
    with pytest.raises(ValueError, match="PROCESS_K8S_PRIORITY_CLASSES"):
        Settings.from_env(env={**K8S, "PROCESS_K8S_PRIORITY_CLASSES": raw})


def test_priority_classes_in_postgres_mode_fail_startup():
    with pytest.raises(ValueError, match="PROCESS_K8S_PRIORITY_CLASSES") as err:
        Settings.from_env(env={
            **K8S, "PROCESS_K8S_ADMISSION": "postgres",
            "PROCESS_K8S_PRIORITY_CLASSES": '{"interactive":"a","triggered":"b"}',
        })
    assert "PROCESS_K8S_ADMISSION" in str(err.value)


def test_the_default_deny_policy_name_is_read():
    from pipeline.config import DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY

    assert DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY == "stac-higher-runs-default-deny"
    assert Settings.from_env(env=K8S).process_k8s_default_deny_policy == (
        DEFAULT_PROCESS_K8S_DEFAULT_DENY_POLICY
    )
    custom = Settings.from_env(env={**K8S, "PROCESS_K8S_DEFAULT_DENY_POLICY": "other-deny"})
    assert custom.process_k8s_default_deny_policy == "other-deny"
    with pytest.raises(ValueError, match="PROCESS_K8S_DEFAULT_DENY_POLICY"):
        Settings.from_env(env={**K8S, "PROCESS_K8S_DEFAULT_DENY_POLICY": "Bad_Name"})


def test_gc_collect_and_backlog_settings_defaults_and_env():
    from pipeline.config import Settings

    s = Settings.from_env({})
    knobs = (s.gc_collect_marks, s.gc_collect_list_concurrency, s.gc_collect_tick_budget_seconds)
    assert knobs == (10000, 8, 240)
    assert (s.gc_backlog_alert_marks, s.gc_backlog_alert_seconds) == (1000, 3600)
    s = Settings.from_env(
        {
            "GC_COLLECT_MARKS": "500",
            "GC_COLLECT_LIST_CONCURRENCY": "2",
            "GC_COLLECT_TICK_BUDGET_SECONDS": "30",
            "GC_BACKLOG_ALERT_MARKS": "5",
            "GC_BACKLOG_ALERT_SECONDS": "60",
        }
    )
    knobs = (s.gc_collect_marks, s.gc_collect_list_concurrency, s.gc_collect_tick_budget_seconds)
    assert knobs == (500, 2, 30)
    assert (s.gc_backlog_alert_marks, s.gc_backlog_alert_seconds) == (5, 60)


def test_dispatch_give_up_seconds_default_env_and_lower_bound():
    """#252: the dispatcher's retry budget before a change is stored."""
    import pytest

    from pipeline.config import Settings

    assert Settings.from_env({}).dispatch_give_up_seconds == 3600
    assert Settings.from_env({"DISPATCH_GIVE_UP_SECONDS": "600"}).dispatch_give_up_seconds == 600
    assert Settings.from_env({"DISPATCH_GIVE_UP_SECONDS": ""}).dispatch_give_up_seconds == 3600
    with pytest.raises(ValueError, match="DISPATCH_GIVE_UP_SECONDS must be >= 60"):
        Settings.from_env({"DISPATCH_GIVE_UP_SECONDS": "59"})


# --- #224: job timeouts and the stall windows they must stay under ----------


def test_job_timeout_defaults_sit_below_every_stall_window():
    settings = Settings.from_env(env={})
    assert settings.job_timeout_seconds == DEFAULT_JOB_TIMEOUT_SECONDS
    assert settings.transfer_job_timeout_seconds == DEFAULT_TRANSFER_JOB_TIMEOUT_SECONDS
    assert settings.process_job_timeout_seconds == DEFAULT_PROCESS_JOB_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("timeout_var", "timeout", "stall_var"),
    [
        ("JOB_TIMEOUT_SECONDS", "800", "WEBHOOK_STALL_SECONDS"),
        ("TRANSFER_JOB_TIMEOUT_SECONDS", "1700", "INGEST_FETCH_STALL_SECONDS"),
        ("PROCESS_JOB_TIMEOUT_SECONDS", "3500", "PROCESS_RUN_STALL_SECONDS"),
    ],
)
def test_a_timeout_too_close_to_its_stall_window_fails_startup(timeout_var, timeout, stall_var):
    with pytest.raises(ValueError, match=rf"{timeout_var} \({timeout}\).*{stall_var}"):
        Settings.from_env(env={timeout_var: timeout})


@pytest.mark.parametrize(
    "stall_var",
    [
        "INGEST_FETCH_STALL_SECONDS",
        "INGEST_STORED_STALL_SECONDS",
        "DELIVERY_STALL_SECONDS",
        "FINALIZE_STALE_SECONDS",
    ],
)
def test_narrowing_any_transfer_stall_window_below_the_timeout_fails_startup(stall_var):
    """Every sweep that re-drives a transfer's rows is checked, not just one."""
    with pytest.raises(ValueError, match=rf"TRANSFER_JOB_TIMEOUT_SECONDS.*{stall_var}"):
        Settings.from_env(env={stall_var: "600"})


def test_widening_a_window_and_its_timeout_together_is_accepted():
    settings = Settings.from_env(
        env={"PROCESS_RUN_STALL_SECONDS": "7200", "PROCESS_JOB_TIMEOUT_SECONDS": "7080"}
    )
    assert settings.process_job_timeout_seconds == 7080  # exactly the margin below


@pytest.mark.parametrize("bad", ["0", "-5", "ten"])
def test_a_job_timeout_must_be_a_positive_whole_number(bad):
    with pytest.raises(ValueError, match="JOB_TIMEOUT_SECONDS must be a whole number"):
        Settings.from_env(env={"JOB_TIMEOUT_SECONDS": bad})

def test_queue_retention_settings_defaults_and_env():
    from pipeline.config import (
        DEFAULT_QUEUE_DELETE_JOBS,
        DEFAULT_QUEUE_FAILED_RETENTION_HOURS,
        DEFAULT_QUEUE_RETENTION_HOURS,
        Settings,
    )

    s = Settings.from_env({})
    assert (s.queue_delete_jobs, s.queue_retention_hours, s.queue_failed_retention_hours) == (
        DEFAULT_QUEUE_DELETE_JOBS,
        DEFAULT_QUEUE_RETENTION_HOURS,
        DEFAULT_QUEUE_FAILED_RETENTION_HOURS,
    ) == ("successful", 24, 720)
    s = Settings.from_env(
        {
            "QUEUE_DELETE_JOBS": "never",
            "QUEUE_RETENTION_HOURS": "6",
            "QUEUE_FAILED_RETENTION_HOURS": "0",
        }
    )
    assert (s.queue_delete_jobs, s.queue_retention_hours, s.queue_failed_retention_hours) == (
        "never",
        6,
        0,
    )


def test_queue_delete_jobs_rejects_an_unknown_condition():
    import pytest

    from pipeline.config import Settings

    with pytest.raises(ValueError, match="QUEUE_DELETE_JOBS"):
        Settings.from_env({"QUEUE_DELETE_JOBS": "sometimes"})


# --- #329: health thresholds --------------------------------------------------


def test_health_threshold_defaults():
    settings = Settings.from_env(env={})
    assert settings.health_heartbeat_stale_seconds == 300
    assert settings.health_slot_grace_seconds == 300


def test_health_thresholds_are_read_from_the_environment():
    settings = Settings.from_env(
        env={"HEALTH_HEARTBEAT_STALE_SECONDS": "120", "HEALTH_SLOT_GRACE_SECONDS": "60"}
    )
    assert settings.health_heartbeat_stale_seconds == 120  # the floor itself
    assert settings.health_slot_grace_seconds == 60


@pytest.mark.parametrize(
    ("name", "bad", "floor"),
    [
        ("HEALTH_HEARTBEAT_STALE_SECONDS", "119", 120),
        ("HEALTH_HEARTBEAT_STALE_SECONDS", "0", 120),
        ("HEALTH_HEARTBEAT_STALE_SECONDS", "soon", 120),
        ("HEALTH_SLOT_GRACE_SECONDS", "59", 60),
        ("HEALTH_SLOT_GRACE_SECONDS", "-1", 60),
    ],
)
def test_a_health_threshold_below_its_floor_fails_startup(name, bad, floor):
    """One late heartbeat tick, or one slow cancellation, must not restart
    the pod."""
    with pytest.raises(ValueError, match=rf"{name} must be a whole number >= {floor}"):
        Settings.from_env(env={name: bad})
