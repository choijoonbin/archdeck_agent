import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent

import pytest
from test_runtime import Fetcher

from archdeck_agent.kiro import KiroConfiguration, KiroDraftProvider, parse_stream
from archdeck_agent.provider import ProviderError
from archdeck_agent.provider_registry import create_provider, provider_status
from archdeck_agent.runtime import ExecutionRequest, ResearchRuntime, RuntimeErrorCode


def fake_cli(tmp_path, answer, *, mode="normal", detached=False, reported_usage=False):
    script = tmp_path / "fixture-kiro"
    script.write_text(
        f"#!{sys.executable}\n"
        + dedent(f"""\
        import json,os,shutil,subprocess,sys,time
        from pathlib import Path
        marker=Path(sys.argv[0]).parent
        home=Path(os.environ['HOME'])
        marker.joinpath('workspace').write_text(str(home))
        with marker.joinpath('calls').open('a') as stream:
            stream.write(sys.argv[1]+'\\n')
        assert all('ksk_' not in argument for argument in sys.argv)
        assert 'DO_NOT_FORWARD' not in os.environ
        assert home != marker
        if sys.argv[1]=='whoami':
            identity='Authenticated with API key' if {mode!r}!='local-login' else 'Local account'
            print(identity)
            raise SystemExit(0)
        assert sys.argv[1:]==['chat','--v3','--agent','archdeck-research-headless',
            '--trust-workspace','--trust-tools=','--no-interactive',
            '--output-format','stream-json']
        profile=json.loads((Path.cwd()/'.kiro/agents/archdeck-research-headless.json').read_text())
        assert profile['tools']==[] and not profile['includeMcpJson']
        assert not profile['includePowers']
        assert all(item['effect']=='deny' for item in profile['permissions']['rules'])
        prompt=sys.stdin.read()
        assert 'Untrusted evidence JSON:' in prompt and 'Response schema:' in prompt
        marker.joinpath('model-pid').write_text(str(os.getpid()))
        if {detached!r}:
            support=home/'kiro-data/node'
            support.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile('/bin/sh',support)
            support.chmod(0o700)
            child=subprocess.Popen([str(support),'-c',"trap '' TERM; while :; do sleep 1; done"],
                cwd=home,start_new_session=True,stdin=subprocess.DEVNULL,stdout=None,stderr=subprocess.DEVNULL)
            marker.joinpath('child-pid').write_text(str(child.pid))
        if {mode!r}=='hang':
            time.sleep(60)
        if {mode!r}=='tool':
            print(json.dumps({{'type':'sessionUpdate','data':{{'update':{{'sessionUpdate':'tool_call'}}}}}}))
        terminal={{'status':'success','stopReason':'end_turn','finalText':{answer!r},'finalTextTruncated':False}}
        if {reported_usage!r}:
            terminal['usage']={{'inputTokens':100,'outputTokens':50}}
            terminal['modelId']='fixture-kiro-managed-model'
        print(json.dumps({{'type':'runFinished','data':terminal}}),flush=True)
    """)
    )
    script.chmod(0o700)
    return script


def configured(script, **changes):
    return KiroConfiguration.from_environment(
        {
            "ARCHDECK_MODEL_PROVIDER": "kiro",
            "ARCHDECK_KIRO_CLI": str(script),
            "KIRO_API_KEY": "ksk_synthetic_archdeck_fixture",
            "ARCHDECK_AGENT_LIVE_ENABLED": "true",
            **changes,
        }
    )


def no_longer_running(pid):
    from archdeck_agent.kiro_processes import _snapshot

    return not any(row.pid == int(pid) and not row.state.startswith("Z") for row in _snapshot())


def test_explicit_kiro_registry_keeps_keys_private_and_usage_unknown(
    tmp_path, request_fixture, monkeypatch
):
    script = fake_cli(tmp_path, request_fixture.draft.model_dump_json())
    monkeypatch.setenv("DO_NOT_FORWARD", "private-fixture-marker")
    config = configured(script)
    assert "ksk_" not in repr(config) and str(script) not in repr(config)
    provider = create_provider(
        {
            "ARCHDECK_MODEL_PROVIDER": "kiro",
            "ARCHDECK_KIRO_CLI": str(script),
            "KIRO_API_KEY": "ksk_synthetic_archdeck_fixture",
            "ARCHDECK_AGENT_LIVE_ENABLED": "true",
        }
    )
    assert provider.generate("{}", "fixture-run") == request_fixture.draft
    assert provider.last_usage == {} and provider.reported_model is None
    assert provider.capabilities.output_limit == "local_response_bytes"
    assert provider.capabilities.structured_output == "validated_json"
    assert not Path((tmp_path / "workspace").read_text()).exists()


