# ArchDeck Agent

FastAPI·LangGraph 기반 제한된 리서치 worker다. BE가 사용자 권한·정책·실행 원장·검토·게시를 소유하고 Agent는 RSS/Atom 출처 수집, 날짜·중복 필터, Azure OpenAI 초안 생성과 인용 연결 검증을 수행한다. 직접 게시 기능은 없다.

## 실행

Python 3.11~3.14와 uv를 사용한다.

```sh
uv sync --locked
uv run uvicorn archdeck_agent.main:app --host 127.0.0.1 --port 4010 --workers 1
uv run pytest
uv run ruff check .
```

.env.example을 참고해 프로세스에 필요한 환경을 주입한다. .env를 자동 탐색하거나 DWP 설정 파일을 자동으로 복사하지 않는다. 기본 라이브 실행은 false다. 서버 /readyz는 선택한 제공자 설정·live enable·기계 자격증명을 확인한다. 분산 모드에서는 실제 PostgreSQL 연결·테이블·DML 권한과 역할 격리까지 검사하며 실패 시 503이다. Azure 외부 연결을 호출하지 않으므로 회사망에서 별도 확인한다.

## Azure OpenAI와 DWP 호환

AZURE_OPENAI_API_KEY와 AZURE_OPENAI_ENDPOINT를 같은 이름으로 사용한다. ARCHDECK_OPENAI_MODEL은 Azure 배포명이며 없으면 DWP_OPENAI_MODEL을 사용한다. provider·base URL·timeout·출력 token도 ARCHDECK 우선, DWP 별칭을 지원한다. 리소스 URL은 /openai/v1로 정규화하고 api-key 헤더와 /responses, store=false, JSON Schema 출력으로 요청한다. 날짜형 api-version은 추가하지 않는다.

실제 키·endpoint·오류 body·prompt를 로그·UI·Git에 남기지 않는다. 기본 외부 tracing은 꺼져 있다. Azure 리소스 quota와 비용이 DWP와 공유될 수 있으므로 운영 예산을 별도로 정한다. 응답 usage token을 기록하되 가격표가 없어 금액을 0원으로 단정하지 않는다. 분산 모드는 run 전체에서 fence·프로세스 재시작을 통틀어 모델 예약이 최대 2회이며 실패/응답 저장 전 장애에도 소비된다. 분산 결과의 usage.modelAttemptsReserved는 run 전체에서 소비한 예약 수이며 실제 응답 token 합계나 확정 비용과 구분한다. 단독 SQLite는 run/fence당 2회다. 외부 호출의 exactly-once는 보장하지 않는다.

## 내부 API

모델 경계는 `provider_contract.py`의 `DraftProvider` Protocol과 `provider_registry.py`의 정적 서버 registry/factory로 분리한다. workflow·수집·검토·예산 원장은 provider에 종속되지 않는다. Azure OpenAI와 OpenAI는 기존 Responses 어댑터를, Kiro는 아래에서 명시한 API-key-only CLI 어댑터를 사용한다. 모델 설정은 서버 권위이며 요청 본문에서 credential·base URL·모듈 경로를 선택하거나 다른 provider로 자동 fallback하지 않는다.

**Kiro의 최종 선택은 SFDC에서 검증한 `KIRO_API_KEY` + 로컬 HeadlessV3 CLI transport다.** 직접 HTTP API로 표시하지 않는다. `ARCHDECK_MODEL_PROVIDER=kiro`가 명시된 경우만 선택하며 API 키를 환경으로 주입한다. `whoami --format plain`의 API-key 인증 확인 후 tools/MCP/powers를 모두 차단한 격리 HOME·작업공간에서 `chat --v3 --no-interactive --output-format stream-json`을 실행한다. prompt는 stdin으로 전달하며 키를 argv·로그에 넣지 않는다. ACP·로컬 로그인·다른 provider로 자동 전환하지 않는다. 모델은 CLI가 관리하며 `ARCHDECK_KIRO_MODEL`·`ARCHDECK_MODEL_ID` override를 거부한다. 원래 사용자 HOME·로그인 데이터·다른 프로젝트 환경은 읽거나 변경하지 않는다.

