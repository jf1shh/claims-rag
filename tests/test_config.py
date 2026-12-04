import pytest

from config import Settings


def test_given_remote_reranker_then_settings_are_parsed():
    settings = Settings.from_env({
        "RERANK_PROVIDER": "remote",
        "RERANK_ENDPOINT": "https://reranker.internal",
        "RERANK_CANDIDATE_POOL": "75",
        "RERANK_TIMEOUT_SECONDS": "7",
        "RERANK_API_KEY": "secret",
    })
    assert settings.rerank_provider == "remote"
    assert settings.rerank_endpoint == "https://reranker.internal"
    assert settings.rerank_candidate_pool == 75
    assert settings.rerank_timeout_seconds == 7
    assert settings.rerank_api_key == "secret"



def test_rerank_batching_defaults_are_safe():
    settings = Settings.from_env({})
    assert settings.rerank_batching_enabled is True
    assert settings.rerank_batch_max_wait_ms == 5
    assert settings.rerank_batch_max_requests == 16
    assert settings.rerank_batch_max_pairs == 256
    assert settings.rerank_inference_batch_size == 16
    assert settings.rerank_batch_max_pending == 1024


def test_rerank_batching_overrides_are_parsed():
    settings = Settings.from_env({
        "RERANK_BATCHING_ENABLED": "false",
        "RERANK_BATCH_MAX_WAIT_MS": "8",
        "RERANK_BATCH_MAX_REQUESTS": "4",
        "RERANK_BATCH_MAX_PAIRS": "64",
        "RERANK_INFERENCE_BATCH_SIZE": "16",
        "RERANK_BATCH_MAX_PENDING": "32",
        "RERANK_CANDIDATE_POOL": "50",
    })
    assert settings.rerank_batching_enabled is False
    assert settings.rerank_batch_max_wait_ms == 8
    assert settings.rerank_batch_max_requests == 4
    assert settings.rerank_batch_max_pairs == 64
    assert settings.rerank_inference_batch_size == 16
    assert settings.rerank_batch_max_pending == 32


def test_rerank_batching_numeric_settings_reject_non_positive_values():
    for name in (
        "RERANK_BATCH_MAX_WAIT_MS",
        "RERANK_BATCH_MAX_REQUESTS",
        "RERANK_BATCH_MAX_PAIRS",
        "RERANK_INFERENCE_BATCH_SIZE",
        "RERANK_BATCH_MAX_PENDING",
    ):
        with pytest.raises(ValueError, match=name):
            Settings.from_env({name: "0"})


def test_rerank_batch_pairs_must_cover_candidate_pool():
    settings = Settings.from_env({"RERANK_BATCH_MAX_PAIRS": "8", "RERANK_CANDIDATE_POOL": "15"})
    with pytest.raises(ValueError, match="RERANK_BATCH_MAX_PAIRS"):
        settings.validate_for_environment()
    settings = Settings.from_env({"RERANK_PROVIDER": "remote"})
    with pytest.raises(ValueError, match="RERANK_ENDPOINT"):
        settings.validate_for_environment()


def test_given_invalid_reranker_provider_then_validation_fails():
    settings = Settings.from_env({"RERANK_PROVIDER": "cpu"})
    with pytest.raises(ValueError, match="RERANK_PROVIDER"):
        settings.validate_for_environment()


def test_rerank_max_concurrency_defaults_and_parses():
    assert Settings.from_env({}).rerank_max_concurrency == 2
    assert Settings.from_env({"RERANK_MAX_CONCURRENCY": "4"}).rerank_max_concurrency == 4


def test_rerank_max_concurrency_rejects_non_positive():
    with pytest.raises(ValueError, match="RERANK_MAX_CONCURRENCY"):
        Settings.from_env({"RERANK_MAX_CONCURRENCY": "0"})


def test_rerank_device_defaults_to_auto_and_parses():
    assert Settings.from_env({}).rerank_device == "auto"
    assert Settings.from_env({"RERANK_DEVICE": " CUDA "}).rerank_device == "cuda"
    assert Settings.from_env({"RERANK_DEVICE": ""}).rerank_device == "auto"


