"""Kukie 전체 LLM 스위치 — server 설정을 따라 오픈소스 모델에 먼저 묻고, 실패하면 원래 모델 (llm_switch.py)."""
import pytest
from pydantic_ai import Agent, models
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai import OpenAIProvider

import fake_server
from kukie_agent import llm_switch, server_api
from kukie_agent.server_api import ServerError

OSS = {"provider": "OSS", "baseUrl": "http://127.0.0.1:9/v1", "model": "qwen"}


@pytest.fixture
def fake(monkeypatch):
    server = fake_server.install(monkeypatch)
    monkeypatch.setattr(server_api, "configured", lambda: True)
    return server


@pytest.mark.asyncio
async def test_OPENAI_면_원래_모델_그대로다(fake):
    assert await llm_switch.pick("openai:gpt-6-luna") is None


@pytest.mark.asyncio
async def test_OSS_면_오픈소스_먼저_원래_모델_다음인_대체_모델을_준다(fake):
    fake.llm = dict(OSS)
    primary = OpenAIChatModel("gpt-6-luna", provider=OpenAIProvider(api_key="k"))
    model = await llm_switch.pick(primary)
    assert isinstance(model, FallbackModel)
    assert [m.model_name for m in model.models] == ["qwen", primary.model_name]
    assert await llm_switch.pick(primary) is model   # 같은 설정이면 다시 만들지 않는다


@pytest.mark.asyncio
async def test_키_없는_시험_모델은_바꾸지_않는다(fake):
    fake.llm = dict(OSS)
    assert await llm_switch.pick("test") is None
    assert await llm_switch.pick(TestModel()) is None   # 메인 에이전트는 'test' 를 TestModel 로 풀어 둔다


@pytest.mark.asyncio
async def test_설정은_잠깐_캐시하고_server_에_못_닿으면_마지막_값을_쓴다(fake, monkeypatch):
    fake.llm = dict(OSS)
    first = await llm_switch.target()

    async def down():
        raise ServerError(503, "SERVER_UNAVAILABLE", "x")

    monkeypatch.setattr(server_api, "llm_model", down)
    assert await llm_switch.target() == first          # 캐시
    monkeypatch.setattr(llm_switch, "CACHE_SECONDS", 0.0)
    assert await llm_switch.target() == first          # 못 읽으면 마지막 값

    async def broken():
        raise ValueError("깨진 JSON")

    monkeypatch.setattr(server_api, "llm_model", broken)
    assert await llm_switch.target() == first          # 깨진 답도 같다


@pytest.mark.asyncio
async def test_server_설정이_없으면_원래_모델(monkeypatch):
    fake_server.install(monkeypatch)
    monkeypatch.setattr(server_api, "configured", lambda: False)
    assert await llm_switch.pick("openai:gpt-6-luna") is None


@pytest.mark.asyncio
async def test_오픈소스_모델이_꺼져_있으면_원래_모델이_답한다(fake):
    fake.llm = dict(OSS)   # 닫힌 포트 — 접속에서 바로 실패
    primary = TestModel(custom_output_text="luna")
    model = FallbackModel(llm_switch._oss_model(await llm_switch.target()), primary)

    with models.override_allow_model_requests(True):
        result = await Agent(output_type=str).run("안녕", model=model)

    assert result.output == "luna"
    assert result.response.model_name == primary.model_name


@pytest.mark.asyncio
async def test_오픈소스_모델에는_system_메시지를_맨_앞_하나로만_보낸다():
    import json

    import httpx
    from openai import AsyncOpenAI
    from pydantic_ai.messages import ModelRequest, SystemPromptPart, UserPromptPart

    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "qwen",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })

    client = AsyncOpenAI(base_url="http://oss/v1", api_key="k", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    provider = llm_switch.OpenAIProvider(openai_client=client)
    profile = {**provider.model_profile("qwen"), "openai_chat_supports_multiple_system_messages": False}
    model = llm_switch._OssChatModel("qwen", provider=provider, profile=profile)
    agent = Agent(model, output_type=str, instructions="기본")

    @agent.instructions
    def extra() -> str:
        return "대상"

    history = [ModelRequest(parts=[UserPromptPart("앞 질문")]), ModelRequest(parts=[SystemPromptPart("중간 메모")])]
    with models.override_allow_model_requests(True):
        await agent.run("안녕", message_history=history)

    roles = [m["role"] for m in sent[0]["messages"]]
    assert roles[0] == "system" and roles.count("system") == 1
    assert "기본" in sent[0]["messages"][0]["content"] and "대상" in sent[0]["messages"][0]["content"]
    assert any(m["role"] == "user" and "중간 메모" in (m.get("content") or "") for m in sent[0]["messages"])
    assert "한국어로만" in sent[0]["messages"][0]["content"]