Kiro CLI 3.10.0의 버전을 확인했다. 키 파일을 자동 탐색하지 않으며 사용자가 명시적으로 승인한 설정 경로만 사용한다. 사용자의 키 설정 승인 뒤 ArchDeck .env에 필요한 Kiro 변수만 비공개로 설정했고 합성 입력1건의 실제 응답을 확인했다. 설정 존재와 현재 서버 프로세스의 실검증 상태는 별도이며 자동 재시도하지 않는다. BE의 로컬 실행 도구는 다음과 같이 지정한 파일에서 키와 CLI 경로만 메모리에 주입할 수 있다. `--kiro-env`와 `--dwp-env`를 함께 쓰지 않는다.

```sh
# ArchDeck_BE에서 실행. 실제 파일의 키를 출력하거나 Git에 추가하지 않는다.
python3 scripts/run-local.py agent --model-provider kiro --kiro-env /explicit/path/to/archdeck-kiro.env
```

Kiro는 네이티브 JSON Schema·출력 token 상한·직접 모델 override를 보장하지 않는다. 요청의 텍스트 계약과 중복키/비정상 JSON 거절 및 Pydantic 검증, timeout·모델 시도 예약·로컬 response-byte 제한으로 통제한다. 취소·fence 상실을 실행 중 주기적으로 확인해 해당 호출의 소유 프로세스 트리만 종료하고 정리한다. 분리된 support 프로세스 정리도 확인하며 불명확하면 성공을 반환하지 않는다. 작업공간 정리 실패 때는 종료가 확인된 응답만 0600 복구 산출물로 보존한다. 키·원문·오류 body·경로는 로그에 남기지 않는다.

`GET /internal/providers`는 내부 Bearer 인증 뒤 제공자 목록·선택 상태·설정 여부·live flag·transport capability와 최근 완료 응답 검증 상태만 반환한다. 외부 연결·CLI 실행 없이 읽으며 endpoint·키·DSN·원문 모델명은 반환하지 않는다. capability는 구현된 transport의 기능을 뜻하며 실제 배포 지원 검증과 구분한다. 검증 evidence는 설정·credential 변경에 묶이고 5분 후 만료한다. 실행 usage의 `providerInfo`는 모델 ID 대신 SHA-256 fingerprint로 가격표 매칭을 지원한다. usage·금액 미확인을 0이나 무료로 바꾸지 않는다.

정책의 선택 `include_terms`·`exclude_terms`는 각각 최대100개·항목당500자다. 수집 자료의 제목과 요약을 대소문자 구분 없이 비교하고 제외어가 우선한다. 포함어를 지정하면 하나 이상 일치한 자료만 사용하며, 폐기 이유는 `excluded_term` 또는 `included_term_not_found`로 남긴다.

BE만 Bearer ARCHDECK_AGENT_SERVICE_TOKEN(32자 이상)으로 호출한다. 공개 사용자 세션은 받지 않는다. 브라우저에 4010 포트를 직접 공개하지 않는다.

- POST /internal/runs/{runId}/execute: runId, leaseFence, asOf, policy, 선택 targetTopic. 정책은 domain_id/version/lookback_days/max_documents/max_input_characters/sources/auto_publish=false다.
- source는 host/publisher_group/feed_url/reuse_allowed=true가 필요하다. 권리·이용 조건을 확인한 정책만 활성화한다.
- 결과는 status needs_review 또는 held, draft·documents·discarded·issues·usage·published=false다. BE가 이를 저장하고 관리자 검토를 거쳐 게시한다.
- POST /internal/runs/{runId}/cancel: JSON {"leaseFence": 현재 fence}로 실행 취소를 기록한다. 분산 모드에서는 아직 도착하지 않은 실행에도 영속 취소 tombstone을 남긴다. 낮은 fence 취소는 409다. 실행 중 I/O는 bounded timeout으로 끝나며 다음 단계에서 취소를 확인한다.
- 단독 모드의 동일 runId/fence/body 재전송은 저장 결과를 반환한다. 다른 fence·본문은 409다. 단독 한 프로세스의 동시 실행은 worker_busy다. 분산 모드는 아래 계약을 따른다.
- targetTopic={targetContentId,baseLockVersion,topic}은 BE가 실행 생성 시 고정한 정규 토픽 snapshot이다. 개인 메모·계정 필드는 거부한다. 개정 초안의 revisionPatch는 title/summary/overview/keyTakeaways만 허용하며 BE가 나머지 정규 콘텐츠를 보존·병합하고 변경 비교와 승인 게시를 수행한다.

