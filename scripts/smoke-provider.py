#!/usr/bin/env python3
"""One explicit, bounded model smoke using synthetic documents; never fetches RSS."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import time
import uuid
from pathlib import Path

from archdeck_agent.contracts import HarnessRequest
from archdeck_agent.provider_registry import create_provider, provider_receipt, provider_status
from archdeck_agent.workflow import evaluate_fixture


def private_environment(path: Path) -> dict[str, str]:
    allowed = {
        "KIRO_API_KEY",
        "ARCHDECK_KIRO_CLI",
        "NOVA_KIRO_CLI",
        "ARCHDECK_KIRO_TIMEOUT_SECONDS",
        "ARCHDECK_KIRO_MAX_RESPONSE_BYTES",
        "ARCHDECK_MODEL_PROVIDER",
    }
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("private_environment_required")
        content = stream.read(65537)
    if len(content) > 65536:
        raise ValueError("environment_too_large")
    result = {}
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or key not in allowed:
            continue
        if key in result:
            raise ValueError("duplicate_provider_variable")
        value = value.strip()
        if value[:1] in {"'", '"'} and value.endswith(value[:1]):
            value = value[1:-1]
        result[key] = value
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--provider", choices=["kiro"], required=True)
    parser.add_argument("--live", action="store_true", help="Explicitly allow one model call")
    parser.add_argument("--allow-soft-token-limit", action="store_true")
    args = parser.parse_args()
    report = {
        "provider": args.provider,
        "modelCallsAttempted": 0,
        "rssCalls": 0,
        "published": False,
    }
    output = Path(__file__).resolve().parents[1] / "artifacts/provider-smoke-summary.json"
    try:
        env = {**os.environ, **private_environment(args.env_file)}
        env.update(
            ARCHDECK_MODEL_PROVIDER=args.provider,
            ARCHDECK_AGENT_LIVE_ENABLED="true" if args.live else "false",
        )
        env["ARCHDECK_KIRO_TIMEOUT_SECONDS"] = "90"
        provider = create_provider(env)
        if not provider.configuration.configured:
            raise ValueError("provider_not_configured")
        if not args.live:
            print(json.dumps({"configured": True, "live": False, "externalCalls": 0}))
            return 0
        if (
            provider.capabilities.output_limit != "native_tokens"
            and not args.allow_soft_token_limit
        ):
            raise ValueError("explicit_soft_limit_acknowledgement_required")
        fixture = HarnessRequest.model_validate_json(
            (Path(__file__).resolve().parents[1] / "fixtures/research-request.json").read_text()
        )
        run_id = "provider-smoke-" + uuid.uuid4().hex
        context = json.dumps(
            {
                "domain": fixture.policy.domain_id,
                "as_of": fixture.as_of.isoformat(),
                "sources": [d.model_dump(mode="json") for d in fixture.documents],
            },
            ensure_ascii=False,
        )
        deadline = time.monotonic() + 95

        def guard():
            if time.monotonic() > deadline:
                raise RuntimeError("smoke_deadline_exceeded")

        provider.set_cancel_check(guard)
        provider.constrain_output(2500)
        # The smoke intentionally owns exactly one attempt, with no retry or fallback.
        report["modelCallsAttempted"] = 1
        draft = provider.generate(context, run_id)
        result = evaluate_fixture(fixture.model_copy(update={"run_id": run_id, "draft": draft}))
        status = provider_status(env)
        verified = next(p for p in status["providers"] if p["id"] == args.provider)
        report.update(
            {
                "configured": True,
                "verificationStatus": verified["verificationStatus"],
                "draftSchemaValid": True,
                "evidenceStatus": result.status,
                "evidenceIssueCount": len(result.issues),
                "claimCount": len(draft.claims),
                "tokens": dict(provider.last_usage) or None,
                "usageStatus": "reported" if provider.last_usage else "not_reported",
                "costStatus": "not_priced",
                "providerInfo": provider_receipt(provider),
                "hardTokenCap": provider.capabilities.output_limit == "native_tokens",
            }
        )
    except Exception as error:
        code = str(error)
        report.update(
            {
                "verificationStatus": "failed",
                "error": code
                if re.fullmatch(
                    r"(?:kiro|provider|invalid|missing|smoke|explicit|private|environment|duplicate)_[a-z_]{1,100}",
                    code,
                )
                else type(error).__name__,
            }
        )
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("draftSchemaValid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
