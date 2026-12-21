"""一轮讨论可含多次模型请求及只读工具调用，交互协议与小说生成分离。"""
from __future__ import annotations

import asyncio
import inspect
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
    tool_action,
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
from core.generation.streaming import EventSink, SearchProgress, StreamEvent, ignore_event
from core.generation.writing import display_messages

MAX_TOOL_ROUNDS = 8
MAX_CALLS_PER_ROUND = 12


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


def _callbacks(callback: Callable | None, progress: Callable[[str, float], None] | None,
               on_event: EventSink | None) -> tuple[Callable[[str, float], None], EventSink]:
    """兼容旧版第四个参数是进度回调，以及流式版第四个参数是事件回调。"""
    if callback is not None:
        try:
            inspect.signature(callback).bind(None, None)
        except (TypeError, ValueError):
            if on_event is None:
                on_event = callback  # type: ignore[assignment]
        else:
            if progress is None:
                progress = callback  # type: ignore[assignment]
    return progress or (lambda *_: None), on_event or ignore_event


def _keyword_arguments(function: Callable, values: dict[str, object]) -> dict[str, object]:
    """只向旧版或测试替身支持的调用签名传递新增参数。"""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return values
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD
           for parameter in signature.parameters.values()):
        return values
    return {name: value for name, value in values.items() if name in signature.parameters}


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


