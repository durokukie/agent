"""Kukie 전체 LLM 스위치 — kukie-server `/internal/llm-model` 를 따라 오픈소스 모델에 먼저 묻는다.

server 의 배포 실패 분석·보고서 정리와 같은 설정 하나를 읽는다. 바꾸면 재시작 없이 다음 실행부터 따른다.

- `OSS` 면 이번 실행의 모델을 `FallbackModel(오픈소스, 원래 모델)` 로 넘긴다. 오픈소스 모델이 꺼져 있거나
  HTTP 오류·시간 초과면 같은 요청을 원래 모델(KUKIE_MODEL 등)이 받는다
- `OPENAI` 거나 설정을 못 읽으면 None — `agent.run(model=None)` 은 원래 모델 그대로다
- 오픈소스 모델 키는 agent 환경변수 `OSS_LLM_API_KEY` (server 는 키 값을 주지 않는다)

대체는 "오류" 만 잡는다. 도구 호출 형식이 어긋난 답은 pydantic-ai 의 답 양식 재시도가 먼저 받고, 그래도 안 되면
server.py 가 그 턴을 원래 모델로 한 번 다시 돌린다.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

import httpx
from openai import AsyncOpenAI
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from kukie_agent import server_api

logger = logging.getLogger(__name__)

# 어느 모델이 답했는지는 시험·운영에서 꼭 봐야 한다 — 앱 로그 설정(기본 WARNING)과 따로 INFO 로 stdout 에 낸다
served_logger = logging.getLogger("kukie_agent.served_by")
if not served_logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    served_logger.addHandler(_handler)
    served_logger.setLevel(logging.INFO)
    served_logger.propagate = False

API_KEY_ENV = "OSS_LLM_API_KEY"
CACHE_SECONDS = 30.0

# 꺼진 Pod 는 접속에서 바로 걸러 원래 모델로 넘긴다. SDK 재시도도 끈다 — 재시도는 원래 모델 쪽이 한다
CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 120.0

# 모델 기본값(0.7)보다 낮춰 한국어 답에 한자·가나가 섞여 나오는 일을 줄인다 (dev 시험, 3턴 중 1턴). 남는 것은 response.py 가 되묻는다
TEMPERATURE = 0.3


LANGUAGE_RULE = (
    "\n\n# 언어\n답은 한국어로만 쓴다. 중국어·일본어 글자(한자·히라가나·가타카나)를 한 글자도 섞지 않는다. "
    "명령어·리소스 이름·로그 원문은 원래 표기 그대로 둔다."
)


class _OssChatModel(OpenAIChatModel):
    """vLLM 의 Qwen 채팅 템플릿은 system 메시지를 맨 앞 하나만 받는다(`System message must be at the beginning.` 400).

    앞쪽 system 들은 하나로 합치고(profile), 중간에 끼는 system 은 user 로 바꿔 보낸다.
    Qwen 은 한국어 답에 한자·가나를 섞어 써서(dev 시험) 맨 앞 system 에 언어 규칙을 덧붙인다.
    Qwen 은 도구 인자를 JSON 문자열로 한 번 더 감싸 보내기도 해서(dev 시험, 3턴 중 2턴) 받은 답에서 한 겹 벗긴다.
    """

    async def _map_messages(self, *args: Any, **kwargs: Any):
        messages = await super()._map_messages(*args, **kwargs)
        for index, message in enumerate(messages):
            if index > 0 and message.get("role") == "system":
                messages[index] = {"role": "user", "content": message.get("content")}
        if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
            messages[0] = {**messages[0], "content": messages[0]["content"] + LANGUAGE_RULE}
        else:
            messages.insert(0, {"role": "system", "content": LANGUAGE_RULE.strip()})
        return messages

    async def request(self, messages: Any, model_settings: Any, model_request_parameters: Any) -> ModelResponse:
        try:
            response = await super().request(messages, model_settings, model_request_parameters)
        except ModelAPIError as exc:
            _log_fallback(exc)
            raise
        return unwrap_tool_args(response, _tool_schemas(model_request_parameters))

    @asynccontextmanager
    async def request_stream(self, messages: Any, model_settings: Any, model_request_parameters: Any, run_context: Any = None):
        schemas = _tool_schemas(model_request_parameters)
        try:
            async with super().request_stream(messages, model_settings, model_request_parameters, run_context) as streamed:
                get = streamed.get
                # 도구 실행·검증은 스트림이 끝난 뒤 get() 의 답으로 한다
                streamed.get = lambda: unwrap_tool_args(get(), schemas)  # type: ignore[method-assign]
                yield streamed
        except ModelAPIError as exc:
            _log_fallback(exc)
            raise


def _log_fallback(exc: ModelAPIError) -> None:
    status = f" {exc.status_code}" if isinstance(exc, ModelHTTPError) else ""
    reason = _error_message(exc)
    logger.warning("오픈소스 모델 실패, 원래 모델로 넘어감 (%s%s)%s", type(exc).__name__, status, f": {reason}" if reason else "")


def _error_message(exc: ModelAPIError) -> str:
    """vLLM 이 돌려준 까닭(예: 문맥 길이 초과)만 짧게. 요청 본문은 싣지 않는다."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
    message = body.get("message") if isinstance(body, dict) else None
    return message.splitlines()[0][:200] if isinstance(message, str) and message else ""


def _tool_schemas(params: Any) -> dict[str, dict[str, Any]]:
    tools = [*getattr(params, "function_tools", []), *getattr(params, "output_tools", [])]
    return {tool.name: tool.parameters_json_schema for tool in tools}