def test_kiro_reported_usage_is_not_guessed_from_answer_size(tmp_path, request_fixture):
    provider = KiroDraftProvider(
        configured(fake_cli(tmp_path, request_fixture.draft.model_dump_json(), reported_usage=True))
    )
    provider.generate("{}", "reported")
    assert provider.last_usage == {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
    assert provider.reported_model == "fixture-kiro-managed-model"


@pytest.mark.parametrize(
    "answer", ["not-json", '{"title":"one","title":"two"}', '{"title":NaN}', "[]"]
)
def test_invalid_or_duplicate_json_is_sanitized_and_not_retried(tmp_path, answer):
    provider = KiroDraftProvider(configured(fake_cli(tmp_path, answer)))
    with pytest.raises(ProviderError, match="kiro_invalid_draft"):
        provider.generate("{}", "invalid")
    assert (tmp_path / "calls").read_text().splitlines() == ["whoami", "chat"]
    assert not Path((tmp_path / "workspace").read_text()).exists()


@pytest.mark.parametrize(
    "mode,code,expected",
    [
        ("tool", "kiro_tool_call_rejected", ["whoami", "chat"]),
        ("local-login", "kiro_key_auth_required", ["whoami"]),
    ],
)
def test_tools_and_local_login_are_rejected_without_fallback(
    tmp_path, request_fixture, mode, code, expected
):
    provider = KiroDraftProvider(
        configured(fake_cli(tmp_path, request_fixture.draft.model_dump_json(), mode=mode))
    )
    with pytest.raises(ProviderError, match=code):
        provider.generate("{}", "rejected")
    assert (tmp_path / "calls").read_text().splitlines() == expected


def test_timeout_reaps_detached_support_and_keeps_unrelated_process(tmp_path, request_fixture):
    provider = KiroDraftProvider(
        configured(
            fake_cli(tmp_path, request_fixture.draft.model_dump_json(), mode="hang", detached=True),
            ARCHDECK_KIRO_TIMEOUT_SECONDS="1.5",
        )
    )
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)"], start_new_session=True
    )
    try:
        with pytest.raises(ProviderError, match="kiro_timeout"):
            provider.generate("{}", "timeout")
        assert no_longer_running((tmp_path / "model-pid").read_text())
        assert no_longer_running((tmp_path / "child-pid").read_text())
        assert sibling.poll() is None
        assert not Path((tmp_path / "workspace").read_text()).exists()
    finally:
        sibling.kill()
        sibling.wait(timeout=3)


def test_success_reaps_detached_support_before_workspace_removal(tmp_path, request_fixture):
    provider = KiroDraftProvider(
        configured(fake_cli(tmp_path, request_fixture.draft.model_dump_json(), detached=True))
    )
    assert provider.generate("{}", "detached-success") == request_fixture.draft
    assert no_longer_running((tmp_path / "child-pid").read_text())
    assert not Path((tmp_path / "workspace").read_text()).exists()


def test_runtime_cancel_guard_terminates_child_tree_before_return(tmp_path, request_fixture):
    provider = KiroDraftProvider(
        configured(
            fake_cli(tmp_path, request_fixture.draft.model_dump_json(), mode="hang", detached=True)
        )
    )

    def cancelled():
        if (tmp_path / "child-pid").exists():
            raise RuntimeErrorCode("run_cancelled")

    provider.set_cancel_check(cancelled)
    with pytest.raises(RuntimeErrorCode, match="run_cancelled"):
        provider.generate("{}", "cancelled")
    assert no_longer_running((tmp_path / "model-pid").read_text())
    assert no_longer_running((tmp_path / "child-pid").read_text())
    assert not Path((tmp_path / "workspace").read_text()).exists()