def _lookup(
    call: ToolExchange, context: DiscussionContext, token: CancelToken,
    seen: set[tuple[str, str]], progress: Callable[[str, float], None],
    on_event: EventSink = ignore_event, index: int = 0,
) -> tuple[ToolExchange, tuple[DiscussionSource, ...], str, SearchProgress | None]:
    """工具原文留给模型。进度只报告本地确认的动作和结果。"""
    def skipped(error: str, status: str) -> tuple[ToolExchange, tuple[DiscussionSource, ...], str, None]:
        return replace(call, result=_json({"error": error})), (), status, None

    duplicate = "重复查阅，当前快照未改变，请使用此前的结果"
    try:
        args = parse_arguments(call.arguments)
        validate_arguments(call.name, args)
    except ValueError as exc:
        invalid = (call.name, call.arguments)
        if invalid in seen:
            return skipped(duplicate, "已跳过重复查阅")
        seen.add(invalid)
        return skipped(str(exc), "查阅请求无效，未执行")

    action = tool_action(call.name, args)
    fingerprint = (call.name, _json(dict(sorted(args.items()))))
    if fingerprint in seen:
        return skipped(duplicate, action + " · 已跳过重复查阅")
    seen.add(fingerprint)
    if call.name == "read_material" and args["stage"] == "prose_style" and context.snapshot.prose_style is None:
        return skipped("正文文笔风格已关闭，无法查阅", "正文文笔风格已关闭，未查阅")

    progress(f"正在{action}…", -1)
    try:
        on_progress = None
        if call.name == "search_work" and on_event is not ignore_event:
            on_progress = lambda counts: on_event(StreamEvent(
                "tool_progress", tool=call.name, index=index, search=counts))
        data = run_tool(context.snapshot, call.name, args, token,
                        **_keyword_arguments(run_tool, {"on_progress": on_progress}))
    except ValueError as exc:
        return skipped(str(exc), action + "未成功")
    outcome = "已" + action
    if call.name == "search_work":
        count = data.search.paragraphs if data.search else len(data.sources)
        if data.search and on_event is not ignore_event:
            outcome = (f"已搜索 {data.search.documents} 份材料，找到 {count} 个匹配段落"
                       + (f"，本页返回 {data.search.returned} 段"
                          if data.search.returned != count else ""))
        else:
            outcome += f" · 找到 {count} 处" if count else " · 未找到匹配内容"
    return replace(call, result=_json(data.data), executed=True), data.sources, outcome, data.search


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
               progress: Callable[[str, float], None], policy: ToolCallPolicy,
               on_lookup: Callable[[str], None], on_event: EventSink = ignore_event,
               stream: bool = False) -> DiscussionResult:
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
            if round_number == 1:
                progress("正在思考，判断是否需要查阅…", -1)
            else:
                progress("正在结合查阅结果继续思考…", -1)
            attempted += 1
            requester = text_model.request_chat
            response = await requester(
                config, messages, token, specs,
                **_keyword_arguments(requester, {
                    "stream": stream,
                    "on_event": on_event,
                    "hide_preview": context.historical_quote is not None,
                }),
            )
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
                    return finish(error="本轮已允许查阅，模型仍要求授权。请重新发送问题。")
                answer = request.answer if request else reply.text
                if context.historical_quote:
                    rendered = None if notice else context.historical_quote.render(answer)
                    if rendered is None:
                        return finish(notice=notice or "未能回填上轮选段，请重新发送问题")
                    answer = rendered
                if request:
                    request.answer = answer
                    return replace(finish(), access_request=request)
                progress("正在整理最终回答…", -1)
                return finish(text=answer, notice=notice)
            if round_number > max_rounds:
                raise ValueError("已达到作品查阅轮数上限，模型仍未给出文字回复")

            completed_calls = list(calls)
            before = len(seen)
            for index, call in enumerate(calls):
                token.raise_if_cancelled()
                on_event(StreamEvent("tool_started", tool=call.name, index=index))
                completed, locations, outcome, search = _lookup(call, context, token, seen,
                                                               progress, on_event, index)
                sources.update(dict.fromkeys(locations))
                completed_calls[index] = completed
                rounds[-1] = replace(reply, calls=tuple(completed_calls))
                on_lookup(outcome)
                on_event(StreamEvent("tool_completed", tool=call.name, index=index,
                                     search=search, executed=completed.executed))
                if policy == DIRECT_CONTEXT_TOOL_POLICY and not completed.executed:
                    raise ValueError(outcome)
            if len(seen) == before:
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
            callback: Callable | None = None,
            *, policy: ToolCallPolicy = DISCUSSION_TOOL_POLICY,
            on_lookup: Callable[[str], None] = lambda _: None,
            on_event: EventSink | None = None,
            progress: Callable[[str, float], None] | None = None,
            stream: bool = False) -> DiscussionResult:
    if not context.question.strip():
        raise ValueError("请先输入要讨论的问题")
    event_callback = callback is not None
    if callback is not None:
        try:
            event_callback = len(inspect.signature(callback).parameters) == 1
        except (TypeError, ValueError):
            pass
    progress, on_event = _callbacks(callback, progress, on_event)
    stream = stream or event_callback
    if stream: on_event(StreamEvent("stream_started"))
    try:
        result = asyncio.run(_run(config, context, token, progress, policy, on_lookup,
                                  on_event, stream))
    except GenerationCancelled:
        if stream: on_event(StreamEvent("stream_cancelled"))
        raise
    except Exception:
        if stream: on_event(StreamEvent("stream_failed"))
        raise
    if stream:
        on_event(StreamEvent("stream_cancelled" if result.cancelled else
                             "stream_failed" if result.error or result.notice else
                             "stream_completed"))
    return result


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
    callback: Callable | None = None,
    *, on_lookup: Callable[[str], None] = lambda _: None,
    on_event: EventSink | None = None,
    progress: Callable[[str, float], None] | None = None,
    stream: bool = False,
) -> DiscussionResult:
    """仅在作者允许后调用。复用原始材料、引用和历史，不重读编辑区或加入临时答复。"""
    if (first.access_request is None or config.provider != first.trace.provider
            or config.model != first.trace.model):
        raise ValueError("查阅申请与本轮讨论不符")
    granted = context_with_permission(first.access_request.take_context())
    result = discuss(config, granted, token, callback, on_lookup=on_lookup,
                     on_event=on_event, progress=progress, stream=stream)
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
