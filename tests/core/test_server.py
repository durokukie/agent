"""로컬 서버 검증 — 가짜 의존성과 실제 mutation 승인 batch를 함께 다룬다."""
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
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

from helpers import FAKE_COMMAND, chat_model, pending_ticket, ready_plan, sync
from kukie_agent import server
from kukie_agent.agent import agent
from kukie_agent.guardrail import hook
from kukie_agent.guardrail.action_plan import ActionPlan
from kukie_agent.kubectl import KubectlResult
from kukie_agent.tools import mutate


@pytest.fixture
def client(dev_auth, fresh_session, fake_kubeconfig, kubectl_ok, plan_dir):
    return TestClient(server.app)


# ── 세션 ─────────────────────────────────────────────────────

def test_세션_시작은_kubeconfig의_대상을_돌려준다(client):
    r = client.post("/session")
    assert r.status_code == 200
    # 로컬 개발엔 방이 없어 변경까지 시험할 수 있는 Shared 로 연다 (DURO-100)
    assert r.json() == {"context": "kind-dev", "namespace": "study", "skill": "Shared", "pending": []}
    assert client.get("/session").json()["skill"] == "Shared"


def test_세션_없이_채팅하면_409(client):
    assert client.post("/chat", json={"text": "파드"}).status_code == 409
    assert client.get("/session").status_code == 409


def test_kubeconfig를_못_읽으면_503(client, monkeypatch):
    def boom():
        raise server.KubeconfigError("current-context 없음")
    monkeypatch.setattr(server, "read_kubeconfig", boom)
    assert client.post("/session").status_code == 503


@pytest.mark.parametrize("raised", [
    FileNotFoundError("kubectl 없음"),                      # 미설치 (OSError 계열)
    __import__("subprocess").TimeoutExpired("kubectl", 10),  # 응답 없음
])
def test_kubectl_실행_자체가_실패해도_KubeconfigError로_잡힌다(monkeypatch, raised):
    """returncode 검사를 못 가보는 예외(미설치·타임아웃)도 503 경로에 태운다 — 500 으로 새지 않게."""
    from kukie_agent.kubectl import config as kubeconfig

    def boom(*a, **kw):
        raise raised
    monkeypatch.setattr(kubeconfig.subprocess, "run", boom)
    with pytest.raises(kubeconfig.KubeconfigError):
        kubeconfig.read_kubeconfig()


# ── 채팅: 답변 경로 ─────────────────────────────────────────

def test_채팅은_answer와_조립된_KukieResponse를_돌려준다(client):
    client.post("/session")
    with agent.override(model=chat_model("파드 하나 떠 있어요")):
        r = client.post("/chat", json={"text": "파드 보여줘"})
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "answer" and body["skill"] == "Shared"
    assert body["response"]["narration"] == "파드 하나 떠 있어요"
    assert body["response"]["steps"][0]["command"] == FAKE_COMMAND   # 사실 칸 = 실행 기록 (DURO-44)


def test_다음_행동은_HTTP로_전달되고_스킬을_바꾸지_않는다(client):
    client.post("/session")
    suggestion = "컨테이너 로그를 확인해 보세요."
    model = TestModel(call_tools=[], custom_output_args={
        "narration": "추가 로그 확인이 필요합니다.",
        "finding": None,
        "suggested_next_action": suggestion,
    })
    with agent.override(model=model):
        result = client.post("/chat", json={"text": "다음에 무엇을 할까요?"})
    assert result.status_code == 200
    body = result.json()
    assert body["kind"] == "answer"
    assert body["response"]["suggested_next_action"] == suggestion
    assert "suggested_transition" not in body["response"]
    assert body["response"]["steps"] == []
    session = client.get("/session").json()
    assert session["skill"] == "Shared"
    assert session["pending"] == []


def test_대화_기록은_턴_사이에_이어진다(client):
    client.post("/session")
    with agent.override(model=chat_model()):
        client.post("/chat", json={"text": "첫 질문"})
        n_after_first = len(server._session.history)
        client.post("/chat", json={"text": "둘째 질문"})
    assert len(server._session.history) > n_after_first


# ── 옛 앱의 /mode (DURO-100) ─────────────────────────────────