def test_postgres_vector_search_mode_defaults_overrides_and_validation():
    default = Settings.from_env({})
    assert default.postgres_vector_search_mode == "exact"
    assert default.postgres_hnsw_candidates == 100
    hnsw = Settings.from_env({"POSTGRES_VECTOR_SEARCH_MODE": " HNSW ", "POSTGRES_HNSW_CANDIDATES": "250"})
    assert hnsw.postgres_vector_search_mode == "hnsw"
    assert hnsw.postgres_hnsw_candidates == 250
    hnsw.validate_for_environment()
    bad_mode = Settings.from_env({"POSTGRES_VECTOR_SEARCH_MODE": "ivfflat"})
    with pytest.raises(ValueError, match="POSTGRES_VECTOR_SEARCH_MODE"):
        bad_mode.validate_for_environment()
    with pytest.raises(ValueError, match="POSTGRES_HNSW_CANDIDATES"):
        Settings.from_env({"POSTGRES_HNSW_CANDIDATES": "0"})


def test_rerank_device_rejects_unknown_value():
    settings = Settings.from_env({"RERANK_DEVICE": "rocm"})  # ROCm cards are "cuda" to torch
    with pytest.raises(ValueError, match="RERANK_DEVICE"):
        settings.validate_for_environment()


def test_given_empty_development_environment_then_local_defaults_are_explicit():
    settings = Settings.from_env({"APP_ENV": "development"})
    assert settings.app_env == "development"
    assert settings.simulation_mode is True
    assert settings.max_top_k > 0
    assert settings.rag_db_path.name == "rag_store.db"


def test_given_production_without_required_provider_configuration_then_validation_fails():
    settings = Settings.from_env(
        {
            "APP_ENV": "production",
            "LLM_PROVIDER": "openai-compatible",
            "SIMULATION_MODE": "false",
            "CORS_ORIGINS": "https://claims.example.com",
            "LLM_BASE_URL": "",
            # A real auth provider, so validation reaches the LLM check rather
            # than failing first on the development-provider-in-production rule.
            "AUTH_PROVIDERS": "oidc",
            "OIDC_ISSUER": "https://idp.example.com",
            "OIDC_CLIENT_ID": "app-1",
        }
    )
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        settings.validate_for_environment()


def test_given_malformed_cors_origins_then_validation_fails():
    settings = Settings.from_env(
        {"APP_ENV": "production", "SIMULATION_MODE": "false", "CORS_ORIGINS": "not-a-url"}
    )
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        settings.validate_for_environment()


def test_given_invalid_integer_setting_then_parsing_fails():
    with pytest.raises(ValueError, match="MAX_TOP_K"):
        Settings.from_env({"MAX_TOP_K": "zero"})


def test_given_invalid_ingestion_mode_then_validation_fails():
    settings = Settings.from_env({"INGESTION_MODE": "batch"})
    with pytest.raises(ValueError, match="INGESTION_MODE"):
        settings.validate_for_environment()


def test_given_async_ingestion_mode_then_parsed():
    settings = Settings.from_env({"INGESTION_MODE": "async"})
    assert settings.ingestion_mode == "async"
    assert settings.jobs_db_path.name == "jobs.db"


def test_given_sqs_queue_provider_without_url_then_validation_fails():
    settings = Settings.from_env({"QUEUE_PROVIDER": "sqs"})
    with pytest.raises(ValueError, match="SQS_QUEUE_URL"):
        settings.validate_for_environment()


def test_given_sqs_visibility_timeout_then_parsed():
    settings = Settings.from_env({"SQS_VISIBILITY_TIMEOUT_SECONDS": "90"})
    assert settings.sqs_visibility_timeout_seconds == 90


def test_given_default_sqs_visibility_timeout_then_sixty_seconds():
    settings = Settings.from_env({})
    assert settings.sqs_visibility_timeout_seconds == 60


def test_given_sqs_visibility_timeout_out_of_range_then_validation_fails():
    settings = Settings.from_env({"SQS_VISIBILITY_TIMEOUT_SECONDS": "5"})
    with pytest.raises(ValueError, match="SQS_VISIBILITY_TIMEOUT_SECONDS"):
        settings.validate_for_environment()


def test_given_sqs_visibility_timeout_above_sqs_max_then_validation_fails():
    settings = Settings.from_env({"SQS_VISIBILITY_TIMEOUT_SECONDS": "50000"})
    with pytest.raises(ValueError, match="SQS_VISIBILITY_TIMEOUT_SECONDS"):
        settings.validate_for_environment()


def test_given_auth_providers_when_parsed_then_comma_separated_and_lowercased():
    settings = Settings.from_env({"AUTH_PROVIDERS": "OIDC, service-accounts"})
    assert settings.auth_providers == ("oidc", "service-accounts")


def test_given_unknown_auth_provider_then_validation_fails():
    settings = Settings.from_env({"AUTH_PROVIDERS": "magic"})
    with pytest.raises(ValueError, match="AUTH_PROVIDERS"):
        settings.validate_for_environment()


