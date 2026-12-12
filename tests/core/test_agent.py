"""에이전트 조립 검증 — 툴 등록·스킬 필터 (DURO-42).

TestModel로 결정론적으로 돌린다 (실제 LLM 호출·API 키 없음).

응답 조립(steps를 코드가 채우는 것)은 tests/core/test_response.py 에서 검증한다 (DURO-44).
"""
from types import SimpleNamespace

import pytest
from pydantic_ai import ModelResponse
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import (
    DeferredToolRequests,
    DeferredToolResults,
    ToolApproved,
    ToolDenied,
)

from kukie_agent import agent as agent_module
from kukie_agent.agent import agent
from kukie_agent.deps import Deps
from kukie_agent.guardrail import hook
from kukie_agent.guardrail.action_plan import ActionPlan
from kukie_agent.kubectl import KubectlResult
from kukie_agent.response import build_response
from kukie_agent.skills import PRIVATE, SHARED
from kukie_agent.tools import mutate
from kukie_agent.tools.mutate import MUTATING_TOOLS

from helpers import sync


def _deps(shared: bool = False) -> Deps:
    return Deps(context="kind-dev", namespace="study", skill=SHARED if shared else PRIVATE)


# LLM이 채우는 칸만 — steps 는 스키마에 없다 (코드가 채움)
GOOD_RESPONSE = {
    "narration": "결과입니다.",
    "finding": None,
    "suggested_next_action": None,
}


# ── 툴 등록 + 스킬 필터 ─────────────────────────────────────

READ_ONLY = {"list_resources", "explain_command", "describe_resource", "get_events", "get_logs",
             "list_repo_dir", "read_repo_file", "render_app"}      # 레포 읽기 3종 (DURO-151) — 연결 여부와 상관없이 늘


@pytest.mark.parametrize("shared,expected", [
    (False, READ_ONLY),                     # Private — 읽기(kubectl 5종 + 레포 3종)만, 변경 툴은 아예 없다
    # Shared — 읽기 + 변경 (변경은 가드레일 훅 → 승인 카드) + PR 길 변경 (DURO-134, 역시 Shared 에만)
    (True, READ_ONLY | MUTATING_TOOLS | {"propose_git_change"}),
])
def test_공개_범위별로_허용된_툴만_LLM에게_노출된다(shared, expected):
    m = TestModel(call_tools=[], custom_output_args=GOOD_RESPONSE)
    with agent.override(model=m):
        agent.run_sync("파드 보여줘", deps=_deps(shared))
    exposed = {t.name for t in m.last_model_request_parameters.function_tools}
    assert exposed == expected


MUTATION_CASES = [
    (
        "apply_manifest",
        {
            "manifest_yaml": "kind: Pod\nmetadata:\n  name: nginx\n",
            "namespace": "study",
            "intent": "nginx Pod를 만든다.",
            "expected_effects": ["Pod가 생성된다."],
            "side_effects": ["클러스터 자원을 사용한다."],
        },
    ),
    (
        "scale_resource",
        {
            "kind": "deployment",
            "name": "nginx",
            "replicas": 3,
            "namespace": "study",
            "intent": "replica를 늘린다.",
            "expected_effects": ["replica가 3개가 된다."],
            "side_effects": ["자원 사용량이 늘어난다."],
        },
    ),
    (
        "rollout_restart",
        {
            "kind": "deployment",
            "name": "nginx",
            "namespace": "study",
            "intent": "배포를 재시작한다.",
            "expected_effects": ["Pod가 순차 교체된다."],
            "side_effects": ["일시적으로 가용 Pod 수가 줄 수 있다."],
        },
    ),
    (
        "delete_resource",
        {
            "kind": "deployment",
            "name": "nginx",
            "namespace": "study",
            "intent": "실습 배포를 삭제한다.",
            "expected_effects": ["Deployment가 삭제된다."],
            "side_effects": ["서비스가 중단된다."],
        },
    ),
]


@pytest.mark.parametrize(("tool_name", "args"), MUTATION_CASES)
def test_등록된_mutation은_모두_Hook을_거쳐_Deferred요청이된다(
    monkeypatch, hook_passes, tool_name, args
):
    def forbidden_handler(*args, **kwargs):
        pytest.fail("승인 전에 mutation handler를 실행하면 안 된다")

    monkeypatch.setattr(mutate, "run_kubectl", forbidden_handler)

    def model_call(messages, info):
        return ModelResponse(parts=[ToolCallPart(
            tool_name=tool_name,
            args=args,
            tool_call_id=f"call-{tool_name}",
        )])

    with agent.override(model=FunctionModel(model_call)):
        result = agent.run_sync("변경해줘", deps=_deps(shared=True))

    assert isinstance(result.output, DeferredToolRequests)
    assert result.output.approvals[0].tool_name == tool_name
    assert sync(ActionPlan.find_by_call_id(f"call-{tool_name}")).status == "WAITING_APPROVAL"