@pytest.mark.parametrize("text", ["/mode 실습", "/mode 학습", "/mode 없는모드"])
def test_mode_입력은_LLM을_부르지_않고_아무것도_바꾸지_않는다(client, monkeypatch, text):
    """모드는 없어졌다. 버튼이 남은 옛 앱이 보내도 known=False 로만 답한다."""
    client.post("/session")

    async def no_llm(*args, **kwargs):
        raise AssertionError("/mode 는 LLM 을 부르지 않는다")
    monkeypatch.setattr(server, "_run_agent", no_llm)
    r = client.post("/chat", json={"text": text})
    assert r.json() == {"kind": "mode", "skill": "Shared", "known": False}
    assert client.get("/session").json()["skill"] == "Shared"
    assert server._session.history == []


# ── 승인 대기: 잠금과 티켓 분기 ──────────────────────────────

def _fake_result(output):
    return SimpleNamespace(
        output=output,
        all_messages=lambda: ["기록"],
        response=SimpleNamespace(provider_name="openai", model_name="luna"),
    )


@pytest.mark.asyncio
async def test_서버_run은_스킬응답과_Deferred출력을_모두_유지한다(client, monkeypatch):
    client.post("/session")
    seen = {}

    async def fake_agent_run(**kwargs):
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(server.agent, "run", fake_agent_run)

    await server._run_agent(server._session, user_prompt="nginx를 늘려줘")

    assert seen["output_type"] == [
        server._session.skill.output_fn,
        DeferredToolRequests,
    ]


def test_티켓은_Plan_DTO와_원본_Deferred요청을_보관한다(client):
    client.post("/session")
    plan, ticket = pending_ticket("c1")

    payload = sync(server._to_payload(server._session, _fake_result(ticket)))

    assert payload["kind"] == "approval"
    approval = payload["approvals"][0]
    assert approval["tool_call_id"] == "c1"
    assert approval["plan_id"] == plan.id
    assert approval["tool"] == "scale_resource"
    assert "args" not in approval
    assert server._session.pending is ticket
    assert server._session.history == ["기록"]
    assert client.get("/session").json()["pending"] == ["c1"]


def test_새_Deferred_batch와_answer는_이전_결정을_초기화한다(client):
    from kukie_agent.skills.base import KukieResponse

    client.post("/session")
    server._session.decisions = {"old": ToolApproved()}
    _, ticket = pending_ticket("c1")

    sync(server._to_payload(server._session, _fake_result(ticket)))

    assert server._session.decisions == {}
    server._session.decisions["c1"] = ToolApproved()

    sync(server._to_payload(
        server._session,
        _fake_result(KukieResponse(narration="완료")),
    ))

    assert server._session.decisions == {}


def test_renderer는_call_id와_결정외_필드를_제출할수없다(client):
    client.post("/session")
    response = client.post(
        "/approve",
        json={
            "call_id": "c1",
            "approved": True,
            "tool": "delete_resource",
            "args": {"name": "other"},
        },
    )
    assert response.status_code == 422


def test_Plan과_다른_pending_args는_승인카드로_내보내지않는다(client):
    client.post("/session")
    plan = ready_plan("c1")
    call = ToolCallPart(
        tool_name="scale_resource",
        args={
            "kind": "deployment",
            "name": "nginx",
            "replicas": 99,
            "namespace": "study",
            "intent": plan.intent,
            "expected_effects": plan.expected_effects,
            "side_effects": plan.side_effects,
        },
        tool_call_id="c1",
    )
    ticket = DeferredToolRequests(
        approvals=[call],
        metadata={"c1": {"plan_id": plan.id}},
    )

    with pytest.raises(ValueError, match="pending approval mismatch"):
        sync(server._to_payload(server._session, _fake_result(ticket)))


def test_여러_승인카드중_나중_검증이_실패해도_기존_세션상태를_유지한다(client):
    client.post("/session")
    _, existing = pending_ticket("existing")
    server._session.history = ["기존 기록"]
    server._session.pending = existing
    server._session.decisions = {"existing": ToolApproved()}
    original_history = server._session.history
    original_decisions = server._session.decisions

    _, first = pending_ticket("c1")
    second_plan, second = pending_ticket("c2")
    invalid_second = ToolCallPart(
        tool_name="scale_resource",
        args={
            "kind": "deployment",
            "name": "nginx",
            "replicas": 99,
            "namespace": "study",
            "intent": second_plan.intent,
            "expected_effects": second_plan.expected_effects,
            "side_effects": second_plan.side_effects,
        },
        tool_call_id="c2",
    )
    batch = DeferredToolRequests(
        approvals=[first.approvals[0], invalid_second],
        metadata={**first.metadata, **second.metadata},
    )

    with pytest.raises(ValueError, match="pending approval mismatch"):
        sync(server._to_payload(server._session, _fake_result(batch)))

    assert server._session.history is original_history
    assert server._session.pending is existing
    assert server._session.decisions is original_decisions


