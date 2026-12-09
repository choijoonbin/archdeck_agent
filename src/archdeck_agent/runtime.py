from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import AwareDatetime, Field

from .collector import CollectionError, SafeFetcher, parse_feed
from .contracts import (
    Contract,
    HarnessRequest,
    KnowledgeDraft,
    ResearchPolicy,
    SourceDocument,
    TopicRevisionContext,
)
from .policy import excerpt_digest
from .provider_registry import create_provider, provider_receipt
from .registry import PostgresRegistry, RegistryConflict
from .workflow import evaluate_fixture

logger = logging.getLogger("archdeck_agent.execution")


class ExecutionRequest(Contract):
    runId: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    leaseFence: int = Field(ge=1)
    policy: ResearchPolicy
    asOf: AwareDatetime
    targetTopic: TopicRevisionContext | None = None


class RuntimeErrorCode(ValueError):
    pass


def execution_payload(request):
    """Keep older persisted request identities stable when optional contracts evolve."""
    value = request.model_dump(mode="json")
    for field in ("execution_budget", "include_terms", "exclude_terms"):
        if field not in request.policy.model_fields_set:
            value["policy"].pop(field, None)
    if (
        "execution_budget" in value["policy"]
        and "require_hard_token_limit" not in request.policy.execution_budget.model_fields_set
    ):
        value["policy"]["execution_budget"].pop("require_hard_token_limit", None)
    if request.targetTopic:
        topic = request.targetTopic.topic
        for field in (
            "sources",
            "applicableVersion",
            "reviewedAt",
            "reviewStatus",
            "reviewNote",
            "applicability",
            "publication",
        ):
            if field not in topic.model_fields_set:
                value["targetTopic"]["topic"].pop(field, None)
    return value


class LiveState(TypedDict, total=False):
    documents: list[dict]
    discarded: list[dict]
    draft: dict
    result: dict
    usage: dict
    request_hash: str
    input_token_bound: int
    output_token_limit: int
    provider_info: dict
    response_byte_limit: int | None


