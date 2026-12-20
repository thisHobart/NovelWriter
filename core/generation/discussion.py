"""一轮讨论可含多次模型请求及只读工具调用，交互协议与小说生成分离。"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, replace

from core.common import api_providers as api
from core.common.cancellation import CancelToken, GenerationCancelled
from core.generation import text_model
from core.generation.discussion_access import AccessRequest, parse_access_request
from core.generation.discussion_context import RULES, DiscussionContext, style_rules
from core.generation.discussion_tools import (
    parse_arguments,
    run_tool,
    tool_specs,
    validate_arguments,
)
from core.generation.novel import (
    DiscussionAccess,
    DiscussionRound,
    DiscussionSource,
    DiscussionTrace,
    Message,
    ToolExchange,
)
from core.generation.writing import display_messages

MAX_TOOL_ROUNDS = 8
MAX_CALLS_PER_ROUND = 12
TOOL_LABELS = {
    "get_work_overview": "正在查看作品目录…",
    "read_material": "正在查阅阶段材料…",
    "read_chapter": "正在阅读章节正文…",
    "read_chapter_plan": "正在查看章节规划…",
    "search_work": "正在搜索相关内容…",
    "read_passage": "正在读取原文片段…",
}


@dataclass(frozen=True)
class ToolCallPolicy:
    """上层流程的工具调用边界。底层工具和结果格式保持共用。"""

    name: str
    max_rounds: int | None = None
    max_calls_per_round: int | None = None


DISCUSSION_TOOL_POLICY = ToolCallPolicy("discussion")
DIRECT_CONTEXT_TOOL_POLICY = ToolCallPolicy("direct_context")


def _json(data: object, *, indent: int | None = None) -> str:
    return json.dumps(data, ensure_ascii=False, indent=indent)


def _assistant(reply: DiscussionRound) -> dict:
    return {
        "role": "assistant",
        "content": reply.text or None,
        "tool_calls": [{"id": call.call_id, "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments}}
                       for call in reply.calls],
    }


def _tool_message(call: ToolExchange) -> dict:
    return {"role": "tool", "tool_call_id": call.call_id, "content": call.result}


def _calls(message: object, previous_ids: set[str], clean: Callable[[str], str],
           max_calls: int) -> tuple[ToolExchange, ...]:
    raw = getattr(message, "tool_calls", None)
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > max_calls:
        raise ValueError("模型返回的工具调用数量或格式异常")
    calls = []
    for tool in raw:
        function = getattr(tool, "function", None)
        parts = (getattr(tool, "id", None), getattr(function, "name", None),
                 getattr(function, "arguments", None))
        if getattr(tool, "type", None) != "function" or not all(isinstance(p, str) for p in parts):
            raise ValueError("模型返回了不兼容的工具调用协议")
        call_id, name, arguments = map(clean, parts)
        if not call_id.strip() or not name.strip() or call_id in previous_ids:
            raise ValueError("模型返回了缺失或重复的工具调用标识")
        previous_ids.add(call_id)
        calls.append(ToolExchange(call_id, name, arguments, "", False))
    return tuple(calls)


@dataclass(frozen=True)
class DiscussionResult:
    trace: DiscussionTrace
    sources: tuple[DiscussionSource, ...]
    text: str = ""
    notice: str = ""
    error: str = ""
    cancelled: bool = False
    access_request: AccessRequest | None = None


async def _run(config: api.APIConfig, context: DiscussionContext, token: CancelToken,
               progress: Callable[[str, float], None], policy: ToolCallPolicy) -> DiscussionResult:
    max_rounds = policy.max_rounds if policy.max_rounds is not None else MAX_TOOL_ROUNDS
    max_calls_per_round = (policy.max_calls_per_round if policy.max_calls_per_round is not None
                           else MAX_CALLS_PER_ROUND)
    specs = tool_specs(context.snapshot) if context.allow_tools else []
    options = api.request_options(config.provider)
    messages = [{"role": m.role, "content": m.content} for m in context.messages]
    sources = dict.fromkeys(context.sources)
    rounds: list[DiscussionRound] = []
    ids: set[str] = set()
    seen: set[tuple[str, str]] = set()
    attempted = 0

    def clean(value: str) -> str:
        value = value.encode("utf-8", errors="replace").decode()
        for secret in (config.api_key, config.base_url):
            if secret and secret != "not-needed":
                value = value.replace(secret, "[已隐藏]")
        return value

    def finish(*, text: str = "", notice: str = "", error: str = "", cancelled: bool = False) -> DiscussionResult:
        trace = DiscussionTrace(context.messages, config.provider, config.model, _json(specs),
                                _json(options), tuple(rounds), attempted)
        return DiscussionResult(trace, tuple(sources), text, notice, error, cancelled)

    try:
        for round_number in range(1, max_rounds + 2):
            token.raise_if_cancelled()
            progress("正在思考中…", -1)
            attempted += 1
            response = await text_model.request_chat(config, messages, token, specs)
            choices = getattr(response, "choices", None)
            choice = choices[0] if isinstance(choices, list) and choices else None
            message = getattr(choice, "message", None)
            text = getattr(message, "content", None)
            model = getattr(response, "model", None)
            reason = getattr(choice, "finish_reason", None)
            reply = DiscussionRound(
                clean(model) if isinstance(model, str) else "",
                clean(reason) if isinstance(reason, str) else "",
                text_model.response_usage(response),
                text=clean(text) if isinstance(text, str) else "",
            )
            rounds.append(reply)
            calls = _calls(message, ids, clean, max_calls_per_round)
            estimate = None
            if reply.usage.actual is None and (reply.text or calls):
                output = reply.text + ("".join(call.name + call.arguments for call in calls))
                payload = {"messages": messages, "tools": specs, **options}
                estimate = text_model.estimate_tokens(_json(payload)) + text_model.estimate_tokens(output)
            rounds[-1] = reply = replace(reply, calls=calls, estimated_total=estimate)
            token.raise_if_cancelled()
            if calls and not specs:
                raise ValueError("查阅工具已关闭，服务仍返回了工具调用。请检查模型配置")
            if calls and reason in ("length", "content_filter"):
                raise ValueError("服务截断或过滤了工具调用，本轮讨论未完成")
            if not calls:
                if reason == "tool_calls" or getattr(message, "function_call", None):
                    raise ValueError("服务返回了不兼容的工具调用协议。可关闭查阅工具后重新发送")
                if not reply.text.strip():
                    raise ValueError("服务过滤了回复" if reason == "content_filter" else "模型未返回文字")
                notice = {
                    "content_filter": "服务过滤了部分内容",
                    "length": "达到服务端长度上限，返回内容可能不完整",
                }.get(reply.finish_reason, "")
                request = (parse_access_request(reply.text, context, clean)
                           if policy == DISCUSSION_TOOL_POLICY else None)
                if request and notice:
                    return finish(notice=notice)
                if request and request.needs_style and context.snapshot.prose_style is None:
                    return finish(text=request.answer, notice="正文文笔风格已关闭，未发起查阅。")
                if request and specs:
                    return finish(error="本轮已允许查阅，模型仍要求授权。请检查请求记录。")
                answer = request.answer if request else reply.text
                if context.historical_quote:
                    rendered = None if notice else context.historical_quote.render(answer)
                    if rendered is None:
                        return finish(notice=notice or "未能回填上轮选段，请在请求记录中核对原始回复")
                    answer = rendered
                if request:
                    request.answer = answer
                    return replace(finish(), access_request=request)
                return finish(text=answer, notice=notice)
            if round_number > max_rounds:
                raise ValueError("已达到作品查阅轮数上限，模型仍未给出文字回复")

            completed_calls = list(calls)
            new_requests = 0
            for index, call in enumerate(calls):
                token.raise_if_cancelled()
                result = {"error": "重复查阅，当前快照未改变，请使用此前的结果"}
                executed = False
                invalid = (call.name, call.arguments)
                try:
                    args = parse_arguments(call.arguments)
                    validate_arguments(call.name, args)
                except ValueError as exc:
                    if invalid not in seen:
                        seen.add(invalid)
                        new_requests += 1
                        result = {"error": str(exc)}
                else:
                    fingerprint = (call.name, _json(dict(sorted(args.items()))))
                    if fingerprint not in seen:
                        seen.add(fingerprint)
                        new_requests += 1
                        try:
                            data = run_tool(context.snapshot, call.name, args, token)
                        except ValueError as exc:
                            result = {"error": str(exc)}
                        else:
                            sources.update(dict.fromkeys(data.sources))
                            result = data.data
                            executed = True
                completed_calls[index] = replace(call, result=_json(result), executed=executed)
                rounds[-1] = replace(reply, calls=tuple(completed_calls))
                progress(TOOL_LABELS.get(call.name, "正在查阅作品…") if executed else "查阅未完成", -1)
            if not new_requests:
                raise ValueError("模型反复发出相同的查阅请求，本轮讨论已停止")

            assistant = _assistant(rounds[-1])
            # 某些兼容服务要求在本轮回传该字段，只保留在网络请求的内存中。
            reasoning = getattr(message, "reasoning_content", None)
            if isinstance(reasoning, str) and reasoning:
                assistant["reasoning_content"] = reasoning
            messages.extend((assistant, *map(_tool_message, completed_calls)))
    except GenerationCancelled:
        return finish(cancelled=True)
    except ValueError as exc:
        return finish(error=clean(str(exc)))
    raise RuntimeError("讨论未完成")


def discuss(config: api.APIConfig, context: DiscussionContext, token: CancelToken,
            progress: Callable[[str, float], None] = lambda *_: None,
            *, policy: ToolCallPolicy = DISCUSSION_TOOL_POLICY) -> DiscussionResult:
    if not context.question.strip():
        raise ValueError("请先输入要讨论的问题")
    return asyncio.run(_run(config, context, token, progress, policy))


def resolve_without_tools(first: DiscussionResult, *, cancel: bool) -> DiscussionResult:
    """拒绝时已有限定范围的答复。两种选择都不再请求服务。"""
    if first.access_request is None:
        raise ValueError("本轮没有待处理的查阅申请")
    first.access_request.take_context()
    access = DiscussionAccess("cancelled" if cancel else "declined")
    return DiscussionResult(replace(first.trace, access=access), first.sources,
                            text="" if cancel else first.access_request.limited_answer, cancelled=cancel)


def context_with_permission(context: DiscussionContext) -> DiscussionContext:
    """从发送时的消息构建授权后的输入，供容量估算和实际发送共用。"""
    system = RULES + (
        "作者已允许本轮查阅。请用只读工具从提问时的作品中查证缺少的依据，"
        "结合已提供的资料回答原问题，标明实际来源。无需再次申请。"
    ) + style_rules(context.snapshot, allow_tools=True)
    return replace(context, messages=(Message("system", system), *context.messages[1:]), allow_tools=True)


def continue_with_tools(
    config: api.APIConfig, first: DiscussionResult, token: CancelToken,
    progress: Callable[[str, float], None] = lambda *_: None,
) -> DiscussionResult:
    """仅在作者允许后调用。复用原始材料、引用和历史，不重读编辑区或加入临时答复。"""
    if (first.access_request is None or config.provider != first.trace.provider
            or config.model != first.trace.model):
        raise ValueError("查阅申请与本轮讨论不符")
    granted = context_with_permission(first.access_request.take_context())
    result = discuss(config, granted, token, progress)
    trace = replace(first.trace, rounds=first.trace.rounds + result.trace.rounds,
                    attempted=first.trace.attempted + result.trace.attempted,
                    access=DiscussionAccess("allowed", granted.messages[0].content, result.trace.tools))
    if result.text and not result.notice:
        # 只核对模型明确申请的材料，不靠作者问题里的关键词猜测意图。
        needs_style = first.access_request.needs_style
        read_style = any(call.executed and call.name == "read_material"
                         and parse_arguments(call.arguments)["stage"] == "prose_style"
                         for reply in result.trace.rounds for call in reply.calls)
        if needs_style and not read_style:
            return DiscussionResult(trace, first.sources, text=first.access_request.limited_answer,
                                    notice="本轮未读取到申请的正文文笔风格，已保留原有回答。")
        if not read_style and not set(result.sources).difference(first.sources):
            return DiscussionResult(trace, first.sources, text=first.access_request.limited_answer,
                                    notice="本轮没有取得新的原文依据，已保留原有资料支持的回答。")
    return replace(result, trace=trace)


def preview_text(context: DiscussionContext) -> str:
    text = display_messages(context.messages)
    if not context.allow_tools:
        return text + "\n\n── 作品查阅工具已关闭 ──\n若缺少依据，AI 可申请本轮查阅，允许前不提供工具。"
    return text + "\n\n── 随请求发送的只读工具 ──\n" + _json(tool_specs(context.snapshot), indent=2)


def trace_text(trace: DiscussionTrace) -> str:
    heading = "首次请求消息" if trace.attempted else "准备发送的消息"
    parts = [f"── {heading} ──\n" + display_messages(trace.messages)]
    tools = json.loads(trace.tools)
    if tools:
        parts.append("── 每次请求的工具定义 ──\n" + _json(tools, indent=2))
    elif trace.access:
        parts.append("── 首次请求未提供查阅工具 ──")
    if json.loads(trace.options):
        parts.append("── 每次请求的服务选项 ──\n" + trace.options)
    for number, reply in enumerate(trace.rounds, 1):
        detail = f"── 第 {number} 次响应 ──\n{reply.usage_label()}"
        if reply.returned_model:
            detail += f" · {reply.returned_model}"
        if reply.finish_reason:
            detail += f" · {reply.finish_reason}"
        if reply.calls:
            detail += "\n" + _json(_assistant(reply), indent=2)
            if number < trace.attempted:
                detail += "\n下一次请求沿用之前的消息，并追加上方工具调用及以下工具返回。"
            for call in reply.calls:
                if call.result:
                    status = "已查阅" if call.executed else "未完成"
                    detail += f"\n{status} · {call.name} · tool_call_id={call.call_id}\n"
                    detail += _json(json.loads(call.result), indent=2)
        elif reply.text:
            detail += "\n" + reply.text
        parts.append(detail)
        if number == 1 and trace.access:
            access = trace.access
            if access.decision == "allowed":
                parts.append("── 作者允许本轮查阅 ──\n后续请求沿用首次的问题、引用和材料，替换系统消息并提供工具。"
                             "\n\n" + access.system + "\n\n" + _json(json.loads(access.tools), indent=2))
            elif access.decision == "declined":
                parts.append("── 作者选择仅依据现有资料回答，未追加请求 ──")
            else:
                parts.append("── 作者取消本轮，未追加请求 ──")
    if trace.attempted > len(trace.rounds):
        parts.append(f"── 第 {trace.attempted} 次请求未取得可记录响应 ──")
    return "\n\n".join(parts)
