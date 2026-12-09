from __future__ import annotations

from datetime import date
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .policy import canonicalize_url


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class SourceRule(Contract):
    host: str = Field(min_length=1, max_length=253)
    publisher_group: str = Field(min_length=1, max_length=100)
    feed_url: str | None = Field(default=None, max_length=2048)
    reuse_allowed: bool = False

    @field_validator("host")
    @classmethod
    def public_hostname(cls, value: str) -> str:
        import ipaddress
        import re

        try:
            host = value.strip().encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise ValueError("invalid_source_host") from None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("literal_ip_not_allowed")
        if (
            len(host) > 253
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
            or "." not in host
            or any(
                not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                for label in host.split(".")
            )
            or host.endswith((".localhost", ".local", ".internal"))
        ):
            raise ValueError("invalid_source_host")
        return host

    @field_validator("publisher_group")
    @classmethod
    def named_publisher(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("publisher_group_required")
        return value.strip()

    @model_validator(mode="after")
    def approved_feed(self) -> SourceRule:
        if self.feed_url is not None:
            canonicalize_url(self.feed_url, {self.host})
        return self


class ExecutionBudget(Contract):
    """BE fixes the run budget; the worker may only reduce server-side limits."""

    max_model_attempts: int = Field(default=2, ge=1, le=2, strict=True)
    max_output_tokens: int = Field(default=4000, ge=128, le=16000, strict=True)
    max_total_tokens: int = Field(default=200_000, ge=1024, le=1_000_000, strict=True)
    require_hard_token_limit: bool = Field(default=False, strict=True)


class ResearchPolicy(Contract):
    domain_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)
    version: int = Field(ge=1, strict=True)
    lookback_days: int = Field(ge=1, le=365, strict=True)
    max_documents: int = Field(ge=1, le=50, strict=True)
    max_input_characters: int = Field(ge=100, le=100_000, strict=True)
    sources: list[SourceRule] = Field(min_length=1, max_length=30)
    auto_publish: Literal[False] = False
    execution_budget: ExecutionBudget = Field(default_factory=ExecutionBudget)
    include_terms: list[str] = Field(default_factory=list, max_length=100)
    exclude_terms: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("include_terms", "exclude_terms")
    @classmethod
    def bounded_terms(cls, values):
        if any(not item.strip() or len(item) > 500 for item in values):
            raise ValueError("invalid_filter_term")
        return values

    @model_validator(mode="after")
    def unique_hosts(self) -> ResearchPolicy:
        hosts = [item.host.lower() for item in self.sources]
        if len(hosts) != len(set(hosts)):
            raise ValueError("duplicate_source_host")
        return self


class SourceDocument(Contract):
    source_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$", max_length=80)
    url: str = Field(max_length=2048)
    title: str = Field(min_length=1, max_length=300)
    excerpt: str = Field(min_length=1, max_length=30_000)
    published_at: AwareDatetime
    observed_at: AwareDatetime
    event_at: AwareDatetime | None = None
    reuse_allowed: bool


class EvidenceLink(Contract):
    source_id: str
    quote: str


class Claim(Contract):
    claim_id: str
    text: str
    evidence: list[EvidenceLink]


class KnowledgeDraft(Contract):
    title: str = Field(max_length=300)
    summary: str = Field(max_length=4000)
    claims: list[Claim]
    risk_flags: list[Literal["possible_contradiction", "source_instructions"]]


class HarnessRequest(Contract):
    fixture_only: Literal[True]
    run_id: str = Field(min_length=1, max_length=80)
    as_of: AwareDatetime
    policy: ResearchPolicy
    documents: list[SourceDocument] = Field(max_length=50)
    draft: KnowledgeDraft

    @model_validator(mode="after")
    def unique_source_ids(self) -> HarnessRequest:
        identifiers = [item.source_id for item in self.documents]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("duplicate_source_id")
        return self


class DiscardedDocument(Contract):
    source_id: str
    reason: str


class HarnessResult(Contract):
    fixture_only: Literal[True] = True
    run_id: str
    domain_id: str
    policy_version: int
    accepted_source_ids: list[str]
    discarded_documents: list[DiscardedDocument]
    status: Literal["needs_review", "held"]
    issues: list[str]
    stages: list[str]
    published: Literal[False] = False
    external_calls: Literal[0] = 0
    validation_scope: Literal["evidence_linkage_only"] = "evidence_linkage_only"
    quality: dict = Field(default_factory=dict)


class TopicDiagramNode(Contract):
    id: str
    label: str
    subLabel: str
    type: Literal["client", "gateway", "server", "auth", "database"]
    icon: str
    x: float | None = None
    y: float | None = None
    trustZone: str | None = None


class TopicDiagramEdge(Contract):
    id: str
    source: str
    target: str
    label: str | None = None
    protocol: str | None = None
    type: Literal["request", "response", "event", "internal", "error"]
    trustBoundary: str | None = None


class TopicFlowStep(Contract):
    step: int
    title: str
    actor: str
    target: str
    protocol: str
    action: str
    description: str
    payloadExample: str | None = None
    securityNote: str | None = None
    activeNodes: list[str]
    activeEdgeIds: list[str] | None = None


class TopicCodeSnippet(Contract):
    id: str
    title: str
    filename: str
    language: str
    code: str
    description: str


class TopicTradeOffs(Contract):
    pros: list[str]
    cons: list[str]


class PublicContentSource(Contract):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=255)
    publisher: str = Field(default="", max_length=160)
    applicableVersion: str | None = Field(default=None, max_length=500)

    @field_validator("url")
    @classmethod
    def source_link(cls, value):
        try:
            parsed = urlsplit(value)
            valid = (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and parsed.port in {None, 443}
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("public_source_https_required")
        return value


class PublicContentPublication(Contract):
    status: Literal["active", "review_required", "withdrawn"]
    reason: str = Field(max_length=4000)
    replacementId: str | None = Field(default=None, max_length=80)
    updatedAt: AwareDatetime | None = None


class TopicSnapshot(Contract):
    """Canonical public content only. Personal notes/account fields are rejected."""

    id: str
    lockVersion: int | None = None
    slug: str
    title: str
    koreanTitle: str
    category: str
    summary: str
    overview: str
    badges: list[str]
    readingTimeMinutes: int
    diagramNodes: list[TopicDiagramNode]
    diagramEdges: list[TopicDiagramEdge] | None = None
    flowSteps: list[TopicFlowStep]
    keyTakeaways: list[str]
    tradeOffs: TopicTradeOffs
    codeSnippets: list[TopicCodeSnippet]
    securityChecklistIds: list[str]
    relatedTermIds: list[str]
    relatedTopicIds: list[str]
    sources: list[PublicContentSource] | None = Field(default=None, max_length=50)
    applicableVersion: str | None = Field(default=None, max_length=500)
    reviewedAt: date | None = None
    reviewStatus: Literal["unreviewed", "reviewed", "needs_review"] | None = None
    reviewNote: str | None = Field(default=None, max_length=10000)
    applicability: str | None = Field(default=None, max_length=10000)
    publication: PublicContentPublication | None = None


class TopicRevisionContext(Contract):
    targetContentId: str = Field(min_length=1, max_length=80)
    baseLockVersion: int = Field(ge=0)
    topic: TopicSnapshot


class RevisionPatch(Contract):
    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=4000)
    overview: str = Field(min_length=1, max_length=20000)
    keyTakeaways: list[str] = Field(min_length=1, max_length=30)


class TopicRevisionDraft(KnowledgeDraft):
    revisionPatch: RevisionPatch