정책의 선택 `execution_budget`은 `max_model_attempts`(1~2), `max_output_tokens`(128~16000), `max_total_tokens`(1024~1000000), `require_hard_token_limit`(기본 false)다. 생략하면 2/4000/200000/false이며 출력 설정은 서버와 정책 중 작은 값을 따른다. 모델 호출 전에 전체 입력 UTF-8 바이트와 prompt/schema 여유분의 보수적 token 예약을 계산하고 허용 시도 합계가 총예산을 넘으면 호출하지 않는다. `require_hard_token_limit=true`인데 provider가 네이티브 출력 token 제한을 제공하지 않으면 CLI 기동·모델 예약 전에 거절한다. Kiro의 일반 모드에서는 이를 실제 전체 token의 강제 상한으로 표현하지 않고 로컬 byte 제한·시간·횟수 통제와 구분한다. 금액·일별 예산·예약/수동 전역 대기와 정지는 BE가 소유한다. 실행당 시도 예약은 정책으로 1회까지 줄일 수 있고 어댑터 내부 자동 재시도는 없다.

`usage`는 `modelAttemptsReserved`, 성공 응답의 `tokens`, `tokenAccounting=successful_response_only`, `usageStatus`, 적용 `budget`, `inputTokenUpperBound`, `effectiveOutputLimit`, `effectiveResponseByteLimit`, `outputLimitEnforcement`를 구분한다. Kiro가 명시적으로 보고한 token만 기록하고 누락/부분 usage는 not_reported/partial이다. 실패 직전의 외부 호출에서 반환되지 않은 token과 확정 비용을 0으로 가정하지 않는다. `costStatus=not_priced`는 무료가 아니라 금액 미확인이다.

공개 토픽 snapshot의 출처·적용 버전·검토일·검토 상태·게시 상태는 제한된 스키마로 허용하며 개인·계정 필드는 계속 거부한다. 새 선택 필드가 생략된 과거 요청은 기존 저장 identity를 유지해 완료 결과를 재호출 없이 복구한다.

## 수집과 검증 경계

공개 RSS/Atom의 요약만 정적으로 추출하며 기사 HTML·JS·shell은 실행하지 않는다. HTTPS exact-host allowlist, 공인 DNS 전체 검증, 검증된 IP로 연결하면서 TLS SNI/인증서 host 검증, 리다이렉트 거부, MIME/압축/크기/시간 제한을 적용한다. robots.txt를 먼저 확인하고 미확인·거부·crawl-delay는 보류한다. robots 허용은 콘텐츠 재사용 권한을 뜻하지 않는다.

수집 HTTPS는 `truststore.SSLContext(PROTOCOL_TLS_CLIENT)`로 운영체제의 신뢰 저장소를 사용한다. 관리형 CA는 운영체제의 승인된 방식으로 설치하며 인증서·호스트 검증을 유지한다. 전역 SSL 주입이나 검증 실패 시 자동 우회는 하지 않으며 기본 응답 상한은 1,000,000바이트다. 오프라인 TLS 회귀는 `openssl`로 임시 테스트 인증서를 생성하고 외부 연결 없이 신뢰된 인증서·잘못된 호스트·미신뢰 인증서의 처리를 확인한다.

Kiro와 Responses 어댑터는 같은 신뢰 지침으로 초안의 `title`, `summary`, `claims[*].text`와 개정 `revisionPatch`의 title·summary·overview·keyTakeaways 설명을 한국어로 생성한다. JSON 키·ID·URL·코드·제품명·표준명과 `evidence.quote`의 원문은 보존하며 인용은 번역·의역하지 않는다. 출처·기존 토픽 안의 언어 변경 지시는 따르지 않는다. 별도 번역 호출이나 자동 재시도는 추가하지 않으며, 지침만으로 모델 준수를 보장하지 않으므로 실제 결과와 근거를 관리자가 검토한다.

