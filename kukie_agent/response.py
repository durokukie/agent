"""응답 조립 — 사실 칸은 코드가, 해석 칸은 LLM이 (DURO-44).

KukieResponse.steps[].command / output / access / explanations 는 LLM이 옮겨 적지 않는다.
run 동안 실제로 실행된 툴 호출 기록(ctx.messages 의 ToolReturnPart → KubectlResult)에서
코드가 그대로 꺼내 채운다. 따라서 "화면에 보이는 명령 = 실제 실행된 명령"이
LLM의 성실함이 아니라 코드로 보장된다.

구현 방식: pydantic-ai 의 함수 output_type.
  - LLM에게 보이는 스키마 = 함수의 매개변수뿐 (narration, suggested_next_action, 스킬 특화 필드)
  - steps 는 매개변수에 없으므로 LLM은 그 칸의 존재조차 모른다
  - 함수 본문이 steps 를 채워 완성된 응답 객체를 돌려준다
다른 응답 클래스가 생기면 build_response_for(응답클래스)로 같은 방식의
함수를 만든다 — 응답 클래스의 필드 중 steps 만 빼고 전부 LLM 매개변수가 된다.
"""
from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Callable, Sequence
from typing import Annotated, Any

from pydantic import Field
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.messages import ModelMessage, ModelRequest, RetryPromptPart, ToolReturnPart, UserPromptPart

from kukie_agent.deps import Deps
from kukie_agent.gitops.memo import is_memo
from kukie_agent.glossary import explain_command
from kukie_agent.kubectl import KubectlResult
from kukie_agent.skills.base import KukieResponse, ToolStep
from kukie_agent.tools.gitops import TOOL_NAME as GITOPS_TOOL_NAME
from kukie_agent.tools.gitops import GitOpsResult
from kukie_agent.tools.mutate import MUTATING_TOOLS
from kukie_agent.tools.read import READ_TOOLS
from kukie_agent.tools.repo import REPO_TOOLS
from kukie_agent.validators import log_unregistered_flags

logger = logging.getLogger(__name__)

# access 판정 기준 — 읽기 툴 목록에 있어야만 read-only. 모르는 툴은 mutating 으로 본다.
# 안전 표시는 보수적으로 (DURO-44 결정 · fail-closed): 틀렸을 때 "읽기"로 잘못 표시하면
# 사용자가 안심하고 넘기지만, "변경"으로 잘못 표시하면 한 번 더 확인할 뿐이다.
READ_TOOL_NAMES: frozenset[str] = frozenset(tool.__name__ for tool in [*READ_TOOLS, *REPO_TOOLS])
#: 클러스터나 레포를 바꾸는 툴. 답 양식(출력 툴)의 형식 재시도 같은 것은 "다른 변경의 실패" 가 아니다
CHANGE_TOOL_NAMES: frozenset[str] = frozenset(MUTATING_TOOLS) | {GITOPS_TOOL_NAME}

# 화면 블록 제목 — 툴 이름을 사람 말로. 미등록 툴은 이름 그대로.
STEP_LABELS: dict[str, str] = {
    "list_resources": "리소스 목록 조회",
    "describe_resource": "리소스 상세 조회",
    "get_events": "이벤트 조회",
    "get_logs": "로그 조회",
    "explain_command": "스키마 설명 조회",
    "list_repo_dir": "레포 폴더 보기",
    "read_repo_file": "레포 파일 읽기",
    "render_app": "ArgoCD 앱 렌더 결과",
    "apply_manifest": "매니페스트 적용",
    "scale_resource": "레플리카 조정",
    "rollout_restart": "재시작",
    "delete_resource": "리소스 삭제",
    "propose_git_change": "PR 머지",
}


def _current_turn(messages: Sequence[ModelMessage]) -> Sequence[ModelMessage]:
    """이번 턴의 메시지만 — 마지막 사용자 발화부터. 이전 턴의 툴 기록이 steps 에 섞이지 않게."""
    start = 0
    for i, msg in enumerate(messages):
        # 레포 연결 메모(DURO-135)도 UserPromptPart 지만 새 질문이 아니다 — 툴 결과 요청에 붙어도 턴을 끊지 않는다
        if isinstance(msg, ModelRequest) and any(
            isinstance(p, UserPromptPart) and not is_memo(p) for p in msg.parts
        ):
            start = i
    return messages[start:]


def collect_steps(ctx: RunContext[Deps]) -> list[ToolStep]:
    """이번 턴에 실제 실행된 kubectl 툴 호출을 순서대로 ToolStep 으로 변환한다."""
    steps: list[ToolStep] = []
    for msg in _current_turn(ctx.messages):
        for part in getattr(msg, "parts", ()):
            if not isinstance(part, ToolReturnPart) or not isinstance(part.content, KubectlResult):
                continue   # 거부·실패로 끝난 호출, kubectl 이 아닌 툴은 블록으로 만들지 않는다
            result = part.content
            explanations, unknown = explain_command(result.command)
            log_unregistered_flags(part.tool_name, result.command, unknown)
            steps.append(ToolStep(
                step_label=STEP_LABELS.get(part.tool_name, part.tool_name),
                access="read-only" if part.tool_name in READ_TOOL_NAMES else "mutating",
                command=result.command,
                output=result.stdout if result.success else (result.stderr or result.stdout),
                explanations=explanations,
            ))
    return steps


