"""Read-only runtime diagnostics and retention planning; never prints source content or secrets."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path
from urllib.parse import quote

from .provider import ProviderError
from .provider_registry import load_provider_configuration
from .registry import PostgresRegistry, RegistryConflict


def retention_days(env):
    try:
        days = int(env.get("ARCHDECK_AGENT_RETENTION_DAYS", "30"))
    except ValueError:
        raise ValueError("invalid_retention_days") from None
    if not 1 <= days <= 3650:
        raise ValueError("invalid_retention_days")
    return days


def diagnostic_report(env=None):
    env = os.environ if env is None else env
    try:
        config = load_provider_configuration(env)
        provider = {
            "configured": config.configured,
            "liveEnabled": config.live_enabled,
            "maxOutputTokens": config.max_output_tokens,
        }
    except ProviderError:
        provider = {"configured": False, "liveEnabled": False, "configurationValid": False}
    mode = env.get("ARCHDECK_AGENT_DISTRIBUTED", "false")
    report = {
        "service": "archdeck-agent",
        "mode": "distributed" if mode == "true" else "standalone",
        "provider": provider,
        "externalCalls": 0,
        "readOnly": True,
        "retentionDays": retention_days(env),
        "preserve": [
            "business_ledger",
            "execution_receipts",
            "cancellation_tombstones",
            "registry_and_checkpoint_backup",
        ],
        "cleanup": "plan_only_requires_backup_and_explicit_maintenance",
    }
    if mode not in {"true", "false"}:
        report["store"] = {"ready": False, "error": "invalid_distributed_mode"}
    elif mode == "true":
        report["store"] = postgres_report(
            env.get("ARCHDECK_AGENT_CHECKPOINT_DSN"), report["retentionDays"]
        )
    else:
        report["store"] = sqlite_report(
            env.get("ARCHDECK_AGENT_STATE_PATH", "artifacts/runtime.sqlite")
        )
    return report


def sqlite_report(value):
    path = Path(value)
    if not path.is_file():
        return {"ready": True, "exists": False, "completed": 0, "incomplete": 0}
    try:
        uri = "file:" + quote(str(path.resolve())) + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as db:
            rows = db.execute(
                "SELECT count(*),sum(result IS NOT NULL),sum(cancelled=1) FROM executions"
            ).fetchone()
            healthy = db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        return {
            "ready": healthy,
            "exists": True,
            "completed": rows[1] or 0,
            "incomplete": rows[0] - (rows[1] or 0),
            "cancelled": rows[2] or 0,
            "privatePermissions": path.stat().st_mode & 0o077 == 0,
            "pruneEligible": None,
            "retentionStatus": "requires_offline_backup_review",
        }
    except (OSError, sqlite3.Error):
        return {"ready": False, "error": "execution_store_unavailable"}


def postgres_report(dsn, days):
    if not dsn:
        return {"ready": False, "error": "distributed_postgres_required"}
    import psycopg

    try:
        registry = PostgresRegistry(dsn)
        registry.probe()
        with registry.db() as db:
            row = db.execute(
                "SELECT count(*) FILTER(WHERE result IS NOT NULL),"
                "count(*) FILTER(WHERE result IS NULL AND NOT cancelled),"
                "count(*) FILTER(WHERE cancelled),"
                "count(*) FILTER(WHERE result IS NOT NULL "
                "AND lease_until<clock_timestamp()-(%s*interval '1 day')) "
                "FROM execution_registry",
                (days,),
            ).fetchone()
        return {
            "ready": True,
            "roleIsolated": True,
            "completed": row[0],
            "incomplete": row[1],
            "cancelled": row[2],
            "pruneEligible": row[3],
        }
    except (psycopg.Error, RegistryConflict):
        return {"ready": False, "error": "execution_store_unavailable_or_not_isolated"}


def main():
    parser = argparse.ArgumentParser(description="Read-only Agent diagnostics and retention plan")
    parser.parse_args()
    try:
        print(json.dumps(diagnostic_report(), ensure_ascii=False, indent=2))
    except ValueError:
        raise SystemExit("Invalid retention configuration; no changes were made.") from None


if __name__ == "__main__":
    main()