def test_승인_대기_중에는_채팅이_409로_막힌다(client):
    client.post("/session")
    _, server._session.pending = pending_ticket("c1")
    assert client.post("/chat", json={"text": "딴 얘기"}).status_code == 409


def test_승인_처리_중에도_채팅이_409로_막힌다(client):
    client.post("/session")
    server._session.processing = True
    assert client.post("/chat", json={"text": "딴 얘기"}).status_code == 409


def test_대기_중이_아닌_call_id로_승인하면_409(client):
    client.post("/session")
    assert client.post("/approve", json={"call_id": "없음", "approved": True}).status_code == 409


def test_승인은_원본_history와_ToolApproved로_재개한다(client, monkeypatch):
    client.post("/session")
    plan, ticket = pending_ticket("c1")
    sync(server._to_payload(server._session, _fake_result(ticket)))
    original_history = list(server._session.history)
    seen = {}

    async def fake_run(session, **kwargs):
        assert session.processing is True
        assert session.pending is ticket
        seen["history"] = list(session.history)
        seen["results"] = kwargs["deferred_tool_results"]
        from kukie_agent.skills.base import KukieResponse
        return _fake_result(KukieResponse(narration="실행했습니다."))

    monkeypatch.setattr(server, "_run_agent", fake_run)
    response = client.post("/approve", json={"call_id": "c1", "approved": True})

    assert response.status_code == 200
    assert seen["history"] == original_history
    assert isinstance(seen["results"], DeferredToolResults)
    assert seen["results"].approvals == {"c1": ToolApproved()}
    assert ActionPlan.load(plan.path).status == "WAITING_APPROVAL"
    assert client.get("/session").json()["pending"] == []


def test_승인_call_id는_재개_시작_전에_예약된다(client, monkeypatch):
    """run 이 도는 동안 같은 call_id 의 두 번째 /approve 가 검사를 통과하면 같은 승인이
    두 번 재개된다 (CodeRabbit 지적). 원본 티켓은 유지하되 처리 표시를 run 전에 예약한다."""
    client.post("/session")
    _, ticket = pending_ticket("c1")
    server._session.pending = ticket

    async def fake_run(session, **kwargs):
        assert session.pending is ticket
        assert session.processing is True
        assert client.post(
            "/approve", json={"call_id": "c1", "approved": True}
        ).status_code == 409
        assert client.post("/chat", json={"text": "딴 얘기"}).status_code == 409
        from kukie_agent.skills.base import KukieResponse
        return _fake_result(KukieResponse(narration="ok"))

    monkeypatch.setattr(server, "_run_agent", fake_run)
    assert client.post("/approve", json={"call_id": "c1", "approved": True}).status_code == 200
    # 소비된 call_id 로 다시 오면 (동시든 재전송이든) 409
    assert client.post("/approve", json={"call_id": "c1", "approved": True}).status_code == 409


def test_거절은_Plan을_한번만_기록하고_ToolDenied로_재개한다(
    client, monkeypatch
):
    client.post("/session")
    plan, ticket = pending_ticket("c1")
    sync(server._to_payload(server._session, _fake_result(ticket)))
    seen = {}

    async def fake_run(session, **kwargs):
        seen["results"] = kwargs["deferred_tool_results"]
        from kukie_agent.skills.base import KukieResponse
        return _fake_result(KukieResponse(narration="요청을 취소했습니다."))

    monkeypatch.setattr(server, "_run_agent", fake_run)
    first = client.post("/approve", json={"call_id": "c1", "approved": False})
    second = client.post("/approve", json={"call_id": "c1", "approved": False})

    assert first.status_code == 200
    assert second.status_code == 409
    assert isinstance(seen["results"], DeferredToolResults)
    assert isinstance(seen["results"].approvals["c1"], ToolDenied)
    loaded = ActionPlan.load(plan.path)
    assert loaded.status == "REJECTED"
    assert loaded.decision == {"approved": False, "user_id": None, "at": loaded.decision["at"]}
    assert loaded.execution_result is None


