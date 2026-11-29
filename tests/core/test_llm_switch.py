"""Kukie 전체 LLM 스위치 — server 설정을 따라 오픈소스 모델에 먼저 묻고, 실패하면 원래 모델 (llm_switch.py)."""
import json
import logging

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
async def test_오픈소스_모델이_꺼져_있으면_원래_모델이_답한다(fake, caplog):
    fake.llm = dict(OSS)   # 닫힌 포트 — 접속에서 바로 실패
    primary = TestModel(custom_output_text="luna")
    model = FallbackModel(llm_switch._oss_model(await llm_switch.target()), primary)

    with models.override_allow_model_requests(True), caplog.at_level(logging.WARNING, logger=llm_switch.__name__):
        result = await Agent(output_type=str).run("안녕", model=model)

    assert result.output == "luna"
    assert result.response.model_name == primary.model_name
    assert "오픈소스 모델 실패, 원래 모델로 넘어감" in caplog.text


@pytest.mark.asyncio
async def test_오픈소스_모델이_없는_이름이면_상태_코드를_남기고_넘긴다(caplog):
    import httpx

    def not_found(request):
        return httpx.Response(404, json={"error": {"message": "The model does not exist."}})

    with models.override_allow_model_requests(True), caplog.at_level(logging.WARNING, logger=llm_switch.__name__), \
            pytest.raises(llm_switch.ModelHTTPError):
        await _qwen_agent(not_found).run("안녕")

    assert [r.getMessage() for r in caplog.records] == [
        "오픈소스 모델 실패, 원래 모델로 넘어감 (ModelHTTPError 404): The model does not exist."]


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


def _qwen_agent(handler):
    import httpx
    from openai import AsyncOpenAI
    from pydantic import BaseModel

    class Detail(BaseModel):
        cause: str

    class Answer(BaseModel):
        narration: str
        detail: Detail | None = None

    client = AsyncOpenAI(base_url="http://oss/v1", api_key="k", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    provider = llm_switch.OpenAIProvider(openai_client=client)
    model = llm_switch._OssChatModel("qwen", provider=provider)
    return Agent(model, output_type=Answer, retries=0)


DOUBLE = json.dumps(json.dumps({"narration": "파드 3개가 떠 있어요"}, ensure_ascii=False), ensure_ascii=False)


@pytest.mark.asyncio
async def test_오픈소스_모델이_도구_인자를_문자열로_한번_더_감싸도_풀어서_읽는다():
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "qwen",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "final_result", "arguments": DOUBLE}}],
            }}],
        })

    with models.override_allow_model_requests(True):
        result = await _qwen_agent(handler).run("상태")

    assert result.output.narration == "파드 3개가 떠 있어요"


@pytest.mark.asyncio
async def test_스트리밍으로_받아도_감싼_도구_인자를_풀어서_읽는다():
    import httpx

    def chunk(delta, finish=None):
        return "data: " + json.dumps({
            "id": "x", "object": "chat.completion.chunk", "created": 0, "model": "qwen",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }, ensure_ascii=False) + "\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        body = (
            chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "final_result", "arguments": ""}}]})
            + chunk({"tool_calls": [{"index": 0, "function": {"arguments": DOUBLE}}]})
            + chunk({}, "tool_calls")
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    async def on_events(ctx, events):
        async for _ in events:
            pass

    with models.override_allow_model_requests(True):
        result = await _qwen_agent(handler).run("상태", event_stream_handler=on_events)

    assert result.output.narration == "파드 3개가 떠 있어요"


def test_객체가_아닌_문자열_인자는_그대로_둔다():
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    response = ModelResponse(parts=[
        ToolCallPart("a", json.dumps("그냥 글"), "1"),
        ToolCallPart("b", '{"x": 1}', "2"),
        ToolCallPart("c", {"x": 1}, "3"),
    ])

    parts = llm_switch.unwrap_tool_args(response).parts

    assert [p.args for p in parts] == [json.dumps("그냥 글"), '{"x": 1}', {"x": 1}]


NESTED = json.dumps({"narration": "원인을 찾았어요", "detail": json.dumps({"cause": "이미지 태그가 없어요"}, ensure_ascii=False)}, ensure_ascii=False)


@pytest.mark.asyncio
async def test_객체_칸이_JSON_문자열로_와도_스키마를_보고_풀어서_읽는다():
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "qwen",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "final_result", "arguments": NESTED}}],
            }}],
        })

    with models.override_allow_model_requests(True):
        result = await _qwen_agent(handler).run("상태")

    assert result.output.narration == "원인을 찾았어요"
    assert result.output.detail.cause == "이미지 태그가 없어요"


def test_문자열을_받는_칸은_JSON_처럼_보여도_그대로_둔다():
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    schema = {"properties": {"narration": {"type": "string"}, "detail": {"anyOf": [{"$ref": "#/$defs/D"}, {"type": "null"}]}},
              "$defs": {"D": {"type": "object"}}}
    args = {"narration": '{"a": 1}', "detail": '{"b": 2}'}

    part = llm_switch.unwrap_tool_args(ModelResponse(parts=[ToolCallPart("t", args, "1")]), {"t": schema}).parts[0]

    assert part.args == {"narration": '{"a": 1}', "detail": {"b": 2}}


@pytest.mark.asyncio
async def test_오픈소스_모델은_낮은_temperature_로_부른다(fake):
    fake.llm = dict(OSS)
    model = await llm_switch.pick(OpenAIChatModel("gpt-6-luna", provider=OpenAIProvider(api_key="k")))
    assert model.models[0].settings["temperature"] == llm_switch.TEMPERATURE
