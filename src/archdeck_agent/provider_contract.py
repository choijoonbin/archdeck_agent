"""Provider-independent model boundary; adapters own transport and credentials."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Literal, Protocol

from .contracts import KnowledgeDraft


@dataclass(frozen=True)
class ProviderCapabilities:
    transport: Literal["responses_http", "local_cli"]
    structured_output: Literal["native_schema", "validated_json"]
    output_limit: Literal["native_tokens", "local_response_bytes"]
    usage_reporting: Literal["response_tokens", "optional_response_tokens", "not_reported"]
    cancellation: Literal["bounded_io", "terminate_process"]

    def public_view(self):
        return asdict(self)


class ModelConfiguration(Protocol):
    provider: str
    model: str
    live_enabled: bool
    timeout_seconds: float
    max_output_tokens: int

    @property
    def configured(self) -> bool: ...


class DraftProvider(Protocol):
    configuration: ModelConfiguration
    capabilities: ProviderCapabilities
    last_usage: Mapping[str, int]

    def constrain_output(self, max_output_tokens: int) -> None: ...

    def generate(self, source_context: str, run_id: str) -> KnowledgeDraft: ...