def test_여러_승인을_모은뒤_승인과_거절을_한번만_재개한다(
    client, monkeypatch, hook_passes
):
    client.post("/session")
    model_calls = 0
    execution_allowed = False
    executions = []

    def dry_run(*args, **kwargs):
        assert kwargs["dry_run"] is True
        return KubectlResult(
            command="kubectl dry-run",
            stdout="ok\n",
            stderr="",
            success=True,
        )

    def handler_run(command, **kwargs):
        if not execution_allowed:
            pytest.fail("모든 승인 결정 전 mutation handler를 실행하면 안 된다")
        executions.append((command, kwargs))
        return KubectlResult(
            command="kubectl --context kind-dev scale deployment nginx --replicas=3 -n study",
            stdout="scaled\n",
            stderr="",
            success=True,
            exit_code=0,
        )

    monkeypatch.setattr(hook, "run_kubectl", dry_run)
    monkeypatch.setattr(mutate, "run_kubectl", handler_run)

    def model_call(messages, info):
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            return ModelResponse(parts=[
                ToolCallPart(
                    tool_name="scale_resource",
                    args={
                        "kind": "deployment",
                        "name": "nginx",
                        "replicas": 3,
                        "namespace": "study",
                        "intent": "nginx 레플리카를 늘린다.",
                        "expected_effects": ["레플리카가 3개가 된다."],
                        "side_effects": ["추가 노드 자원을 사용한다."],
                    },
                    tool_call_id="c-approved",
                ),
                ToolCallPart(
                    tool_name="rollout_restart",
                    args={
                        "kind": "deployment",
                        "name": "nginx",
                        "namespace": "study",
                        "intent": "nginx 배포를 재시작한다.",
                        "expected_effects": ["파드가 순차 교체된다."],
                        "side_effects": ["가용 파드 수가 잠시 줄 수 있다."],
                    },
                    tool_call_id="c-denied",
                ),
            ])
        return ModelResponse(parts=[ToolCallPart(
            tool_name=info.output_tools[0].name,
            args={"finding": None, "narration": "결정을 반영했습니다."},
            tool_call_id="final",
        )])

    with agent.override(model=FunctionModel(model_call)):
        pending_response = client.post(
            "/chat", json={"text": "nginx를 늘리고 재시작해줘"}
        )
        assert pending_response.status_code == 200
        assert {
            card["tool_call_id"] for card in pending_response.json()["approvals"]
        } == {"c-approved", "c-denied"}
        pending = server._session.pending
        original_history = server._session.history
        assert model_calls == 1
        assert executions == []

        denied = client.post(
            "/approve", json={"call_id": "c-denied", "approved": False}
        )
        assert denied.status_code == 200
        assert [
            card["tool_call_id"] for card in denied.json()["approvals"]
        ] == ["c-approved"]
        assert server._session.pending is pending
        assert server._session.history is original_history
        assert client.get("/session").json()["pending"] == ["c-approved"]
        assert client.post("/chat", json={"text": "다음 질문"}).status_code == 409
        assert client.post(
            "/approve", json={"call_id": "c-denied", "approved": False}
        ).status_code == 409
        assert isinstance(server._session.decisions["c-denied"], ToolDenied)
        assert sync(ActionPlan.find_by_call_id("c-denied")).status == "REJECTED"
        assert model_calls == 1
        assert executions == []

        execution_allowed = True
        approved = client.post(
            "/approve", json={"call_id": "c-approved", "approved": True}
        )

    assert approved.status_code == 200
    assert approved.json()["kind"] == "answer"
    assert model_calls == 2
    assert len(executions) == 1
    assert executions[0][0] == [
        "scale", "deployment", "nginx", "--replicas=3", "-n", "study"
    ]
    assert sync(ActionPlan.find_by_call_id("c-approved")).status == "APPLIED"
    assert sync(ActionPlan.find_by_call_id("c-denied")).status == "REJECTED"
    assert server._session.pending is None
    assert server._session.processing is False
    assert server._session.decisions == {}
    assert client.get("/session").json()["pending"] == []
    assert client.post(
        "/approve", json={"call_id": "c-approved", "approved": True}
    ).status_code == 409


