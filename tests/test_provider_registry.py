import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from test_provider import environment
from test_workflow import revised

from archdeck_agent.main import app
from archdeck_agent.provider import ProviderError, ResponsesDraftProvider
from archdeck_agent.provider_registry import (
    create_provider,
    load_provider_configuration,
    provider_receipt,
    provider_status,
    record_provider_success,
)
from archdeck_agent.workflow import evaluate_fixture


def test_default_registry_preserves_dwp_azure_configuration_without_io(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("configuration must not start network I/O")

    monkeypatch.setattr("socket.create_connection", forbidden)
    provider = create_provider(environment())
    assert isinstance(provider, ResponsesDraftProvider)
    assert provider.configuration.provider == "azure_openai"
    assert provider.configuration.base_url.endswith("/openai/v1")
    assert provider.capabilities.structured_output == "native_schema"
    assert not provider.configuration.live_enabled


def test_openai_uses_its_own_key_and_never_falls_back_to_azure():
    config = load_provider_configuration(
        {
            "ARCHDECK_MODEL_PROVIDER": "openai",
            "ARCHDECK_OPENAI_MODEL": "fixture-model",
            "AZURE_OPENAI_API_KEY": "azure-fixture-only",
        }
    )
    assert config.provider == "openai" and config.api_key == "" and not config.configured
    provider = create_provider({"ARCHDECK_MODEL_PROVIDER": "openai"})
    assert provider.configuration.base_url == "https://api.openai.com/v1"


@pytest.mark.parametrize("provider", ["unknown-provider", "module:arbitrary.import"])
def test_unregistered_provider_cannot_trigger_cli_import_or_fallback(provider):
    with pytest.raises(ProviderError, match="unsupported_provider"):
        create_provider({**environment(), "ARCHDECK_MODEL_PROVIDER": provider})


def test_masked_status_has_no_key_endpoint_or_raw_model(monkeypatch):
    from archdeck_agent import provider_registry

    monkeypatch.setattr(provider_registry, "_VERIFIED", {})
    env = environment()
    status = provider_status(env)
    encoded = json.dumps(status)
    assert status["selectedProvider"] == "azure_openai" and status["externalCalls"] == 0
    azure = next(item for item in status["providers"] if item["selected"])
    assert azure["configured"] and azure["verificationStatus"] == "not_verified"
    assert azure["capabilities"]["output_limit"] == "native_tokens"
    for forbidden in ("synthetic-key", "fixture-resource", "fixture-deployment"):
        assert forbidden not in encoded


def test_completed_adapter_evidence_is_bound_to_configuration_and_expires(monkeypatch):
    from archdeck_agent import provider_registry

    monkeypatch.setattr(provider_registry, "_VERIFIED", {})
    clock = [100.0]
    monkeypatch.setattr(provider_registry.time, "monotonic", lambda: clock[0])
    env = environment()
    record_provider_success(load_provider_configuration(env))

    def selected(values):
        return next(item for item in provider_status(values)["providers"] if item["selected"])

    assert selected(env)["verificationStatus"] == "adapter_response_verified"
    assert (
        selected({**env, "AZURE_OPENAI_API_KEY": "changed-fixture"})["verificationStatus"]
        == "not_verified"
    )
    clock[0] = 401.0
    assert selected(env)["verificationStatus"] == "not_verified"


def test_receipt_identifies_pricing_model_by_hash_without_name_or_credentials():
    config = load_provider_configuration(environment())
    receipt = provider_receipt(ResponsesDraftProvider(config))
    assert receipt["modelFingerprint"] == hashlib.sha256(config.model.encode()).hexdigest()
    assert "fixture-deployment" not in json.dumps(receipt)
    assert receipt["provider"] == "azure_openai"


def test_provider_status_api_requires_machine_auth_and_performs_no_external_call(monkeypatch):
    monkeypatch.setenv("ARCHDECK_AGENT_SERVICE_TOKEN", "x" * 40)
    with TestClient(app) as client:
        assert client.get("/internal/providers").status_code == 401
        result = client.get("/internal/providers", headers={"Authorization": "Bearer " + "x" * 40})
    assert result.status_code == 200 and result.json()["externalCalls"] == 0
    assert result.headers["cache-control"] == "no-store"


def test_include_terms_use_casefold_or_match_on_title_and_excerpt(request_fixture):
    result = evaluate_fixture(
        revised(
            request_fixture,
            lambda data: data["policy"].update(include_terms=["synthetic", "not-present"]),
        )
    )
    assert result.status == "needs_review"
    missing = evaluate_fixture(
        revised(request_fixture, lambda data: data["policy"].update(include_terms=["not-present"]))
    )
    assert missing.discarded_documents[0].reason == "included_term_not_found"


def test_exclusion_precedes_inclusion_and_preserves_reason(request_fixture):
    result = evaluate_fixture(
        revised(
            request_fixture,
            lambda data: data["policy"].update(include_terms=["OIDC"], exclude_terms=["합성"]),
        )
    )
    assert result.status == "held"
    assert result.discarded_documents[0].reason == "excluded_term"