def test_given_empty_auth_providers_then_validation_fails():
    settings = Settings.from_env({"AUTH_PROVIDERS": ""})
    with pytest.raises(ValueError, match="AUTH_PROVIDERS"):
        settings.validate_for_environment()


def test_given_oidc_without_issuer_then_validation_fails():
    settings = Settings.from_env({"AUTH_PROVIDERS": "oidc", "OIDC_CLIENT_ID": "app-1"})
    with pytest.raises(ValueError, match="OIDC_ISSUER"):
        settings.validate_for_environment()


def test_given_oidc_without_client_id_then_validation_fails():
    settings = Settings.from_env({"AUTH_PROVIDERS": "oidc", "OIDC_ISSUER": "https://idp.example.com"})
    with pytest.raises(ValueError, match="OIDC_CLIENT_ID"):
        settings.validate_for_environment()


def test_given_service_accounts_without_file_then_validation_fails():
    settings = Settings.from_env({"AUTH_PROVIDERS": "service-accounts"})
    with pytest.raises(ValueError, match="SERVICE_ACCOUNTS_FILE"):
        settings.validate_for_environment()


def test_given_production_with_development_auth_then_validation_fails():
    settings = Settings.from_env(
        {
            "APP_ENV": "production",
            "SIMULATION_MODE": "false",
            "CORS_ORIGINS": "https://claims.example.com",
            "AUTH_PROVIDERS": "development",
        }
    )
    with pytest.raises(ValueError, match="AUTH_PROVIDERS"):
        settings.validate_for_environment()


_PRODUCTION_ENV = {
    "APP_ENV": "production",
    "SIMULATION_MODE": "false",
    "CORS_ORIGINS": "https://claims.example.com",
    "AUTH_PROVIDERS": "oidc",
    "OIDC_ISSUER": "https://idp.example.com",
    "OIDC_CLIENT_ID": "app-1",
    "VECTOR_STORE": "postgres",
    "POSTGRES_DSN": "postgresql://claims@db.internal/claims",
    "OBJECT_STORAGE_PROVIDER": "s3",
    "OBJECT_STORAGE_BUCKET": "claims-documents",
    "STATE_STORE": "postgres",
}


def test_given_production_with_oidc_auth_then_validation_passes():
    settings = Settings.from_env(_PRODUCTION_ENV)
    settings.validate_for_environment()
    assert settings.auth_providers == ("oidc",)
    assert settings.production_allow_local_state is False


def test_given_production_with_sqlite_vector_store_then_validation_fails():
    env = {k: v for k, v in _PRODUCTION_ENV.items() if k != "VECTOR_STORE"}
    with pytest.raises(ValueError, match="VECTOR_STORE must be postgres in production"):
        Settings.from_env(env).validate_for_environment()


def test_given_production_with_filesystem_object_storage_then_validation_fails():
    env = {k: v for k, v in _PRODUCTION_ENV.items() if not k.startswith("OBJECT_STORAGE")}
    with pytest.raises(ValueError, match="OBJECT_STORAGE_PROVIDER must be s3 in production"):
        Settings.from_env(env).validate_for_environment()


def test_given_production_with_local_state_store_then_validation_fails():
    env = {k: v for k, v in _PRODUCTION_ENV.items() if k != "STATE_STORE"}
    with pytest.raises(ValueError, match="STATE_STORE must be postgres in production"):
        Settings.from_env(env).validate_for_environment()


def test_given_production_async_ingestion_on_the_in_process_queue_then_validation_fails():
    settings = Settings.from_env({**_PRODUCTION_ENV, "INGESTION_MODE": "async"})
    with pytest.raises(ValueError, match="QUEUE_PROVIDER must be sqs"):
        settings.validate_for_environment()


def test_given_production_async_ingestion_on_sqs_then_validation_passes():
    Settings.from_env(
        {
            **_PRODUCTION_ENV,
            "INGESTION_MODE": "async",
            "QUEUE_PROVIDER": "sqs",
            "SQS_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/ingest",
        }
    ).validate_for_environment()


def test_given_production_sync_ingestion_then_the_in_process_queue_is_accepted():
    # Sync ingestion never enqueues, so the unused default queue is not a risk.
    settings = Settings.from_env(_PRODUCTION_ENV)
    assert settings.ingestion_mode == "sync"
    assert settings.queue_provider == "in-process"
    settings.validate_for_environment()