# ── 재개 실패 정책 (DURO-66): 세션·티켓 유지 + /resume ──────────

@pytest.mark.parametrize("approved", [True, False])
def test_재개실패는_세션과_티켓을_유지하고_resume으로_다시_시도한다(
    client, monkeypatch, caplog, approved
):
    client.post("/session")
    plan, ticket = pending_ticket("c1")
    sync(server._to_payload(server._session, _fake_result(ticket)))
    session = server._session
    original_history = list(session.history)

    async def boom(session, **kwargs):
        raise RuntimeError("resume failed")

    monkeypatch.setattr(server, "_run_agent", boom)
    with caplog.at_level(logging.ERROR, logger="kukie_agent.server"):
        response = client.post(
            "/approve",
            json={"call_id": "c1", "approved": approved},
        )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == "RESUME_RETRYABLE"
    assert detail["plan_ids"] == [plan.id]
    assert "/resume" in detail["message"]
    # 세션은 그대로 — 기록·티켓·결정 전부 실패 전과 같다
    assert server._session is session
    assert session.history == original_history
    assert session.pending is ticket
    assert "c1" in session.decisions
    assert session.processing is False
    assert ActionPlan.load(plan.path).status == ("WAITING_APPROVAL" if approved else "REJECTED")
    # 새 결정을 받는 문은 닫혀 있고 (/chat: 승인 대기, /approve: 이미 결정), 재시도 문만 열려 있다
    assert client.post("/chat", json={"text": "다음 질문"}).status_code == 409
    assert client.post("/approve", json={"call_id": "c1", "approved": approved}).status_code == 409
    [record] = [
        record for record in caplog.records
        if record.name == "kukie_agent.server" and record.levelno == logging.ERROR
    ]
    assert "call_ids=['c1']" in record.getMessage()
    assert plan.id in record.getMessage()
    assert isinstance(record.exc_info[1], RuntimeError)

    # 재시도 — 같은 결정이 그대로 재조립돼 run 에 실린다
    seen = {}

    async def fake_run(session, **kwargs):
        assert session.processing is True
        seen["results"] = kwargs["deferred_tool_results"]
        return _ok_result()

    monkeypatch.setattr(server, "_run_agent", fake_run)
    resumed = client.post("/resume")

    assert resumed.status_code == 200
    assert resumed.json()["kind"] == "answer"
    assert isinstance(seen["results"], DeferredToolResults)
    assert isinstance(seen["results"].approvals["c1"], ToolApproved if approved else ToolDenied)
    assert session.pending is None and session.decisions == {}
    assert client.post("/resume").status_code == 409         # 티켓이 소비됐으니 더 재개할 게 없다


def test_resume은_티켓이_없으면_409(client):
    client.post("/session")
    assert client.post("/resume").status_code == 409


def test_resume은_미결정_카드가_남아_있으면_409(client, monkeypatch):
    """/resume 은 재시도 문이지 결정을 대신 내리는 문이 아니다."""
    client.post("/session")
    _, first = pending_ticket("c1")
    _, second = pending_ticket("c2")
    server._session.pending = DeferredToolRequests(
        approvals=[first.approvals[0], second.approvals[0]],
        metadata={**first.metadata, **second.metadata},
    )
    server._session.decisions = {"c1": ToolApproved()}

    async def unexpected_run(session, **kwargs):
        pytest.fail("미결정 카드가 있는데 run 을 재개하면 안 된다")

    monkeypatch.setattr(server, "_run_agent", unexpected_run)
    response = client.post("/resume")

    assert response.status_code == 409
    assert "c2" in response.json()["detail"]


def test_resume_실행_중에는_다른_진입이_409(client, monkeypatch):
    from fastapi import HTTPException

    client.post("/session")
    _, ticket = pending_ticket("c1")
    server._session.pending = ticket
    server._session.decisions = {"c1": ToolApproved()}
    seen = {}

    async def fake_run(session, **kwargs):
        assert session.processing is True
        with pytest.raises(HTTPException) as exc:
            await server.resume()
        seen["resume_blocked"] = exc.value.status_code
        with pytest.raises(HTTPException) as exc:
            await server.chat(server.ChatIn(text="딴 얘기"))
        seen["chat_blocked"] = exc.value.status_code
        return _ok_result()

    monkeypatch.setattr(server, "_run_agent", fake_run)
    assert client.post("/resume").status_code == 200
    assert seen == {"resume_blocked": 409, "chat_blocked": 409}
    assert server._session.processing is False