def test_ToolApproved_재개는_기존_history와_handler를_한번_사용한다(
    monkeypatch, hook_passes
):
    executions = []

    def actual_run(command, **kwargs):
        executions.append((command, kwargs))
        return KubectlResult(
            command="kubectl scale deployment nginx --replicas=3 -n study",
            stdout="scaled\n",
            stderr="",
            success=True,
            exit_code=0,
        )

    monkeypatch.setattr(mutate, "run_kubectl", actual_run)

    def model_call(messages, info):
        return ModelResponse(parts=[ToolCallPart(
            tool_name="scale_resource",
            args=dict(MUTATION_CASES[1][1]),
            tool_call_id="call-123",
        )])

    with agent.override(model=FunctionModel(model_call)):
        pending_result = agent.run_sync("변경해줘", deps=_deps(shared=True))
    history = pending_result.all_messages()

    with agent.override(model=TestModel(call_tools=[], custom_output_args=GOOD_RESPONSE)):
        resumed = agent.run_sync(
            deps=_deps(shared=True),
            output_type=[SHARED.output_fn, DeferredToolRequests],
            message_history=history,
            deferred_tool_results=DeferredToolResults(
                approvals={"call-123": ToolApproved()}
            ),
        )

    assert resumed.output.narration
    assert len(executions) == 1
    assert sync(ActionPlan.find_by_call_id("call-123")).status == "APPLIED"


def test_ToolDenied_재개는_2차Hook과_handler를_호출하지않는다(
    monkeypatch, hook_passes
):
    def forbidden_handler(*args, **kwargs):
        pytest.fail("거절 전·후에 mutation handler나 2차 Hook을 실행하면 안 된다")

    monkeypatch.setattr(mutate, "run_kubectl", forbidden_handler)

    def model_call(messages, info):
        return ModelResponse(parts=[ToolCallPart(
            tool_name="scale_resource",
            args=dict(MUTATION_CASES[1][1]),
            tool_call_id="call-123",
        )])

    with agent.override(model=FunctionModel(model_call)):
        pending_result = agent.run_sync("변경해줘", deps=_deps(shared=True))
    assert isinstance(pending_result.output, DeferredToolRequests)

    monkeypatch.setattr(hook, "run_kubectl", forbidden_handler)

    with agent.override(model=TestModel(call_tools=[], custom_output_args=GOOD_RESPONSE)):
        resumed = agent.run_sync(
            deps=_deps(shared=True),
            output_type=[SHARED.output_fn, DeferredToolRequests],
            message_history=pending_result.all_messages(),
            deferred_tool_results=DeferredToolResults(
                approvals={"call-123": ToolDenied("사용자가 거절했습니다.")}
            ),
        )

    assert resumed.output.narration


def test_응답은_KukieResponse_형식으로_강제된다():
    m = TestModel(call_tools=[], custom_output_args=GOOD_RESPONSE)
    with agent.override(model=m):
        result = agent.run_sync("파드 보여줘", deps=_deps())
    assert result.output.narration
    assert result.output.steps == []


def test_Agent는_일반응답과_Deferred요청을_output으로_허용한다():
    assert agent.output_type == [build_response, DeferredToolRequests]


# ── 지시문 (DURO-100) ───────────────────────────────────────

def _instructions(shared: bool) -> str:
    ctx = SimpleNamespace(deps=_deps(shared))
    return "\n".join([agent_module.BASE_PROMPT, agent_module.add_target(ctx), agent_module.add_skill_prompt(ctx)])


@pytest.mark.parametrize("shared", [False, True])
def test_지시문은_옛_모드를_지나간_것으로만_말한다(shared):
    """학습/진단/실습 모드는 없앴다 — 모드 전환을 안내하는 문장이 남으면 모델이 없는 기능을 권한다.
    단 옛 대화 기록의 모드 거절에 끌리지 않게 하는 규칙 8 하나는 남긴다 (#60 / DURO-85, 리뷰)."""
    text = _instructions(shared)
    # 8번 한 규칙만 뗀다 — 9번이 생겨도 그 안의 모드 낱말은 검사에 남게 (리뷰)
    rule = agent_module.BASE_PROMPT.split("\n\n")[0].split("\n8. ")[1].split("\n9. ")[0]
    assert "지금 노출된 툴이 정한다" in rule and "모드들로의 전환은 안내하지 마라" in rule
    assert "어디서 되는지 안내하는 것은 옳다" in rule   # Private 의 Shared 안내를 누르지 않게 (리뷰)
    rest = text.replace("8. " + rule, "")
    for word in ("모드", "학습", "진단", "실습"):
        assert word not in rest, word