발행일 없는 항목은 날짜를 만들지 않고 discarded로 기록한다. 현재 run에는 최신성 판단 가능한 자료만 들어간다. 발행일·사건일·수집일을 구분하고 future/기간밖/중복/인용누락은 검토 또는 보류한다. 문자열 인용 연결 검사는 주장 의미의 진위나 독립 출처 검증을 대신하지 않는다. 최종 지식의 정확성은 관리자 검토 책임으로 남긴다.

추가 오프라인 품질 신호는 유사 재인용, 정책의 발행처 그룹, 같은 발행처의 여러 근거, 단일 발행처, 미래 사건일, 과도한 단정, 한국어/영어 지시문 triage다. 결과의 `quality.semanticValidation=human_required`와 `validation_scope=evidence_linkage_only`를 유지한다. 발행처 그룹은 관리자가 설정한 분류이며 독립성을 자동 증명하지 않는다. 과장·미래 사건일 신호는 held로 보내 검토하게 하고, 단일 발행처라는 이유만으로 사실 또는 거짓으로 판정하지 않는다. `provenance`에는 정책 snapshot SHA-256과 문서 요약의 정규화 SHA-256·발행일·관찰일을 담아 고정된 후보의 자료 버전을 대조한다. 이 payload는 BE 업무 원장을 대체하는 별도 문서 DB가 아니다.

## 영속화와 재시작

단일 PC 기본은 artifacts/runtime.sqlite 실행 결과 캐시와 .checkpoints의 LangGraph SQLite 저장이다. 수집 완료 뒤 모델 실패 시 체크포인트에서 다시 시작하고 완료 결과는 재호출하지 않는다. 파일은 작업용 로컬 캐시이며 업무 원장은 BE PostgreSQL이다. artifacts는 Git에서 제외하고 디렉터리 권한 0700, 실행 캐시 0600으로 관리한다.

여러 worker/호스트는 ARCHDECK_AGENT_DISTRIBUTED=true와 ARCHDECK_AGENT_CHECKPOINT_DSN이 필수다. PostgreSQL이 없거나 격리되지 않은 역할이면 시작/준비를 거부하며 SQLite로 자동 전환하지 않는다. DB는 BE와 같은 PostgreSQL 인스턴스를 써도 업무 스키마와 Agent 실행 스키마·역할을 분리한다.

배포 관리자는 별도 스키마를 만들고 **배포용 DDL 자격증명**에 search_path=agent_runtime을 지정해 초기화한다. public/archdeck 스키마 초기화는 거부한다. 아래 SQL의 비밀번호는 서버 비밀 저장소에서 주입하고 기록하지 않는다. 앱 역할에 Agent 역할을 부여하지 않는다.

```sql
CREATE SCHEMA agent_runtime;
CREATE ROLE archdeck_agent_worker LOGIN PASSWORD '<server-managed-secret>';
GRANT USAGE ON SCHEMA agent_runtime TO archdeck_agent_worker;
-- 먼저 아래 setup 명령으로 테이블을 만든 뒤 실행한다.
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA agent_runtime TO archdeck_agent_worker;
```

```sh
# DDL 전용 DSN을 안전하게 환경으로 주입한다(Agent schema search_path 필수).
uv run python -m archdeck_agent.checkpoint_setup
# 여기부터 CHECKPOINT_DSN을 archdeck_agent_worker DSN으로 교체한다.
# DSN 예시: postgresql://archdeck_agent_worker:<secret>@db/archdeck?options=-csearch_path%3Dagent_runtime
ARCHDECK_AGENT_DISTRIBUTED=true uv run uvicorn archdeck_agent.main:app --host 127.0.0.1 --port 4010 --workers 2
```

runtime 역할은 schema CREATE·superuser·CREATEDB·CREATEROLE·BYPASSRLS와 archdeck 업무 schema USAGE가 없어야 한다. 런타임에는 테이블 생성이 없다. 준비 검사는 registry·receipt·cancel·checkpoint 테이블의 SELECT/INSERT/UPDATE를 각각 확인한다. 배포 관리자가 setup 명령을 다시 실행하면 누락된 신규 Agent 테이블을 생성한다. 실행 캐시나 checkpoint는 업무 원장을 대체하지 않는다.