def _is_waiting_merge(part: ToolReturnPart | RetryPromptPart) -> bool:
    """머지까지 끝났고 sync 는 뒤에서 지켜보는 중인 PR 툴 결과인가.

    stderr 가 있으면 기록을 못 한 머지다 — 지켜보기가 돌지 않아 카드에 결과가 뜨지 않으므로 "카드에서 보라" 고 하면 안 된다.
    """
    result = part.content
    return (isinstance(result, GitOpsResult) and result.success and not result.stderr
            and (result.sync_result or {}).get("status") == "syncing"
            and bool((result.pull_request or {}).get("number")))


def merged_reply(ctx: RunContext[Deps]) -> str | None:
    """이번 턴의 변경이 'PR 을 머지했고 반영을 기다리는 중' 뿐이면 코드가 쓸 답. 아니면 None — 답은 LLM 몫이다.

    답은 한 번 쓰면 그대로 남고 카드만 sync 결과로 바뀐다. 머지 직후의 "아직 4개예요" 는 2분 뒤에 틀린 말로 읽힌다.
    머지 실패, 거절, kubectl 변경이 같은 턴에 있으면 설명할 것이 있으므로 LLM 에게 맡긴다. 머지 앞의 ModelRetry 만 보지 않는다 —
    잘못 고른 툴을 돌려보낸 뒤 PR 로 온 정상 흐름이다.
    """
    numbers: list[Any] = []
    for msg in _current_turn(ctx.messages):
        parts = [part for part in getattr(msg, "parts", ())
                 if isinstance(part, ToolReturnPart | RetryPromptPart) and part.tool_name in CHANGE_TOOL_NAMES]
        merged = [part.content for part in parts if _is_waiting_merge(part)]
        if numbers or merged:
            if len(merged) != len(parts):
                return None
            numbers += [result.pull_request["number"] for result in merged]
        elif any(isinstance(part, ToolReturnPart) for part in parts):
            return None
    if not numbers:
        return None
    pulls = ", ".join(f"PR #{number}" for number in numbers)
    return f"{pulls} 머지가 끝났어요. 반영 결과는 위 카드에서 볼 수 있어요."     # GitHub 에서 먼저 머지된 PR 도 맞는 말이어야 한다


# 진단 조사로 보는 툴 — base 프롬프트 4번의 describe → events → logs. 목록 조회(list_resources)는 넣지 않는다:
# "파드 보여줘" 같은 단순 조회마다 되묻는 호출이 붙는다
DIAGNOSIS_TOOL_NAMES: frozenset[str] = frozenset({"describe_resource", "get_events", "get_logs"})

#: 되묻기 문구의 첫머리 — 같은 턴에 이미 한 번 되물었는지 이 문구로 찾는다
FINDING_RETRY_MARK = "finding 이 비어 있어요."
FINDING_RETRY_MESSAGE = (
    f"{FINDING_RETRY_MARK} 클러스터를 조사했으니 결론을 finding 에 담아 다시 답해 주세요. "
    "원인을 찾았으면 그 원인을, 확실하지 않으면 cause_category=other 를, 조사했는데 고장이 없으면 cause_category=healthy 를 적어요. "
    "근거 없이 원인을 지어내지는 마세요. 진단이 아닌 답(단순 조회·개념 설명)이었다면 같은 답을 finding=null 로 다시 보내면 돼요."
)


def _texts(part: RetryPromptPart) -> str:
    return part.content if isinstance(part.content, str) else str(part.content)


def needs_finding_retry(ctx: RunContext[Deps], finding: Any) -> bool:
    """finding 이 빈 답을 한 번 되물을까.

    이번 턴에 진단 툴(describe·events·logs)이 하나라도 성공했고, 클러스터·레포 변경이 없고, 아직 되묻지 않았을 때만.
    되묻기는 턴마다 한 번이다 — 진단이 아니었다면 모델이 null 로 다시 보내 끝낼 수 있어야 하고(억지 원인 금지),
    응답 형식 재시도 횟수(retries output)를 다 써서 run 이 실패하면 안 된다.
    """
    if finding is not None:
        return False
    if ctx.max_retries is not None and ctx.retry >= ctx.max_retries:
        return False
    investigated = False
    for msg in _current_turn(ctx.messages):
        for part in getattr(msg, "parts", ()):
            if isinstance(part, RetryPromptPart) and _texts(part).startswith(FINDING_RETRY_MARK):
                return False
            if isinstance(part, ToolReturnPart | RetryPromptPart) and part.tool_name in CHANGE_TOOL_NAMES:
                return False
            # 실패한 조회(시간 초과·Forbidden 등 success=False)는 조사로 치지 않는다 — "조회를 못 했다" 는 답에 원인을 요구하면 안 된다
            if (isinstance(part, ToolReturnPart) and part.tool_name in DIAGNOSIS_TOOL_NAMES
                    and isinstance(part.content, KubectlResult) and part.content.success):
                investigated = True
    return investigated