def test_거절_기록_실패는_결정을_남기지_않고_티켓을_유지한다(client, monkeypatch, caplog):
    """거절은 로컬 파일 쓰기뿐 — 실패해도 LLM·클러스터는 건드리지 않았으니 같은 카드를 다시 누르면 된다
    (DURO-66 결정 불필요 1: try 범위를 run 으로 좁힘)."""
    client.post("/session")
    plan, ticket = pending_ticket("c1")
    sync(server._to_payload(server._session, _fake_result(ticket)))
    session = server._session

    async def unexpected_run(session, **kwargs):
        pytest.fail("거절 기록에 실패했는데 run 을 재개하면 안 된다")

    monkeypatch.setattr(server, "_run_agent", unexpected_run)
    original_reject = ActionPlan.reject

    def disk_full(self, user_id=None):
        raise OSError("disk full")

    monkeypatch.setattr(ActionPlan, "reject", disk_full)
    with caplog.at_level(logging.ERROR, logger="kukie_agent.server"):
        response = client.post("/approve", json={"call_id": "c1", "approved": False})

    assert response.status_code == 503
    assert "disk full" in response.json()["detail"]
    assert server._session is session
    assert session.pending is ticket
    assert session.decisions == {}                            # 결정을 남기지 않았다
    assert session.processing is False
    assert ActionPlan.load(plan.path).status == "WAITING_APPROVAL"
    assert client.get("/session").json()["pending"] == ["c1"]   # 카드가 그대로 떠 있다
    assert "disk full" in caplog.text

    # 디스크가 돌아오면 같은 카드로 다시 결정할 수 있다
    monkeypatch.setattr(ActionPlan, "reject", original_reject)
    monkeypatch.setattr(server, "_run_agent", lambda session, **kwargs: _async_ok())
    assert client.post("/approve", json={"call_id": "c1", "approved": False}).status_code == 200
    assert ActionPlan.load(plan.path).status == "REJECTED"


async def _async_ok():
    return _ok_result()


# ── 6. 실행 잠금 — run 이 도는 동안 새 요청은 409 ─────────────

def _ok_result():
    from kukie_agent.skills.base import KukieResponse
    return _fake_result(KukieResponse(narration="ok"))


def test_승인_재개_중에는_채팅이_409로_막힌다(client, monkeypatch):
    """승인 재개가 도는 동안은 processing 잠금이 다른 run을 막아야 한다."""
    from fastapi import HTTPException

    client.post("/session")
    _, ticket = pending_ticket("c1")
    server._session.pending = ticket
    seen = {}

    async def fake_run(session, **kwargs):
        assert session.pending is ticket
        assert session.processing is True
        with pytest.raises(HTTPException) as exc:          # 재개 도중 /chat 끼어들기
            await server.chat(server.ChatIn(text="딴 얘기"))
        seen["chat_blocked"] = exc.value.status_code
        return _ok_result()

    monkeypatch.setattr(server, "_run_agent", fake_run)
    assert client.post("/approve", json={"call_id": "c1", "approved": True}).status_code == 200
    assert seen["chat_blocked"] == 409
    assert server._session.processing is False             # 끝나면 잠금 해제


def test_채팅_실행_중_두번째_채팅은_409(client, monkeypatch):
    from fastapi import HTTPException

    client.post("/session")
    seen = {}

    async def fake_run(session, **kwargs):
        with pytest.raises(HTTPException) as exc:          # 첫 run 도중 둘째 /chat
            await server.chat(server.ChatIn(text="동시 요청"))
        seen["second_blocked"] = exc.value.status_code
        return _ok_result()

    monkeypatch.setattr(server, "_run_agent", fake_run)
    assert client.post("/chat", json={"text": "첫 요청"}).status_code == 200
    assert seen["second_blocked"] == 409
    assert server._session.processing is False