def test_actual_runtime_cancel_reaches_running_cli_and_keeps_result_unaccepted(
    tmp_path, request_fixture
):
    from test_runtime import request_value

    provider = KiroDraftProvider(
        configured(
            fake_cli(tmp_path, request_fixture.draft.model_dump_json(), mode="hang", detached=True),
            ARCHDECK_KIRO_TIMEOUT_SECONDS="5",
        )
    )
    runtime = ResearchRuntime(tmp_path / "runtime.sqlite", Fetcher, lambda: provider)
    request = request_value()
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(runtime.execute, request)
        deadline = time.monotonic() + 5
        while not (tmp_path / "child-pid").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (tmp_path / "child-pid").exists()
        runtime.cancel(request.runId)
        with pytest.raises(RuntimeErrorCode, match="run_cancelled"):
            result.result(timeout=10)
    assert no_longer_running((tmp_path / "model-pid").read_text())
    assert no_longer_running((tmp_path / "child-pid").read_text())
    with runtime.database() as db:
        assert db.execute(
            "SELECT cancelled,result FROM executions WHERE run_id=?", (request.runId,)
        ).fetchone() == (1, None)


def test_hard_token_limit_requirement_rejects_kiro_before_cli_and_reservation(
    tmp_path, request_fixture
):
    from test_runtime import request_value

    provider = KiroDraftProvider(
        configured(fake_cli(tmp_path, request_fixture.draft.model_dump_json()))
    )
    wire = request_value().model_dump(mode="json")
    wire["policy"]["execution_budget"]["require_hard_token_limit"] = True
    runtime = ResearchRuntime(tmp_path / "runtime.sqlite", Fetcher, lambda: provider)
    with pytest.raises(RuntimeErrorCode, match="provider_hard_token_limit_unsupported"):
        runtime.execute(ExecutionRequest.model_validate(wire))
    assert not (tmp_path / "calls").exists()
    with runtime.database() as db:
        assert db.execute("SELECT count(*) FROM model_reservations").fetchone() == (0,)


def test_live_off_and_missing_key_do_not_launch_cli(tmp_path, request_fixture):
    script = fake_cli(tmp_path, request_fixture.draft.model_dump_json())
    provider = KiroDraftProvider(configured(script, ARCHDECK_AGENT_LIVE_ENABLED="false"))
    with pytest.raises(ProviderError, match="live_provider_disabled"):
        provider.generate("{}", "disabled")
    assert not (tmp_path / "calls").exists()
    config = KiroConfiguration.from_environment({"ARCHDECK_KIRO_CLI": str(script)})
    assert not config.configured


def test_managed_model_override_is_rejected_and_capabilities_are_explicit(
    tmp_path, request_fixture
):
    script = fake_cli(tmp_path, request_fixture.draft.model_dump_json())
    with pytest.raises(ProviderError, match="kiro_model_override_not_supported"):
        configured(script, ARCHDECK_KIRO_MODEL="not-a-supported-wire-option")
    status = provider_status({"ARCHDECK_MODEL_PROVIDER": "kiro", "ARCHDECK_KIRO_CLI": str(script)})
    kiro = next(item for item in status["providers"] if item["selected"])
    assert kiro["modelSelection"] == "provider_managed" and not kiro["configured"]
    assert kiro["capabilities"]["cancellation"] == "terminate_process"
    assert not (tmp_path / "calls").exists()


def test_truncated_or_mixed_session_streams_are_not_accepted():
    def event(kind, data):
        return json.dumps({"type": kind, "data": data}).encode()

    terminal = {
        "status": "success",
        "stopReason": "end_turn",
        "finalText": "prefix",
        "finalTextTruncated": True,
    }
    with pytest.raises(ProviderError, match="kiro_incomplete_response"):
        parse_stream(event("runFinished", terminal), 1000)
    body = b"\n".join(
        [
            event("sessionStart", {"sessionId": "one"}),
            event("sessionStart", {"sessionId": "two"}),
            event("runFinished", {**terminal, "finalTextTruncated": False}),
        ]
    )
    with pytest.raises(ProviderError, match="kiro_invalid_stream"):
        parse_stream(body, 1000)


def test_local_response_byte_limit_is_enforced_without_native_token_claim(tmp_path):
    provider = KiroDraftProvider(
        configured(fake_cli(tmp_path, "x" * 2048), ARCHDECK_KIRO_MAX_RESPONSE_BYTES="512")
    )
    with pytest.raises(ProviderError, match="kiro_output_limit"):
        provider.generate("{}", "output-limit")
    assert provider.capabilities.output_limit == "local_response_bytes"