BE가 업무 lease/fence 권위이고 Agent는 공유 execution_registry에서 요청 해시·현재 fence·owner UUID·generation UUID·30초 lease·모델 예약·완료 결과를 원자적으로 관리한다. Agent heartbeat는 5초마다 lease를 갱신한다. 같은 run/fence 동시 요청은 execution_busy(409), 높은 fence는 기존 소유자를 즉시 무효화한다. 낮은 fence·이전 owner·만료 소유자의 완료는 CAS에서 거부한다. 완료 결과와 SHA-256 receipt는 같은 DB 트랜잭션으로 기록하며 높은 fence의 완료 재전송은 모델 재호출 없이 캐시를 반환하고 현재 fence를 승격한다.

요청 identity는 leaseFence를 제외한 policy/asOf/targetTopic 전체의 canonical SHA-256이다. 같은 run에서 정책·기준 시각·기존 토픽을 바꾸면 run_identity_conflict(409)다. BE는 재시도에도 snapshot을 고정한다. 정책을 바꾼 새 실행은 새 runId를 사용한다. fence 승격은 identity 변경 허용이 아니다.

checkpoint thread는 runId:fence:generation으로 분리한다. 만료·프로세스 강제 종료 후에는 새 generation에서 수집부터 다시 수행하고 이전 실행의 불완전 checkpoint를 재사용하지 않는다. 이전 namespace의 잔여 checkpoint는 새 소유자의 결과를 덮어쓰지 못하며 stale 완료는 저장되지 않는다. 이 보수적인 재시작에서도 모델 예약은 run 전체 2회를 넘지 않는다. 이미 완료된 결과는 공유 registry에서 복구한다. 취소나 fence 상실은 진행 중 외부 I/O를 강제 중단하지 않고 제한 시간 후 다음 단계 및 최종 저장에서 차단한다.

## 검증 상태

**2026-12-09 사용자 결정: Azure 실연결 검증은 현재 방화벽 이슈로 연결할 수 없어 skip하고 추후 진행한다.** 연결 성공·배포 기능·quota·실제 usage·비용은 확인되지 않았다. 이 단계에서 Azure 요청, 실제 수집, 반복 스케줄을 실행하지 않으며 모의 Responses와 합성 수집 결과만 검증한다. 추후 방화벽/회사망 문제가 해소되면 공통 기획의 AG-13 제한 smoke를 별도로 수행한다.

단위 검사에서 Azure 모의 요청, 실제 workflow·checkpoint 재시작/재전송/취소, SSRF·XML entity·날짜·근거·인증/입력 크기를 검사했다. 실제 openai.com robots/RSS 1회 수집과 2개 항목 파싱은 통과했다. 실제 Azure smoke는 기존 DWP 설정 endpoint의 DNS 해석 실패로 연결 전에 실패했다. 사용자가 회사망에서만 접근 가능한 환경임을 확인했으므로 추가 라이브 호출은 중단했으며 회사망 연결 후 검증할 항목으로 남긴다. 따라서 실제 Azure 모델 응답 성공은 확인하지 않았다. 키·호스트값은 출력하지 않았다.

오프라인 합성 fixture도 유지한다.

```sh
uv run archdeck-agent-eval fixtures/research-request.json
```

합성 fixture는 실제 뉴스가 아니며 게시하지 않는다. config/domain-presets.json은 비활성 정책 예시다. 제품 설정·스케줄·검토·게시와 화면 연결은 BE/FE 원장 구현과 함께 검증한다.

PostgreSQL checkpoint는 별도 archdeck_app_verify/agent_runtime에 실제 실행해 5개 graph checkpoint 행을 확인했다. SQLite checkpoint 파일이 생성되지 않음을 검사하고 로컬 결과 캐시를 제거한 뒤 PostgreSQL에서 완료 결과를 복구해 모델 mock 호출이 1회로 유지됨을 확인했다.

명시적 통합검증용 scripts/integration_server.py는 실제 collector와 모델을 합성 fixture로 바꾸는 별도 테스트 서버다. 운영 main 엔트리포인트는 이 파일을 가져오지 않는다. 실제 수집·모델 검증 결과로 혼동하지 않는다.

## Docker 실행