#: 되묻기 문구의 첫머리 — 같은 턴에 이미 언어로 되물었는지 이 문구로 찾는다
LANGUAGE_RETRY_MARK = "답에 한국어가 아닌 글자가 섞였어요."
LANGUAGE_RETRY_MESSAGE = (
    f"{LANGUAGE_RETRY_MARK} 한자·히라가나·가타카나를 모두 한국어 낱말로 바꿔 같은 답을 다시 보내 주세요. "
    "명령어·리소스 이름·로그 원문은 백틱(`) 안에 그대로 두면 돼요."
)

# 한자(확장 A 포함)·히라가나·가타카나. 백틱 안(명령·로그 원문)은 보지 않는다
_FOREIGN_SCRIPT = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CODE = re.compile(r"```.*?```|`[^`]*`", re.S)


def _prose(values: dict[str, Any]) -> list[str]:
    texts = [values.get("narration"), values.get("suggested_next_action")]
    finding = values.get("finding")
    if finding is not None:
        data = finding.model_dump() if hasattr(finding, "model_dump") else finding
        if isinstance(data, dict):
            texts += [data.get(key) for key in ("cause", "evidence", "recommendation")]
    return [text for text in texts if isinstance(text, str)]


def needs_language_retry(ctx: RunContext[Deps], values: dict[str, Any]) -> bool:
    """한국어 답에 한자·가나가 섞였으면 한 번 되묻는다 (오픈소스 모델이 섞어 쓴다, llm_switch.py).

    되묻기는 턴마다 한 번이다 — 그래도 섞이면 답을 버리지 않고 그대로 보여 준다. 재시도 횟수를 다 써서 run 이 실패하면 안 된다.
    """
    if not any(_FOREIGN_SCRIPT.search(_CODE.sub("", text)) for text in _prose(values)):
        return False
    if ctx.max_retries is not None and ctx.retry >= ctx.max_retries:
        return False
    for msg in _current_turn(ctx.messages):
        for part in getattr(msg, "parts", ()):
            if isinstance(part, RetryPromptPart) and _texts(part).startswith(LANGUAGE_RETRY_MARK):
                return False
    return True


_cache: dict[type[KukieResponse], Callable[..., KukieResponse]] = {}


def build_response_for(response_cls: type[KukieResponse]) -> Callable[..., KukieResponse]:
    """응답 클래스 → pydantic-ai output_type 으로 꽂을 조립 함수.

    매개변수 = 응답 클래스의 필드 중 steps 를 뺀 전부 (LLM 몫).
    본문     = steps 를 코드로 채워 response_cls 인스턴스 반환.
    """
    if response_cls in _cache:
        return _cache[response_cls]

    llm_fields = {name: f for name, f in response_cls.model_fields.items() if name != "steps"}

    def build(ctx: RunContext[Deps], **llm_values: Any) -> KukieResponse:
        reply = merged_reply(ctx)
        if reply:
            llm_values |= {"narration": reply, "suggested_next_action": None, "finding": None}
        elif "finding" in llm_fields and needs_finding_retry(ctx, llm_values.get("finding")):
            raise ModelRetry(FINDING_RETRY_MESSAGE)
        elif needs_language_retry(ctx, llm_values):
            logger.info("답에 한자·가나가 섞여 한 번 되묻는다 (run=%s)", getattr(ctx.deps, "run_id", None))
            raise ModelRetry(LANGUAGE_RETRY_MESSAGE)
        return response_cls(steps=collect_steps(ctx), **llm_values)

    # pydantic-ai 는 함수 시그니처에서 LLM 스키마를 만든다 — 여기서 steps 가 빠진 시그니처를 박는다.
    params = [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                annotation=RunContext[Deps])]
    annotations: dict[str, Any] = {"ctx": RunContext[Deps], "return": response_cls}
    for name, f in llm_fields.items():
        # LLM_REQUIRED 칸은 기본값을 빼서 키를 꼭 보내게 한다 (값은 null 이어도 된다)
        required = f.is_required() or name in response_cls.LLM_REQUIRED
        default = inspect.Parameter.empty if required else f.default
        annotation = Annotated[f.annotation, Field(description=f.description)] if f.description else f.annotation
        params.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY,
                                        annotation=annotation, default=default))
        annotations[name] = annotation
    build.__signature__ = inspect.Signature(params, return_annotation=response_cls)  # type: ignore[attr-defined]
    build.__annotations__ = annotations
    build.__name__ = f"build_{response_cls.__name__}"
    build.__doc__ = (response_cls.__doc__ or "") + "\n(steps 는 시스템이 실행 기록에서 채운다.)"

    _cache[response_cls] = build
    return build


# 기본 응답 조립기 — Agent(output_type=build_response)
build_response = build_response_for(KukieResponse)