def _loads(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _allows_string(schema: dict[str, Any], defs: dict[str, Any]) -> bool:
    if "$ref" in schema:
        return _allows_string(defs.get(schema["$ref"].rsplit("/", 1)[-1], {}), defs)
    if "anyOf" in schema or "oneOf" in schema:
        return any(_allows_string(option, defs) for option in schema.get("anyOf", schema.get("oneOf", [])))
    kind = schema.get("type")
    if kind is None:
        return True        # 모양을 모르면 건드리지 않는다
    return kind == "string" or (isinstance(kind, list) and "string" in kind)


def _unwrapped(args: Any, schema: dict[str, Any] | None) -> Any:
    if isinstance(args, str):
        first = _loads(args)
        inner = _loads(first) if isinstance(first, str) else None
        if isinstance(first, dict):
            value, changed = first, False
        elif isinstance(inner, dict):
            value, changed = inner, True        # 인자 전체가 한 번 더 감싸여 왔다
        else:
            return args
    elif isinstance(args, dict):
        value, changed = args, False
    else:
        return args
    if schema:
        defs = schema.get("$defs", {})
        fields = dict(value)
        for name, field_schema in schema.get("properties", {}).items():
            raw = fields.get(name)
            if isinstance(raw, str) and not _allows_string(field_schema, defs):
                inner = _loads(raw)
                if isinstance(inner, (dict, list)):
                    fields[name] = inner        # 객체 칸이 JSON 문자열로 왔다
                    changed = True
        value = fields
    return value if changed else args


def unwrap_tool_args(response: ModelResponse, schemas: dict[str, dict[str, Any]] | None = None) -> ModelResponse:
    """Qwen 이 JSON 문자열로 한 번 더 감싸 보낸 도구 인자를 푼다 — 인자 전체(`"{\"a\": 1}"`), 또는 스키마가 객체로 정한
    칸(`{"finding": "{\"cause\": …}"}`). 스키마가 문자열을 허용하는 칸과 다른 인자는 그대로 둔다."""
    schemas = schemas or {}
    parts = [
        replace(part, args=_unwrapped(part.args, schemas.get(part.tool_name))) if isinstance(part, ToolCallPart) else part
        for part in response.parts
    ]
    return replace(response, parts=parts)


@dataclass(frozen=True)
class Target:
    base_url: str
    model: str


_cached: tuple[float, Target | None] | None = None
_models: dict[Target, Model] = {}
_fallbacks: dict[tuple[Target, str], FallbackModel] = {}


def reset() -> None:
    """테스트용 — 캐시를 비운다."""
    global _cached
    _cached = None
    _models.clear()
    _fallbacks.clear()


async def target() -> Target | None:
    """지금 물어볼 오픈소스 모델. 원래 모델만 쓰면 None. server 에 못 닿으면 마지막으로 읽은 값."""
    global _cached
    if not server_api.configured():
        return None
    now = time.monotonic()
    if _cached is not None and now - _cached[0] < CACHE_SECONDS:
        return _cached[1]
    try:
        data = await server_api.llm_model() or {}
        found = None
        if data.get("provider") == "OSS" and data.get("baseUrl") and data.get("model"):
            found = Target(str(data["baseUrl"]), str(data["model"]))
    except Exception as exc:   # 모델 고르기 때문에 대화가 멈추면 안 된다 — 깨진 답도 원래 모델로
        reason = exc.detail.get("code") if isinstance(exc, server_api.ServerError) and isinstance(exc.detail, dict) else type(exc).__name__
        logger.warning("LLM 설정을 읽지 못해 마지막 값을 쓴다 (%s)", reason)
        found = _cached[1] if _cached is not None else None
    _cached = (now, found)
    return found


def _oss_model(found: Target) -> Model:
    model = _models.get(found)
    if model is None:
        client = AsyncOpenAI(
            base_url=found.base_url,
            api_key=os.environ.get(API_KEY_ENV) or "unset",
            max_retries=0,
            timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
        )
        provider = OpenAIProvider(openai_client=client)
        profile = {**(provider.model_profile(found.model) or {}), "openai_chat_supports_multiple_system_messages": False}
        model = _OssChatModel(found.model, provider=provider, profile=profile, settings=ModelSettings(temperature=TEMPERATURE))
        _models[found] = model
    return model


async def pick(default: Model | str) -> Model | None:
    """이번 실행에 넘길 모델. 원래 모델 그대로면 None. 키 없는 시험 모델('test')은 바꾸지 않는다."""
    # 메인 에이전트는 'test' 를 TestModel 로 미리 풀어 둔다 — 문자열과 풀린 모델 둘 다 거른다
    if (isinstance(default, str) and ":" not in default) or isinstance(default, (TestModel, FunctionModel)):
        return None
    found = await target()
    if found is None:
        return None
    # 원래 모델이 문자열이면 공급자를 매번 새로 만들지 않게 같은 대체 모델을 다시 쓴다
    key = (found, default if isinstance(default, str) else f"id:{id(default)}")
    fallback = _fallbacks.get(key)
    if fallback is None:
        fallback = FallbackModel(_oss_model(found), default)
        _fallbacks[key] = fallback
    return fallback


def served_by(response) -> str:
    """로그용 — 실제로 답한 모델 이름."""
    return f"{getattr(response, 'provider_name', None) or '?'}:{getattr(response, 'model_name', None) or '?'}"


def log_served(what: str, response) -> None:
    served_logger.info("%s served_by=%s", what, served_by(response))