def test_given_production_with_explicit_local_state_override_then_validation_passes():
    env = {
        k: v
        for k, v in _PRODUCTION_ENV.items()
        if k not in {"VECTOR_STORE", "POSTGRES_DSN", "STATE_STORE"} and not k.startswith("OBJECT_STORAGE")
    }
    settings = Settings.from_env({**env, "INGESTION_MODE": "async", "PRODUCTION_ALLOW_LOCAL_STATE": "true"})
    settings.validate_for_environment()
    assert settings.production_allow_local_state is True


def test_given_staging_with_local_state_then_validation_passes():
    # The rule is production-only: staging and development keep the local profile.
    Settings.from_env({"APP_ENV": "staging"}).validate_for_environment()


def test_given_claim_acls_file_when_parsed_then_path_is_configured():
    settings = Settings.from_env({"CLAIM_ACLS_FILE": "./claim-acls.json"})
    assert settings.claim_acls_file is not None
    assert settings.claim_acls_file.name == "claim-acls.json"


def test_given_no_claim_acls_file_then_open_policy_is_the_default():
    settings = Settings.from_env({"APP_ENV": "development"})
    assert settings.claim_acls_file is None


def test_given_audit_log_path_when_parsed_then_path_is_configured():
    settings = Settings.from_env({"AUDIT_LOG_PATH": "./logs/audit.jsonl"})
    assert settings.audit_log_path.name == "audit.jsonl"
    assert settings.audit_log_path.parent.name == "logs"


def test_given_no_audit_log_path_then_repo_root_default_is_used():
    settings = Settings.from_env({"APP_ENV": "development"})
    assert settings.audit_log_path.name == "audit.log.jsonl"


def test_given_rate_limit_settings_when_parsed_then_values_are_configured():
    settings = Settings.from_env({"RATE_LIMIT_MAX_REQUESTS": "25", "RATE_LIMIT_WINDOW_SECONDS": "5"})
    assert settings.rate_limit_max_requests == 25
    assert settings.rate_limit_window_seconds == 5.0


def test_given_no_rate_limit_settings_then_sane_defaults_are_used():
    settings = Settings.from_env({"APP_ENV": "development"})
    assert settings.rate_limit_max_requests == 60
    assert settings.rate_limit_window_seconds == 60.0


def test_given_nonpositive_rate_limit_then_parsing_fails():
    with pytest.raises(ValueError, match="RATE_LIMIT_MAX_REQUESTS"):
        Settings.from_env({"RATE_LIMIT_MAX_REQUESTS": "0"})
    with pytest.raises(ValueError, match="RATE_LIMIT_WINDOW_SECONDS"):
        Settings.from_env({"RATE_LIMIT_WINDOW_SECONDS": "-1"})


def test_given_no_job_retention_setting_then_default_is_30_days():
    settings = Settings.from_env({"APP_ENV": "development"})
    assert settings.job_retention_days == 30


def test_given_job_retention_setting_when_parsed_then_value_is_configured():
    settings = Settings.from_env({"JOB_RETENTION_DAYS": "7"})
    assert settings.job_retention_days == 7


def test_given_nonpositive_job_retention_then_parsing_fails():
    with pytest.raises(ValueError, match="JOB_RETENTION_DAYS"):
        Settings.from_env({"JOB_RETENTION_DAYS": "0"})
    with pytest.raises(ValueError, match="JOB_RETENTION_DAYS"):
        Settings.from_env({"JOB_RETENTION_DAYS": "-1"})


def test_given_stage_models_when_parsed_then_catalog_is_configured():
    s = Settings.from_env({
        "PLANNING_MODEL": "fast-plan",
        "SYNTHESIS_MODEL": "domain-v2",
        "EVAL_MODEL": "judge-1",
        "LLM_API_KEY": "sk-test",
        "LLM_PLAN_TIMEOUT_SECONDS": "3",
        "LLM_SYNTHESIS_TIMEOUT_SECONDS": "90",
        "MODEL_CACHE_TTL_SECONDS": "20",
    })
    assert s.planning_model == "fast-plan"
    assert s.synthesis_model == "domain-v2"
    assert s.eval_model == "judge-1"
    assert s.llm_api_key == "sk-test"
    assert s.llm_plan_timeout_seconds == 3
    assert s.llm_synthesis_timeout_seconds == 90
    assert s.model_cache_ttl_seconds == 20