def test_변경_툴은_요청이_있을_때만_부르라고_한다():
    assert "바꿔 달라고 요청했을 때만" in agent_module.BASE_PROMPT


def test_Private_지시문은_Shared_대화와_직접_실행할_명령을_안내한다():
    text = agent_module.add_skill_prompt(SimpleNamespace(deps=_deps(False)))
    assert "Shared 대화" in text and "kubectl" in text


# ── 재시도 (DURO-66 ③·④) ────────────────────────────────────

def test_응답_형식_실패는_run_안에서_두번까지_흡수한다():
    """출력 검증 실패(B 유형)가 서버 503 까지 올라오기 전에 run 안에서 먼저 재시도한다."""
    assert agent._max_output_retries == 2
    assert agent._max_tool_retries == 1          # 툴 재시도 예산은 건드리지 않는다


def test_build_model은_test와_접두어_없는_이름을_그대로_둔다():
    from kukie_agent.agent import _build_model

    assert _build_model("test") == "test"
    assert _build_model("gpt-4o") == "gpt-4o"    # 공급자 미지정 → pydantic-ai 가 해석


def _http_libs():
    """공급자 SDK 가 예외를 던질 수 있는 HTTP 라이브러리 — pydantic-ai 2.3x 는 httpx, 2.4x 는 httpx2 도.
    (httpx2 가 깔려 있어도 2.3x 의 SDK 는 httpx 로 통신하므로 agent 가 고른 목록을 그대로 쓴다.)"""
    from kukie_agent import agent as agent_module

    return list(agent_module._HTTP_LIBS)


def test_build_model은_실제_공급자에_HTTP_재시도_전송층을_끼운다(monkeypatch, caplog):
    import pydantic_ai.retries as retries

    from kukie_agent.agent import _build_model

    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    model = _build_model("anthropic:claude-sonnet-4-6")

    http_client = model.client._client                       # anthropic SDK 가 감싼 HTTP 클라이언트
    transports = tuple(
        cls for name in ("AsyncHTTPX2TenacityTransport", "AsyncTenacityTransport")
        if (cls := getattr(retries, name, None)) is not None
    )
    assert isinstance(http_client._transport, transports)   # 설치된 스택(httpx2 / httpx)에 맞는 재시도 전송층
    assert http_client.timeout.read == 600                   # 기본 5초는 LLM 에 너무 짧다
    assert http_client.timeout.connect == 5
    assert "HTTP 재시도 없이" not in caplog.text             # 폴백(재시도 없음)으로 빠지지 않았다


@pytest.mark.parametrize("lib", _http_libs(), ids=lambda lib: lib.__name__)
@pytest.mark.parametrize(("status", "expected"), [
    (429, True), (500, True), (503, True),          # 레이트리밋·서버 오류 → 다시 보내면 풀린다
    (400, False), (401, False), (404, False),       # 잘못된 요청·키 → 다시 보내도 같은 답
])
def test_HTTP_재시도는_429와_5xx만(lib, status, expected):
    from kukie_agent.agent import _retryable

    request = lib.Request("POST", "https://api.example")
    error = lib.HTTPStatusError("x", request=request, response=lib.Response(status, request=request))
    assert _retryable(error) is expected


@pytest.mark.parametrize("lib", _http_libs(), ids=lambda lib: lib.__name__)
def test_HTTP_재시도는_네트워크와_타임아웃도_포함한다(lib):
    from kukie_agent.agent import _retryable

    assert _retryable(lib.ReadTimeout("t")) is True
    assert _retryable(lib.ConnectError("c")) is True
    assert _retryable(ValueError("x")) is False


def test_Claude_모델이면_답_양식이_조각으로_오게_fine_grained_tool_streaming을_켠다():
    # Claude 는 도구 입력을 다 만든 뒤 한 번에 보낸다 — 켜지 않으면 답 미리보기(KUKIE_STREAM_ANSWER)가 끝에 한꺼번에 온다
    assert agent_module._model_settings("anthropic:claude-sonnet-5-5") == {"anthropic_eager_input_streaming": True}
    # OpenAI 는 원래 조각으로 보낸다
    assert agent_module._model_settings("openai-responses:gpt-6-luna") is None
    assert agent_module._model_settings("test") is None