def test_실행_중에는_세션_교체도_409(client, monkeypatch):
    """run 도중 /session 이 세션을 갈아치우면 진행 중 run 의 결과가 새 세션에 섞인다."""
    from fastapi import HTTPException

    client.post("/session")
    seen = {}

    async def fake_run(session, **kwargs):
        with pytest.raises(HTTPException) as exc:
            await server.start_session()   # async def — 루프에서 돌므로 이 직접 호출이 실전과 동일 경로
        seen["session_blocked"] = exc.value.status_code
        return _ok_result()

    monkeypatch.setattr(server, "_run_agent", fake_run)
    assert client.post("/chat", json={"text": "안녕"}).status_code == 200
    assert seen["session_blocked"] == 409


@pytest.mark.asyncio
async def test_오픈소스_모델이_답_양식을_못_맞추면_원래_모델로_한번_다시_돌린다(client, monkeypatch, caplog):
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    client.post("/session")
    oss = object()
    calls = []

    async def fake_pick(default):
        return oss

    async def fake_agent_run(**kwargs):
        calls.append(kwargs.get("model"))
        if kwargs.get("model") is oss:
            raise UnexpectedModelBehavior("Exceeded maximum retries for output validation")
        return _fake_result("luna 답")

    monkeypatch.setattr(server.llm_switch, "pick", fake_pick)
    monkeypatch.setattr(server.agent, "run", fake_agent_run)

    monkeypatch.setattr(server.llm_switch.served_logger, "propagate", True)
    with caplog.at_level(logging.INFO, logger="kukie_agent.served_by"):
        result = await server._run_agent(server._session, user_prompt="상태 알려줘")

    assert result.output == "luna 답"
    assert calls == [oss, None]
    assert "에이전트 실행 served_by=openai:luna" in caplog.text


@pytest.mark.asyncio
async def test_승인_뒤_이어_가는_턴은_양식_실패여도_다시_돌리지_않는다(client, monkeypatch):
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    client.post("/session")
    calls = []

    async def fake_pick(default):
        return object()

    async def fake_agent_run(**kwargs):
        calls.append(kwargs.get("model"))
        raise UnexpectedModelBehavior("Exceeded maximum retries for output validation")

    monkeypatch.setattr(server.llm_switch, "pick", fake_pick)
    monkeypatch.setattr(server.agent, "run", fake_agent_run)

    with pytest.raises(UnexpectedModelBehavior):
        await server._run_agent(server._session, deferred_tool_results=DeferredToolResults())

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_다시_돌리는_동안_진행_상황은_한_run_으로_이어지고_레포_메모는_새로_넣는다(client, monkeypatch):
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    from kukie_agent import progress
    from kukie_agent.gitops import memo

    client.post("/session")
    session = server._session
    monkeypatch.setattr(session, "progress_key", "방", raising=False)
    monkeypatch.setattr(session.deps, "run_id", "run-1", raising=False)
    oss = object()
    lifecycle = []

    async def fake_pick(default):
        return oss

    async def fake_agent_run(**kwargs):
        if kwargs.get("model") is oss:
            memo._pending["run-1"] = {"repos": ["a/b"]}
            raise UnexpectedModelBehavior("Exceeded maximum retries for output validation")
        lifecycle.append(("두번째", "run-1" in memo._pending))
        return _fake_result("luna 답")

    async def fake_begin(key):
        lifecycle.append(("begin", key))

    async def fake_end(key):
        lifecycle.append(("end", key))

    monkeypatch.setattr(server.llm_switch, "pick", fake_pick)
    monkeypatch.setattr(server.agent, "run", fake_agent_run)
    monkeypatch.setattr(progress.hub, "begin", fake_begin)
    monkeypatch.setattr(progress.hub, "end", fake_end)

    await server._run_agent(session, user_prompt="상태 알려줘")

    assert lifecycle == [("begin", "방"), ("두번째", False), ("end", "방")]


def test_양식_실패_까닭은_칸과_종류만_남기고_모델이_쓴_값은_남기지_않는다():
    from pydantic_ai.exceptions import ToolRetryError, UnexpectedModelBehavior
    from pydantic_ai.messages import RetryPromptPart

    retry = RetryPromptPart(
        tool_name="final_result",
        content=[{"type": "model_type", "loc": ("finding",), "msg": "Input should be an object", "input": "비밀 내용"}],
    )
    exc = UnexpectedModelBehavior("Exceeded maximum output retries (1)")
    exc.__cause__ = ToolRetryError(retry)

    text = server._format_failure(exc)

    assert text == "final_result:finding=model_type"
    assert "비밀" not in text
