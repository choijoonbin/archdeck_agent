"""Deterministic review signals. None of these checks establishes factual truth."""

from __future__ import annotations

from urllib.parse import urlsplit

from .policy import absolute_claim_marker


def assess_quality(request, accepted_source_ids):
    accepted = set(accepted_source_ids)
    documents = {item.source_id: item for item in request.documents if item.source_id in accepted}
    groups = {item.host: item.publisher_group for item in request.policy.sources}
    source_groups = {
        source_id: groups.get(urlsplit(document.url).hostname, "unknown")
        for source_id, document in documents.items()
    }
    claims, dates, issues = [], [], []
    for source_id, document in documents.items():
        signals = []
        if document.event_at and document.event_at > request.as_of:
            signals.append("future_event_requires_review")
            issues.append("future_event_requires_review")
        dates.append(
            {
                "sourceId": source_id,
                "publishedAt": document.published_at.isoformat(),
                "observedAt": document.observed_at.isoformat(),
                "eventAt": document.event_at.isoformat() if document.event_at else None,
                "eventDateStatus": "provided" if document.event_at else "not_reported",
                "signals": signals,
            }
        )
    for claim in request.draft.claims:
        linked = {item.source_id for item in claim.evidence if item.source_id in documents}
        publishers = {source_groups[source_id] for source_id in linked}
        signals = []
        if len(publishers) < 2:
            signals.append("single_publisher_evidence")
        if len(linked) > 1 and len(publishers) == 1:
            signals.append("same_publisher_references")
        if absolute_claim_marker(claim.text):
            signals.append("absolute_claim_requires_review")
            issues.append("absolute_claim_requires_review")
        claims.append(
            {
                "claimId": claim.claim_id,
                "sourceIds": sorted(linked),
                "independentPublisherCount": len(publishers),
                "signals": signals,
            }
        )
    return {
        "scope": "deterministic_review_signals",
        "semanticValidation": "human_required",
        "independenceBasis": "operator_configured_publisher_groups",
        "publisherGroups": sorted(set(source_groups.values())),
        "claims": claims,
        "dates": dates,
    }, sorted(set(issues))
