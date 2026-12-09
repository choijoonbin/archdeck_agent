"""Static trusted adapter registry. Requests cannot load modules or choose endpoints."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from .kiro import KiroConfiguration, KiroDraftProvider
from .provider import ProviderConfiguration, ProviderError, ResponsesDraftProvider
from .provider_contract import DraftProvider, ModelConfiguration


@dataclass(frozen=True)
class ProviderRegistration:
    configure: Callable[[Mapping[str, str]], ModelConfiguration]
    create: Callable[[ModelConfiguration], DraftProvider]


_REGISTRY = {
    "azure_openai": ProviderRegistration(
        ProviderConfiguration.from_environment, ResponsesDraftProvider
    ),
    "openai": ProviderRegistration(ProviderConfiguration.from_environment, ResponsesDraftProvider),
    "kiro": ProviderRegistration(KiroConfiguration.from_environment, KiroDraftProvider),
}
_BINDING_KEY = secrets.token_bytes(32)
_VERIFIED = {}
_LOCK = threading.Lock()


def _configuration_binding(configuration):
    value = _configuration_identity(configuration)
    return hmac.digest(_BINDING_KEY, value.encode(), "sha256")


def _configuration_identity(configuration):
    identity = "\0".join(
        str(getattr(configuration, field, ""))
        for field in ("provider", "model", "api_key", "base_url", "binary")
    )
    binary = getattr(configuration, "binary", "")
    if binary:
        try:
            info = os.stat(binary)
            identity += f"\0{info.st_size}\0{info.st_mtime_ns}"
        except OSError:
            identity += "\0unavailable"
    return identity


def record_provider_success(configuration):
    with _LOCK:
        _VERIFIED[configuration.provider] = (
            _configuration_binding(configuration),
            time.monotonic(),
            datetime.now(UTC).isoformat(),
        )


def provider_status(env=None):
    env = os.environ if env is None else env
    try:
        selected = selected_provider(env)
    except ProviderError:
        selected = None
    providers = []
    for name, registration in _REGISTRY.items():
        try:
            config = registration.configure({**env, "ARCHDECK_MODEL_PROVIDER": name})
            configured, live = config.configured, config.live_enabled
            binding = _configuration_binding(config)
        except ProviderError:
            configured, live, binding = False, False, None
        with _LOCK:
            evidence = _VERIFIED.get(name)
        verified = bool(
            evidence
            and binding is not None
            and hmac.compare_digest(binding, evidence[0])
            and 0 <= time.monotonic() - evidence[1] < 300
        )
        providers.append(
            {
                "id": name,
                "label": {"azure_openai": "Azure OpenAI", "openai": "OpenAI", "kiro": "Kiro"}.get(
                    name, name
                ),
                "selected": selected == name,
                "configured": configured,
                "liveEnabled": live,
                "capabilities": registration.create.capabilities.public_view(),
                "capabilityScope": "implemented_transport_not_deployment_verification",
                "modelSelection": "provider_managed" if name == "kiro" else "server_configured",
                "usageStatus": "not_reported",
                "verificationStatus": "adapter_response_verified" if verified else "not_verified",
                "lastVerifiedAt": evidence[2] if verified else None,
            }
        )
    return {
        "selectedProvider": selected,
        "providers": providers,
        "externalCalls": 0,
        "configurationError": None if selected else "unsupported_provider",
    }


def provider_receipt(provider):
    config = getattr(provider, "configuration", None)
    name = getattr(config, "provider", "fixture")
    configured_model = getattr(config, "model", "")
    reported_model = getattr(provider, "reported_model", "")
    capabilities = getattr(provider, "capabilities", None)

    def fingerprint(value):
        return hashlib.sha256(value.encode()).hexdigest() if value else None

    return {
        "provider": name,
        "modelFingerprint": fingerprint(configured_model or reported_model),
        "configuredModelFingerprint": fingerprint(configured_model),
        "reportedModelFingerprint": fingerprint(reported_model),
        "modelSelection": "provider_managed" if name == "kiro" else "server_configured",
        "capabilities": capabilities.public_view() if capabilities else None,
        "capabilityScope": "implemented_transport_not_deployment_verification",
        "cleanupStatus": getattr(provider, "cleanup_status", "not_applicable"),
    }


def selected_provider(env):
    name = env.get("ARCHDECK_MODEL_PROVIDER", env.get("DWP_MODEL_PROVIDER", "azure_openai"))
    name = name.strip().lower()
    if name not in _REGISTRY:
        raise ProviderError("unsupported_provider")
    return name


def load_provider_configuration(env=None) -> ModelConfiguration:
    env = os.environ if env is None else env
    return _REGISTRY[selected_provider(env)].configure(env)


def create_provider(env=None) -> DraftProvider:
    env = os.environ if env is None else env
    registration = _REGISTRY[selected_provider(env)]
    return registration.create(registration.configure(env))