def test_given_no_stage_models_then_defaults_fall_back_to_single_model():
    s = Settings.from_env({"LLM_MODEL": "fallback-model"})
    assert s.planning_model is None
    assert s.synthesis_model is None
    assert s.eval_model is None
    assert s.llm_api_key is None
    assert s.llm_synthesis_timeout_seconds == 120
    assert s.llm_plan_timeout_seconds == 5
    assert s.llm_check_timeout_seconds == 30
    assert s.chat_deadline_seconds == 180
    assert s.model_cache_ttl_seconds == 10


def test_given_chat_deadline_settings_when_parsed_then_configured():
    s = Settings.from_env({
        "LLM_CHECK_TIMEOUT_SECONDS": "15",
        "CHAT_DEADLINE_SECONDS": "90",
    })
    assert s.llm_check_timeout_seconds == 15
    assert s.chat_deadline_seconds == 90


def test_given_nonpositive_chat_deadline_settings_then_parsing_fails():
    with pytest.raises(ValueError, match="LLM_CHECK_TIMEOUT_SECONDS"):
        Settings.from_env({"LLM_CHECK_TIMEOUT_SECONDS": "0"})
    with pytest.raises(ValueError, match="CHAT_DEADLINE_SECONDS"):
        Settings.from_env({"CHAT_DEADLINE_SECONDS": "-1"})


def test_given_context_caps_when_parsed_then_configured():
    s = Settings.from_env({
        "CONTEXT_MAX_CLAIM_CHUNKS": "6",
        "CONTEXT_MAX_GLOBAL_MATCHES": "3",
        "CONTEXT_MAX_PROMPT_CHARS": "50000",
    })
    assert s.context_max_claim_chunks == 6
    assert s.context_max_global_matches == 3
    assert s.context_max_prompt_chars == 50000


def test_given_no_context_caps_then_defaults_used():
    s = Settings.from_env({"APP_ENV": "development"})
    assert s.context_max_claim_chunks == 8
    assert s.context_max_global_matches == 4
    assert s.context_max_prompt_chars == 60000


def test_given_no_postgres_pool_settings_then_defaults_used():
    s = Settings.from_env({})
    assert s.postgres_connect_timeout_seconds == 5
    assert s.postgres_statement_timeout_ms == 30000
    assert s.postgres_pool_max_size == 10
    assert s.postgres_pool_timeout_seconds == 10.0


def test_given_postgres_pool_settings_when_parsed_then_configured():
    s = Settings.from_env({
        "POSTGRES_CONNECT_TIMEOUT_SECONDS": "2",
        "POSTGRES_STATEMENT_TIMEOUT_MS": "5000",
        "POSTGRES_POOL_MAX_SIZE": "20",
        "POSTGRES_POOL_TIMEOUT_SECONDS": "1.5",
    })
    assert s.postgres_connect_timeout_seconds == 2
    assert s.postgres_statement_timeout_ms == 5000
    assert s.postgres_pool_max_size == 20
    assert s.postgres_pool_timeout_seconds == 1.5


def test_postgres_pool_settings_reject_non_positive_values():
    for name in (
        "POSTGRES_CONNECT_TIMEOUT_SECONDS",
        "POSTGRES_STATEMENT_TIMEOUT_MS",
        "POSTGRES_POOL_MAX_SIZE",
    ):
        with pytest.raises(ValueError, match=name):
            Settings.from_env({name: "0"})
    with pytest.raises(ValueError, match="POSTGRES_POOL_TIMEOUT_SECONDS"):
        Settings.from_env({"POSTGRES_POOL_TIMEOUT_SECONDS": "0"})


def test_postgres_statement_timeout_below_minimum_rejected_on_validate():
    settings = Settings.from_env({"POSTGRES_STATEMENT_TIMEOUT_MS": "500"})
    with pytest.raises(ValueError, match="POSTGRES_STATEMENT_TIMEOUT_MS"):
        settings.validate_for_environment()


def test_answerability_gate_defaults_on_and_validates():
    settings = Settings.from_env({})
    assert settings.answerability_gate == "llm" and settings.answerability_threshold == 0.5
    off = Settings.from_env({"ANSWERABILITY_GATE": "OFF", "ANSWERABILITY_THRESHOLD": "0.3"})
    assert off.answerability_gate == "off" and off.answerability_threshold == 0.3
    with pytest.raises(ValueError, match="ANSWERABILITY_GATE"):
        Settings.from_env({"ANSWERABILITY_GATE": "maybe"}).validate_for_environment()
    with pytest.raises(ValueError, match="ANSWERABILITY_THRESHOLD"):
        Settings.from_env({"ANSWERABILITY_THRESHOLD": "1.5"}).validate_for_environment()