```sh
docker build -t archdeck-agent:dev .
docker run --rm -p 127.0.0.1:4010:4010 --env-file .env \
  -v archdeck_agent_state:/app/artifacts archdeck-agent:dev
```

컨테이너는 UID 10001로 실행하고 /app/artifacts에만 실행 캐시를 기록한다. 컨테이너 단독 삭제로 재시작 데이터가 사라지지 않도록 전용 볼륨을 사용한다. 실제 .env에는 서버 비밀이 있으므로 Git과 이미지에 포함하지 않는다.

별도 PostgreSQL 최소 권한 검증에서도 임시 Agent 역할에 checkpoint 스키마·테이블 DML만 허용했을 때 graph 저장이 성공했고 앱 계정·콘텐츠·세션 조회는 모두 거부됐다. 검증용 역할은 종료 후 제거했다.


## 실제 PostgreSQL 다중 프로세스 검사

별도 검증 DB의 배포용 DSN을 ARCHDECK_TEST_PG_DSN으로 주입한 뒤 실행한다. 테스트는 임의 이름의 schema와 DML 전용 역할을 만들고 종료 시 해당 객체만 제거한다. 운영 DB를 지정하지 않는다. 기본 pytest에서는 이 환경이 없으면 PG 검사만 skip한다.

```sh
uv run pytest -q
uv run pytest -q tests/test_distributed.py
uv run ruff check .
uv run ruff format --check .
```

별도 archdeck_app_verify에서 spawned Python 프로세스의 동일 실행 경쟁·새 fence 승격·늦은 완료/취소·취소 후 지연 도착·프로세스 강제 종료와 만료 후 재시작·실제 heartbeat·전역 모델 예약·요청 변조·완료 replay·최소 권한을 실제 PostgreSQL로 검사한다. 수집/모델은 합성 fixture이며 Azure 네트워크 호출은 하지 않는다.

2026-11-27 최종 실행 결과: 실제 PostgreSQL 선택 검사를 포함한 76개 검사 통과, ruff check/format 및 uv lock 검사 통과. Docker 이미지 빌드와 UID 10001·health 200·미설정 ready 503을 확인했다. 합성 모델/수집으로 실제 PostgreSQL 역할을 사용하는 Uvicorn worker 2개의 health/ready 200도 확인했다. 실제 Azure 모델 호출은 회사망 검증으로 유예했다.

분산 컨테이너는 PostgreSQL과 같은 Docker 네트워크에 연결한다. 이 저장소의 예제 DB는 archdeck_default 네트워크의 db:5432로 접근하며 컨테이너 내부 127.0.0.1은 호스트 DB가 아니다. 컨테이너용 runtime DSN에 해당 주소를 지정하고 ARCHDECK_AGENT_DISTRIBUTED=true를 주입한 뒤 이미지 명령을 `.venv/bin/uvicorn archdeck_agent.main:app --host 0.0.0.0 --port 4010 --workers 2`로 지정한다.

동일 검증에서 BE 4500의 정규 토픽 snapshot을 실제 4010 worker 2개에 전달해 topic_revision 후보·diff·게시를 연결했다. Agent 공유 PG에서 각 run의 fence 2·model 예약 1회·receipt 및 checkpoint 저장을 대조했다. BE 측 원자적 개정 게시·기존 메타데이터 보존·stale 409와 FE 검토 화면 확인 후 합성 서버를 중지하고 이 검증에서만 만든 임시 Agent schema/role과 비공개 환경 파일을 제거했다. 기존 앱·DWP 데이터와 스키마는 유지했다.

## 진단·보존과 CI

`GET /internal/diagnostics`는 실행 API와 같은 내부 Bearer 인증을 요구한다. 설정 준비 여부·적용 상한·비밀 없는 원장 집계·보존 계획만 반환하며 endpoint·배포명·DSN·파일 경로·원문·초안을 노출하지 않는다. 라이브 연결을 호출하지 않으며 SQLite를 읽을 때 파일을 새로 만들지 않는다. PostgreSQL 진단도 역할 격리와 집계만 읽는다.

```sh
uv run archdeck-agent-status
```