class ResearchRuntime:
    def __init__(self, path=None, fetcher_factory=SafeFetcher, provider_factory=None):
        self.path = Path(path or os.getenv("ARCHDECK_AGENT_STATE_PATH", "artifacts/runtime.sqlite"))
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fetcher_factory = fetcher_factory
        self.provider_factory = provider_factory or create_provider
        self.lock = threading.Lock()
        mode = os.getenv("ARCHDECK_AGENT_DISTRIBUTED", "false").lower()
        if mode not in {"true", "false"}:
            raise RuntimeErrorCode("invalid_distributed_mode")
        self.distributed = mode == "true"
        self.registry = None
        if self.distributed:
            dsn = os.getenv("ARCHDECK_AGENT_CHECKPOINT_DSN")
            if not dsn:
                raise RuntimeErrorCode("distributed_postgres_required")
            self.registry = PostgresRegistry(dsn)
            self.registry.probe()
        if not self.distributed:
            with self.database() as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS executions (run_id TEXT PRIMARY KEY, "
                    "fence INTEGER, request_hash TEXT, cancelled INTEGER DEFAULT 0, result TEXT)"
                )
            with self.database() as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS model_reservations (run_id TEXT, "
                    "fence INTEGER, attempts INTEGER NOT NULL, PRIMARY KEY(run_id,fence))"
                )
            os.chmod(self.path, 0o600)

    @contextmanager
    def checkpointer(self):
        dsn = os.getenv("ARCHDECK_AGENT_CHECKPOINT_DSN")
        if dsn:
            from langgraph.checkpoint.postgres import PostgresSaver

            with PostgresSaver.from_conn_string(dsn) as saver:
                yield saver
        else:
            with SqliteSaver.from_conn_string(str(self.path) + ".checkpoints") as saver:
                yield saver

    @contextmanager
    def database(self):
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def cancelled(self, run_id, fence):
        with self.database() as db:
            row = db.execute(
                "SELECT fence,cancelled FROM executions WHERE run_id=?", (run_id,)
            ).fetchone()
        return row is None or row[0] != fence or bool(row[1])

    def cancel(self, run_id, fence=None):
        if self.distributed:
            return self.registry.cancel(run_id, fence)
        with self.database() as db:
            db.execute("UPDATE executions SET cancelled=1 WHERE run_id=?", (run_id,))

    def execute(self, request):
        started = time.monotonic()
        logger.info(
            json.dumps(
                {"event": "run_started", "runId": request.runId, "leaseFence": request.leaseFence}
            )
        )
        try:
            if self.distributed:
                result = self._distributed_execute(request)
            else:
                if not self.lock.acquire(blocking=False):
                    raise RuntimeErrorCode("worker_busy")
                try:
                    result = self._execute(request)
                finally:
                    self.lock.release()
        except Exception as error:
            logger.warning(
                json.dumps(
                    {
                        "event": "run_failed",
                        "runId": request.runId,
                        "leaseFence": request.leaseFence,
                        "failureCategory": type(error).__name__,
                    }
                )
            )
            raise
        logger.info(
            json.dumps(
                {
                    "event": "run_completed",
                    "runId": request.runId,
                    "leaseFence": request.leaseFence,
                    "status": result["status"],
                    "elapsedMs": round((time.monotonic() - started) * 1000),
                    "documentCount": len(result.get("documents", [])),
                    "issueCount": len(result.get("issues", [])),
                }
            )
        )
        return result

    def _distributed_execute(self, request):
        identity = execution_payload(request)
        identity.pop("leaseFence")
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        try:
            claim = self.registry.claim(request.runId, request.leaseFence, digest)
            if claim.result is not None:
                return claim.result
            stop = threading.Event()
            lost = threading.Event()

            def renew():
                while not stop.wait(5):
                    try:
                        if not self.registry.heartbeat(claim):
                            lost.set()
                            break
                    except Exception:
                        lost.set()
                        break

            heartbeat = threading.Thread(target=renew, daemon=True)
            heartbeat.start()
            try:
                return self._execute(request, claim=claim, lost=lost)
            finally:
                stop.set()
                heartbeat.join(timeout=6)
                self.registry.release(claim)
        except RegistryConflict as error:
            raise RuntimeErrorCode(str(error)) from None

    def _execute(self, request, claim=None, lost=None):
        request_hash = hashlib.sha256(
            json.dumps(
                execution_payload(request), ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        if claim is None:
            with self.database() as db:
                previous = db.execute(
                    "SELECT fence,request_hash,cancelled,result FROM executions WHERE run_id=?",
                    (request.runId,),
                ).fetchone()
                if previous:
                    if previous[0] != request.leaseFence or previous[1] != request_hash:
                        raise RuntimeErrorCode("run_identity_conflict")
                    if previous[2]:
                        raise RuntimeErrorCode("run_cancelled")
                    if previous[3]:
                        return json.loads(previous[3])
                else:
                    db.execute(
                        "INSERT INTO executions(run_id,fence,request_hash) VALUES (?,?,?)",
                        (request.runId, request.leaseFence, request_hash),
                    )
        started = time.monotonic()

        def guard():
            if claim is not None:
                if lost.is_set() or not self.registry.active(claim):
                    raise RuntimeErrorCode("stale_or_cancelled_execution")
            elif self.cancelled(request.runId, request.leaseFence):
                raise RuntimeErrorCode("run_cancelled")
            if time.monotonic() - started > 110:
                raise RuntimeErrorCode("execution_deadline")

        def collect(state):
            guard()
            fetcher = self.fetcher_factory(deadline=started + 70)
            documents, discarded = [], []
            for source in request.policy.sources:
                guard()
                if not source.feed_url or not source.reuse_allowed:
                    discarded.append({"host": source.host, "reason": "source_not_approved"})
                    continue
                try:
                    body = fetcher.feed(source.feed_url, {source.host})
                    found, invalid = parse_feed(
                        body,
                        source.host,
                        request.asOf,
                        request.policy.max_documents,
                        source.reuse_allowed,
                    )
                    documents.extend(found)
                    discarded.extend(invalid)
                except CollectionError as error:
                    discarded.append({"host": source.host, "reason": str(error)})
                except (ValueError, DefusedXmlException, ParseError):
                    discarded.append({"host": source.host, "reason": "invalid_source_feed"})
                if len(documents) >= request.policy.max_documents:
                    break
            unique = {item.source_id: item for item in documents}
            empty = KnowledgeDraft(
                title="Collection validation",
                summary="Eligibility filtering",
                claims=[],
                risk_flags=[],
            )
            harness = HarnessRequest(
                fixture_only=True,
                run_id=request.runId,
                as_of=request.asOf,
                policy=request.policy,
                documents=list(unique.values()),
                draft=empty,
            )
            eligible = evaluate_fixture(harness)
            accepted = set(eligible.accepted_source_ids)
            discarded.extend(item.model_dump() for item in eligible.discarded_documents)
            return {
                "documents": [
                    item.model_dump(mode="json")
                    for item in unique.values()
                    if item.source_id in accepted
                ],
                "discarded": discarded,
            }

        def synthesize(state):
            guard()
            if not state["documents"]:
                return {
                    "draft": {
                        "title": "수집 자료 없음",
                        "summary": "규칙에 맞는 자료가 없습니다.",
                        "claims": [],
                        "risk_flags": [],
                    }
                }
            budget = request.policy.execution_budget
            provider = self.provider_factory()
            capabilities = getattr(provider, "capabilities", None)
            if budget.require_hard_token_limit and (
                capabilities is None or capabilities.output_limit != "native_tokens"
            ):
                raise RuntimeErrorCode("provider_hard_token_limit_unsupported")
            if hasattr(provider, "constrain_output"):
                provider.constrain_output(budget.max_output_tokens)
            if hasattr(provider, "set_cancel_check"):
                provider.set_cancel_check(guard)
            output_limit = min(
                budget.max_output_tokens,
                getattr(
                    getattr(provider, "configuration", None),
                    "max_output_tokens",
                    budget.max_output_tokens,
                ),
            )
            context = json.dumps(
                {
                    "domain": request.policy.domain_id,
                    "sources": state["documents"],
                    **(
                        {
                            "targetTopic": request.targetTopic.model_dump(
                                mode="json", exclude_none=True
                            )
                        }
                        if request.targetTopic
                        else {}
                    ),
                },
                ensure_ascii=False,
            )
            # UTF-8 bytes are a conservative token upper bound. Reserve prompt/schema
            # overhead as well; fail closed before any potentially paid request.
            input_bound = len(context.encode("utf-8")) + 16_000
            if (input_bound + output_limit) * budget.max_model_attempts > budget.max_total_tokens:
                raise RuntimeErrorCode("execution_token_budget_exhausted")
            if claim is not None:
                self.registry.reserve_model(claim, budget.max_model_attempts)
            else:
                with self.database() as db:
                    db.execute(
                        "INSERT OR IGNORE INTO model_reservations(run_id,fence,attempts) "
                        "VALUES (?,?,0)",
                        (request.runId, request.leaseFence),
                    )
                    changed = db.execute(
                        "UPDATE model_reservations SET attempts=attempts+1 "
                        "WHERE run_id=? AND fence=? AND attempts<?",
                        (request.runId, request.leaseFence, budget.max_model_attempts),
                    ).rowcount
                    if not changed:
                        raise RuntimeErrorCode("model_attempt_budget_exhausted")
            guard()
            draft = provider.generate(context, request.runId)
            guard()
            usage = getattr(provider, "last_usage", {})
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in usage.values()
            ):
                raise RuntimeErrorCode("invalid_token_usage")
            if usage.get("total_tokens", 0) > budget.max_total_tokens:
                raise RuntimeErrorCode("reported_token_budget_exceeded")
            if usage.get("output_tokens", 0) > output_limit:
                raise RuntimeErrorCode("reported_output_budget_exceeded")
            return {
                "draft": draft.model_dump(),
                "usage": usage,
                "input_token_bound": input_bound,
                "output_token_limit": output_limit,
                "provider_info": provider_receipt(provider),
                "response_byte_limit": getattr(
                    getattr(provider, "configuration", None), "max_response_bytes", None
                ),
            }

        def validate(state):
            guard()
            harness = HarnessRequest(
                fixture_only=True,
                run_id=request.runId,
                as_of=request.asOf,
                policy=request.policy,
                documents=[SourceDocument.model_validate(item) for item in state["documents"]],
                draft=KnowledgeDraft.model_validate(
                    {key: value for key, value in state["draft"].items() if key != "revisionPatch"}
                ),
            )
            evaluated = evaluate_fixture(harness)
            if claim is not None:
                attempts = self.registry.model_attempts(request.runId)
            else:
                with self.database() as db:
                    row = db.execute(
                        "SELECT attempts FROM model_reservations WHERE run_id=? AND fence=?",
                        (request.runId, request.leaseFence),
                    ).fetchone()
                    attempts = row[0] if row else 0
            return {
                "result": {
                    "runId": request.runId,
                    "leaseFence": request.leaseFence,
                    "status": evaluated.status,
                    "draft": state["draft"],
                    "documents": state["documents"],
                    "discarded": state["discarded"],
                    "issues": evaluated.issues,
                    "quality": evaluated.quality,
                    "provenance": {
                        "policySnapshotSha256": hashlib.sha256(
                            json.dumps(
                                request.policy.model_dump(mode="json"), sort_keys=True
                            ).encode()
                        ).hexdigest(),
                        "documentVersions": [
                            {
                                "sourceId": item["source_id"],
                                "url": item["url"],
                                "excerptSha256": excerpt_digest(item["excerpt"]),
                                "publishedAt": item["published_at"],
                                "observedAt": item["observed_at"],
                            }
                            for item in state["documents"]
                        ],
                    },
                    "published": False,
                    "usage": {
                        "modelCalls": 1 if state["documents"] else 0,
                        "modelAttemptsReserved": attempts,
                        "costStatus": "not_priced",
                        "tokens": state.get("usage", {}),
                        "tokenAccounting": "successful_response_only",
                        "usageStatus": "reported"
                        if all(
                            key in state.get("usage", {})
                            for key in ("input_tokens", "output_tokens")
                        )
                        else "partial"
                        if state.get("usage")
                        else "not_reported",
                        "providerInfo": state.get("provider_info", {"provider": "unknown"}),
                        "budgetEnforcement": "conservative_preflight_reservation",
                        "outputLimitEnforcement": (
                            state.get("provider_info", {}).get("capabilities") or {}
                        ).get("output_limit", "fixture_only"),
                        "budget": request.policy.execution_budget.model_dump(),
                        "inputTokenUpperBound": state.get("input_token_bound", 0),
                        "effectiveOutputLimit": state.get("output_token_limit", 0),
                        "effectiveResponseByteLimit": state.get("response_byte_limit"),
                    },
                }
            }

        graph = StateGraph(LiveState)
        graph.add_node("collect", collect)
        graph.add_node("synthesize", synthesize)
        graph.add_node("validate", validate)
        graph.add_edge(START, "collect")
        graph.add_edge("collect", "synthesize")
        graph.add_edge("synthesize", "validate")
        graph.add_edge("validate", END)
        configuration = {
            "configurable": {
                "thread_id": request.runId
                + ":"
                + str(request.leaseFence)
                + (":" + claim.generation if claim else "")
            }
        }
        # primitive state only; strict deserialization prevents unexpected object restoration.
        os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"
        with (
            tracing_context(enabled=False),
            self.checkpointer() as saver,
        ):
            compiled = graph.compile(checkpointer=saver)
            existing = compiled.get_state(configuration)
            if existing.values and existing.values.get("request_hash") != request_hash:
                raise RuntimeErrorCode("checkpoint_identity_conflict")
            state = (
                compiled.invoke(
                    None if existing.next else {"request_hash": request_hash}, configuration
                )
                if existing.next or not existing.values
                else existing.values
            )
        guard()
        result = state["result"]
        if claim is not None:
            self.registry.complete(claim, result)
        else:
            with self.database() as db:
                db.execute(
                    "UPDATE executions SET result=? WHERE run_id=? AND fence=? AND cancelled=0",
                    (json.dumps(result), request.runId, request.leaseFence),
                )
        return result