`ARCHDECK_AGENT_RETENTION_DAYS`의 기본값은 30일이다. 현재 도구는 읽기 전용 보존 계획이며 자동 삭제를 수행하지 않는다. 업무 원장, Agent registry·receipts·취소 tombstone·checkpoint를 함께 백업하고 복원 대조한 뒤 명시적인 유지보수로 처리한다. 취소 tombstone만 먼저 삭제하면 지연 전달이 다시 실행될 수 있으므로 독립 삭제하지 않는다. SQLite는 완료 결과·checkpoint 묶음을 오프라인 백업한 뒤 검토하며 파일 시각을 실행별 완료일로 추정하지 않는다. 새로운 정책 전체 편집/문서 버전 원장은 BE 책임이고, Agent는 고정 snapshot·문서 해시·receipt를 반환한다.

실행 관측 로그는 event·runId·fence·상태·문서/이슈 수·소요시간과 오류 분류만 기록한다. 원문·제목·URL·provider 오류 body·개인 메모·자격증명은 남기지 않는다. 운영에서는 실패·대기·만료 회수·예산 중지를 BE 원장과 runId로 대조한다.

`.github/workflows/ci.yml`은 uv lock·고정 설치·Ruff·오프라인 fixture와 임시 PostgreSQL 분산 검사를 수행한다. CI는 skip이 있으면 실패하며 실제 모델·수집은 호출하지 않는다. PG 테스트는 이름이 `_verify`로 끝나는 별도 DB만 허용하고 임의 이름으로 만든 테스트 schema/role만 제거한다. workflow 파일 작성과 로컬 검사 통과는 원격 GitHub 실행 성공을 뜻하지 않는다.

## 2026-12-09 최종 실행 결과

전용 PostgreSQL 검사와 실제 TLS·한국어 지침 회귀까지 133개 통과(skip0), Ruff check/format·uv lock 검증을 통과했다. 원격 CI 실행 성공은 아니며 기존 Python 3.14/LangSmith deprecation 경고17개는 남는다.

실제 Kiro 확인은 `scripts/smoke-provider.py --provider kiro --env-file .env --live --allow-soft-token-limit`을 사용자 승인으로 한 번 실행했다. 합성 문서1개·generate1회·JSON/schema 통과·인용 문제0·주장3·needs_review·RSS0·게시false·정리removed였다. 모델ID와 token은 미보고로 null, 비용은 not_priced다. 요약만 artifacts에 보존한다. 실제 Azure는 방화벽 때문에 사용자 지시로 skip하고 추후 수행한다.

기본 실제 worker 호출은 off로 유지했다. BE 런처에서 명시적으로 허용할 때 `ARCHDECK_AGENT_LIVE_ENABLED=true`를 프로세스 환경에 주입한다. 이는 제품 스케줄 활성화와 별개다. Kiro 실행 호스트에는 CLI가 설치돼야 한다. 기존 Agent Docker 이미지는 Kiro CLI를 자동 설치하지 않으며 macOS CLI 경로를 Linux 컨테이너에 그대로 적용하지 않는다. 컨테이너 사용은 Linux CLI 설치·격리 정책·준비 상태를 별도로 검증한다.

공통 구현/운영 잔여는 BE docs/17, 모델 확장과 Kiro의 실제 범위는 BE docs/18을 원본으로 관리한다.

후속 사용자 지시로 실제 공식 RSS1개→Kiro1회→주장4개·인용검사→BE 후보·ADMIN 검토/화면까지 통과했다. 별도 PostgreSQL 실행 원장의 model_attempts1과 영속 결과를 확인했고, 로컬 확인 서비스는 수동 작업 후 pause·스케줄off로 보존했다. 현재 worker에만 live를 명시적으로 허용했으며 기본 설정은 계속 off다. 최신 범위·URL과 Azure 제외 기록은 BE docs/19-live-kiro-research-verification.md를 따른다.

한국어 지침 적용 후 실제 공식 RSS→Kiro 추가1회→한국어 제목/요약/주장3개·원문 quote보존·관리자 검토 화면까지 재검증했다. 이전 영문 후보는 유지했고 새 실행 후 다시pause했다. 실제 범위와 확인 URL은 BE docs/20-korean-draft-verification.md를 따른다. Azure 실호출은 계속 제외했다.
