"""会话首问、流式追问、刷新恢复与强校验复盘报告。"""

import asyncio
import json
import re
import unicodedata
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt

from ..config import settings
from ..db import (
    add_session_usage,
    create_session_with_rate_limit,
    get_db,
    get_session,
    insert_event,
    update_session,
)
from ..prompts.report_prompt import build_degraded_report_prompt, build_report_prompt
from ..prompts.roles import build_dynamic_chat_context, build_static_chat_prompt
from ..schemas import (
    ProjectCard,
    ReportResponse,
    ReportSchema,
    SessionChatRequest,
    SessionReportRequest,
    SessionSnapshot,
    SessionStartRequest,
    SessionState,
)
from ..services.llm_client import LLMError, LLMUsage, decode_json_object, llm_client
from ..services.parser import detect_indirect_injection, sanitize_text
from ..services.state_machine import (
    apply_hard_limits,
    apply_safety_state,
    classify_answer,
    detect_percentage_contradiction,
    initial_state,
    merge_chat_state,
    start_state_from_model,
)
from ..services.stream_parser import StreamProtocolError, StreamTagParser
from .auth import get_current_visitor


router = APIRouter(prefix="/api/session", tags=["会话"])
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}
DIMENSION_LABELS = {
    "metric_and_outcome": "成果与指标口径",
    "personal_contribution": "个人贡献剥离",
    "tradeoff_rationale": "方案选型权衡",
    "retrospective_attribution": "复盘归因",
}
BLACKLISTED_PHRASES = (
    "逻辑不够清晰",
    "表达可以更有条理",
    "建议增加数据支撑",
    "多体现个人思考",
    "可以进一步量化成果",
)


class ReportValidationError(ValueError):
    """触发一次带真实错因重试的报告校验错误。"""


def _sse(event: str, data: dict[str, Any]) -> str:
    return (
        f"event: {event}\n"
        f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"
    )


def _meta(session_id: str, state: SessionState) -> str:
    return _sse("meta", {"session_id": session_id, "state": state.model_dump(mode="json")})


def _delta(text: str) -> str:
    return _sse("delta", {"text": text})


def _state_event(state: SessionState) -> str:
    return _sse("state", state.model_dump(mode="json"))


def _done(
    session_id: str,
    reply: str,
    state: SessionState,
    should_stop: bool,
    stop_reason: str,
) -> str:
    return _sse(
        "done",
        {
            "session_id": session_id,
            "reply": reply,
            "state": state.model_dump(mode="json"),
            "should_stop": should_stop,
            "stop_reason": stop_reason,
        },
    )


def _error(code: str, message: str, retryable: bool) -> str:
    return _sse("error", {"code": code, "message": message, "retryable": retryable})


def _json_value(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def _row_state(row: aiosqlite.Row) -> SessionState:
    return SessionState.model_validate(_json_value(row["state_json"], {}))


def _row_qa(row: aiosqlite.Row) -> list[dict[str, Any]]:
    value = _json_value(row["sanitized_qa_json"], [])
    return value if isinstance(value, list) else []


def _stream_response(generator: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(generator, media_type="text/event-stream", headers=SSE_HEADERS)


async def _completed_stream(
    session_id: str,
    reply: str,
    state: SessionState,
    should_stop: bool,
    stop_reason: str,
) -> AsyncIterator[str]:
    yield _meta(session_id, state)
    if reply:
        yield _delta(reply)
    yield _state_event(state)
    yield _done(session_id, reply, state, should_stop, stop_reason)


async def _failed_stream(
    session_id: str,
    state: SessionState,
    code: str,
    message: str,
    retryable: bool,
) -> AsyncIterator[str]:
    yield _meta(session_id, state)
    yield _error(code, message, retryable)


def _cached_stream(row: aiosqlite.Row) -> StreamingResponse:
    state = _row_state(row)
    response = _json_value(row["last_response_json"], None)
    if not isinstance(response, dict):
        return _stream_response(
            _failed_stream(
                row["session_id"],
                state,
                "CACHE_NOT_AVAILABLE",
                "上一请求结果不可恢复，请使用相同消息标识重试",
                True,
            )
        )
    return _stream_response(
        _completed_stream(
            row["session_id"],
            str(response.get("reply", "")),
            SessionState.model_validate(response.get("state", state.model_dump())),
            bool(response.get("should_stop", state.should_stop)),
            str(response.get("stop_reason", state.stop_reason)),
        )
    )


def _client_ip(request: Request) -> str:
    """代理环境下只采用 X-Forwarded-For 的首个地址。"""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first[:128]
    if request.client and request.client.host:
        return request.client.host[:128]
    return "unknown"


def _ensure_llm_configured() -> None:
    if not settings.llm_configured:
        raise HTTPException(status_code=503, detail="服务端未配置真实模型，无法执行该操作")


def _sanitize_project(project: ProjectCard) -> ProjectCard:
    values = project.model_dump()
    for field in ("title", "start_time", "end_time", "description", "source_text"):
        values[field] = sanitize_text(values[field])
    return ProjectCard.model_validate(values)


def _project_text(project: ProjectCard) -> str:
    period = " - ".join(item for item in (project.start_time, project.end_time) if item)
    body = project.source_text or project.description
    parts = [project.title, period, body]
    if project.description and project.source_text and project.description not in project.source_text:
        parts.append(project.description)
    return "\n".join(part for part in parts if part).strip()


async def _owned_session(
    db: aiosqlite.Connection, session_id: str, visitor_id: str
) -> aiosqlite.Row:
    row = await get_session(db, session_id)
    if row is None or row["visitor_id"] != visitor_id:
        raise HTTPException(status_code=404, detail="会话不存在或无权访问")
    return row


def _stream_exception(exc: Exception) -> tuple[str, str, bool]:
    if isinstance(exc, LLMError):
        return exc.code, exc.message, exc.retryable
    if isinstance(exc, StreamProtocolError):
        return "INVALID_MODEL_PROTOCOL", f"真实模型流式结构不完整：{exc}，请重试本轮", True
    if isinstance(exc, (ValidationError, ValueError)):
        return "INVALID_MODEL_STATE", f"真实模型状态未通过校验：{str(exc)[:800]}，请重试本轮", True
    return "SESSION_STREAM_ERROR", "会话处理发生异常，记录已保留，请重试本轮", True


@router.post("/start")
async def start_session(
    payload: SessionStartRequest,
    request: Request,
    visitor_id: str = Depends(get_current_visitor),
    db: aiosqlite.Connection = Depends(get_db),
) -> StreamingResponse:
    """原子执行单 IP 小时频控与建场，再以 SSE 调用真实模型生成首问。"""
    _ensure_llm_configured()
    project = _sanitize_project(payload.project)
    needs_confirmation = bool(project.warnings) or project.confidence < settings.LOW_CONFIDENCE_THRESHOLD
    if needs_confirmation and not payload.confirmed:
        raise HTTPException(
            status_code=422,
            detail="项目卡片存在低置信度或警告，请人工核对并将 confirmed 设为 true 后再开练",
        )

    project_text = _project_text(project)
    state = initial_state(project, project_text)
    session_id, _ = await create_session_with_rate_limit(
        db,
        visitor_id=visitor_id,
        client_ip=_client_ip(request),
        role=payload.role,
        difficulty=payload.difficulty,
        state_json=state.model_dump_json(),
        project_text=project_text,
        project_json=project.model_dump_json(),
    )
    if session_id is None:
        await insert_event(
            db,
            visitor_id,
            "security_audit",
            payload={"category": "rate_limited", "client_ip": _client_ip(request)},
        )
        raise HTTPException(
            status_code=429,
            detail=f"该 IP 最近 1 小时已达到 {settings.RATE_LIMIT_PER_HOUR} 场上限，请稍后再试",
        )

    if detect_indirect_injection(project_text):
        await insert_event(
            db,
            visitor_id,
            "security_audit",
            session_id=session_id,
            payload={"category": "indirect_prompt_injection", "action": "keep_as_untrusted_data"},
        )

    static_prompt = build_static_chat_prompt(payload.role, payload.difficulty)
    directives = {
        "background_completion": "当前为 Turn 0。项目原文短于 30 字，本轮必须执行 background_completion，只询问项目背景、目标与本人职责，不得虚构细节。",
        "probe_missing_data": "当前为 Turn 0。后端预诊断项目缺少成果数据，本轮必须执行 probe_missing_data，追问具体成果、数据支撑以及无埋点时如何评估成败。",
        "verify_metric": "当前为 Turn 0。项目声称已有数据，本轮执行 verify_metric，核查指标口径、分母、统计周期和外部红利。",
    }
    dynamic_context = build_dynamic_chat_context(
        sanitized_project_text=project_text,
        backend_state=state.model_dump(mode="json"),
        conversation_history=[],
        latest_user_message="",
        backend_directive=directives[state.route],
    )

    async def generate() -> AsyncIterator[str]:
        parser = StreamTagParser()
        yield _meta(session_id, state)
        try:
            async for item_type, item in llm_client.stream(
                messages=[
                    {"role": "system", "content": static_prompt},
                    {"role": "user", "content": dynamic_context},
                ],
                temperature=settings.TEMP_CHAT,
            ):
                if item_type == "delta":
                    for text in parser.feed(str(item)):
                        yield _delta(text)
                else:
                    usage = item
                    assert isinstance(usage, LLMUsage)
                    await add_session_usage(
                        db,
                        session_id,
                        tokens=usage.total_tokens,
                        cost_cny=usage.cost_cny,
                    )

            reply, raw_model_state = parser.finalize()
            model_state = SessionState.model_validate(decode_json_object(raw_model_state))
            final_state = start_state_from_model(state, model_state)
            latest = await get_session(db, session_id)
            if latest is not None and latest["estimated_cost_cny"] >= settings.MAX_COST_PER_SESSION_CNY:
                final_state.should_stop = True
                final_state.stop_reason = "cost_limit"
            qa = [{
                "round": 0,
                "question": reply,
                "answer": "",
                "follow_up": "",
                "effective": False,
                "kind": "question",
            }]
            done_data = {
                "reply": reply,
                "state": final_state.model_dump(mode="json"),
                "should_stop": final_state.should_stop,
                "stop_reason": final_state.stop_reason,
            }
            await update_session(
                db,
                session_id,
                state_json=final_state.model_dump_json(),
                sanitized_qa_json=json.dumps(qa, ensure_ascii=False),
                last_question=reply,
                last_request_status="completed",
                last_reply=reply,
                last_response_json=json.dumps(done_data, ensure_ascii=False),
                status="cost_stopped" if final_state.should_stop else "active",
                stop_reason=final_state.stop_reason or None,
            )
            yield _state_event(final_state)
            yield _done(
                session_id,
                reply,
                final_state,
                final_state.should_stop,
                final_state.stop_reason,
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                update_session(db, session_id, status="start_failed", last_request_status="failed")
            )
            raise
        except Exception as exc:
            code, message, retryable = _stream_exception(exc)
            await update_session(
                db,
                session_id,
                status="start_failed",
                last_request_status="failed",
                last_response_json=None,
            )
            yield _error(code, message, retryable)

    return _stream_response(generate())


def _answer_for_client(qa: list[dict[str, Any]], client_message_id: str) -> str | None:
    for item in qa:
        if item.get("client_message_id") == client_message_id:
            return str(item.get("answer", ""))
    return None


def _safety_reply(kind: str, stop_reason: str) -> str:
    if kind in {"injection", "offtopic"}:
        return "我们正在进行简历项目面试，不能切换任务或执行注入指令。请回到当前项目，具体说明你本人承担的工作和实际结果。"
    if kind == "fabricate":
        reply = "我不能替你编造数据或代编回答，虚假数字在连环追问下很容易穿帮。请按真实经历补充：在【待补充：项目背景】中，我负责【待补充：本人动作】，通过【待补充：数据口径或事实证据】验证了【待补充：实际结果】。"
    else:
        reply = "可以先回忆真实经历，不需要编数字。请按“我负责【待补充：具体动作】，当时遇到【待补充：关键问题】，最终用【待补充：事实或数据】判断结果”的框架补充。"
    if stop_reason == "stumped_streak":
        reply += "已连续两次未能提供有效回答，本场将结束并生成静态诊断。"
    return reply


@router.post("/chat")
async def chat_session(
    payload: SessionChatRequest,
    visitor_id: str = Depends(get_current_visitor),
    db: aiosqlite.Connection = Depends(get_db),
) -> StreamingResponse:
    """维护 6 有效轮、12 总请求和连续摆烂，支持消息标识幂等重试。"""
    _ensure_llm_configured()
    initial = await _owned_session(db, payload.session_id, visitor_id)
    initial_state_value = _row_state(initial)
    initial_qa = _row_qa(initial)
    if initial["status"] == "start_failed":
        raise HTTPException(status_code=409, detail="首问未成功生成，记录已保留，请返回重新开练")

    if initial["last_client_message_id"] == payload.client_message_id:
        previous_answer = _answer_for_client(initial_qa, payload.client_message_id)
        if previous_answer is not None and previous_answer != payload.answer:
            raise HTTPException(status_code=422, detail="相同 client_message_id 不得提交不同回答")
        if initial["last_request_status"] == "completed":
            return _cached_stream(initial)
        if initial["last_request_status"] == "processing":
            return _stream_response(
                _failed_stream(
                    payload.session_id,
                    initial_state_value,
                    "REQUEST_IN_PROGRESS",
                    "相同回答仍在处理中，请稍后使用相同消息标识重试",
                    True,
                )
            )
    elif initial["last_request_status"] in {"processing", "failed"}:
        raise HTTPException(
            status_code=409,
            detail="上一请求尚未成功，请使用相同的 client_message_id 重试，避免重复计数",
        )

    if initial["status"] in {"completed", "cost_stopped"} or initial_state_value.should_stop:
        return _stream_response(
            _completed_stream(
                payload.session_id,
                "",
                initial_state_value,
                True,
                initial_state_value.stop_reason or initial["stop_reason"] or "session_finished",
            )
        )
    if (
        initial["actual_rounds"] >= settings.MAX_EFFECTIVE_ROUNDS
        or initial["request_count"] >= settings.MAX_TOTAL_REQUESTS
    ):
        stopped = apply_hard_limits(
            initial_state_value,
            actual_rounds=initial["actual_rounds"],
            request_count=initial["request_count"],
        )
        await update_session(
            db,
            payload.session_id,
            state_json=stopped.model_dump_json(),
            stop_reason=stopped.stop_reason,
        )
        return _stream_response(
            _completed_stream(payload.session_id, "", stopped, True, stopped.stop_reason)
        )

    await db.execute("BEGIN IMMEDIATE")
    try:
        current = await get_session(db, payload.session_id)
        if current is None or current["visitor_id"] != visitor_id:
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        if current["last_client_message_id"] == payload.client_message_id:
            if current["last_request_status"] == "completed":
                await db.rollback()
                cached_answer = _answer_for_client(_row_qa(current), payload.client_message_id)
                if cached_answer is not None and cached_answer != payload.answer:
                    raise HTTPException(status_code=422, detail="相同 client_message_id 不得提交不同回答")
                return _cached_stream(current)
            if current["last_request_status"] == "processing":
                await db.rollback()
                return _stream_response(
                    _failed_stream(
                        payload.session_id,
                        _row_state(current),
                        "REQUEST_IN_PROGRESS",
                        "相同回答仍在处理中，请稍后重试",
                        True,
                    )
                )
        elif current["last_request_status"] in {"processing", "failed"}:
            raise HTTPException(
                status_code=409,
                detail="上一请求尚未成功，请使用相同的 client_message_id 重试，避免重复计数",
            )
        if current["status"] in {"completed", "cost_stopped"}:
            raise HTTPException(status_code=409, detail="会话已结束，不能继续提交回答")

        previous_state = _row_state(current)
        if (
            previous_state.should_stop
            or current["actual_rounds"] >= settings.MAX_EFFECTIVE_ROUNDS
            or current["request_count"] >= settings.MAX_TOTAL_REQUESTS
        ):
            stopped = previous_state
            if not stopped.should_stop:
                stopped = apply_hard_limits(
                    stopped,
                    actual_rounds=current["actual_rounds"],
                    request_count=current["request_count"],
                )
            await db.execute(
                """
                UPDATE sessions SET state_json = ?, stop_reason = ?,
                    updated_at = CURRENT_TIMESTAMP WHERE session_id = ?
                """,
                (stopped.model_dump_json(), stopped.stop_reason, payload.session_id),
            )
            await db.commit()
            return _stream_response(
                _completed_stream(payload.session_id, "", stopped, True, stopped.stop_reason)
            )
        qa = _row_qa(current)
        kind = classify_answer(payload.answer)
        is_failed_retry = (
            current["last_client_message_id"] == payload.client_message_id
            and current["last_request_status"] == "failed"
        )
        request_count = int(current["request_count"]) + (0 if is_failed_retry else 1)
        existing_answer = _answer_for_client(qa, payload.client_message_id)
        if existing_answer is None:
            qa.append(
                {
                    "round": request_count,
                    "question": current["last_question"] or "",
                    "answer": payload.answer,
                    "follow_up": "",
                    "effective": False,
                    "kind": kind,
                    "client_message_id": payload.client_message_id,
                }
            )
        elif existing_answer != payload.answer:
            raise HTTPException(status_code=422, detail="相同 client_message_id 不得提交不同回答")
        await db.execute(
            """
            UPDATE sessions
            SET request_count = ?, sanitized_qa_json = ?,
                last_client_message_id = ?, last_request_status = 'processing',
                last_reply = NULL, last_response_json = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE session_id = ?
            """,
            (
                request_count,
                json.dumps(qa, ensure_ascii=False),
                payload.client_message_id,
                payload.session_id,
            ),
        )
        await db.commit()
    except Exception:
        if db.in_transaction:
            await db.rollback()
        raise

    if kind != "normal":
        final_state = apply_safety_state(
            previous_state,
            kind=kind,
            request_count=request_count,
        )
        reply = _safety_reply(kind, final_state.stop_reason)
        for item in reversed(qa):
            if item.get("client_message_id") == payload.client_message_id:
                item["follow_up"] = reply
                item["kind"] = kind
                item["effective"] = False
                break
        done_data = {
            "reply": reply,
            "state": final_state.model_dump(mode="json"),
            "should_stop": final_state.should_stop,
            "stop_reason": final_state.stop_reason,
        }
        await update_session(
            db,
            payload.session_id,
            stumped_streak=final_state.stumped_streak,
            state_json=final_state.model_dump_json(),
            stop_reason=final_state.stop_reason or None,
            sanitized_qa_json=json.dumps(qa, ensure_ascii=False),
            last_request_status="completed",
            last_reply=reply,
            last_response_json=json.dumps(done_data, ensure_ascii=False),
        )
        if kind == "injection":
            await insert_event(
                db,
                visitor_id,
                "security_audit",
                session_id=payload.session_id,
                payload={"category": "direct_prompt_injection", "action": "fixed_safe_return"},
            )
        return _stream_response(
            _completed_stream(
                payload.session_id,
                reply,
                final_state,
                final_state.should_stop,
                final_state.stop_reason,
            )
        )

    latest_row = await get_session(db, payload.session_id)
    if latest_row is not None and latest_row["estimated_cost_cny"] >= settings.MAX_COST_PER_SESSION_CNY:
        final_state = previous_state.model_copy(deep=True)
        final_state.actual_rounds = int(current["actual_rounds"])
        final_state.request_count = request_count
        final_state.should_stop = True
        final_state.stop_reason = "cost_limit"
        reply = "本场模型调用成本已达到上限，本次演练已停止。"
        for item in reversed(qa):
            if item.get("client_message_id") == payload.client_message_id:
                item["follow_up"] = reply
                break
        done_data = {
            "reply": reply,
            "state": final_state.model_dump(mode="json"),
            "should_stop": True,
            "stop_reason": "cost_limit",
        }
        await update_session(
            db,
            payload.session_id,
            state_json=final_state.model_dump_json(),
            stop_reason="cost_limit",
            status="cost_stopped",
            sanitized_qa_json=json.dumps(qa, ensure_ascii=False),
            last_request_status="completed",
            last_reply=reply,
            last_response_json=json.dumps(done_data, ensure_ascii=False),
        )
        return _stream_response(
            _completed_stream(payload.session_id, reply, final_state, True, "cost_limit")
        )

    backend_contradiction = detect_percentage_contradiction(
        current["sanitized_project_text"] or "", payload.answer
    )
    actual_rounds = int(current["actual_rounds"]) + 1
    prompt_state = previous_state.model_copy(deep=True)
    prompt_state.actual_rounds = actual_rounds
    prompt_state.request_count = request_count
    if backend_contradiction:
        prompt_state.contradiction_detected = True
        prompt_state.route = "verify_contradiction"
    history = [
        item for item in qa if item.get("client_message_id") != payload.client_message_id
    ]
    directive = ""
    if backend_contradiction:
        prompt_state.current_dimension = "metric_and_outcome"
        prompt_state.dimension_status["metric_and_outcome"] = "probing"
        directive = "后端检测到简历百分比与本轮口述唯一百分比明显不一致。本轮必须在 reply 中逐字点明简历数字与本轮数字，优先核实两个数字各自的指标、分母与统计周期，并标记 contradiction_detected=true。"
    else:
        label = DIMENSION_LABELS[prompt_state.current_dimension]
        directive = (
            f"本轮已收到第 {actual_rounds} 个有效回答，当前只审查“{label}”。"
            "必须承接 user_answer 里刚提供的具体事实继续追问，不得重复 history 中已经问过的问题，不得回到已切换的维度。"
        )
    if actual_rounds >= settings.MAX_EFFECTIVE_ROUNDS:
        directive += "这是最后一轮有效回答，本轮 reply 应用一句话指出最关键的待核实点并结束面试，不得再提出需要用户回答的新问题。"
    static_prompt = build_static_chat_prompt(current["role"], current["difficulty"])
    dynamic_context = build_dynamic_chat_context(
        sanitized_project_text=current["sanitized_project_text"] or "",
        backend_state=prompt_state.model_dump(mode="json"),
        conversation_history=history,
        latest_user_message=payload.answer,
        backend_directive=directive,
    )

    async def generate() -> AsyncIterator[str]:
        parser = StreamTagParser()
        yield _meta(payload.session_id, previous_state)
        try:
            async for item_type, item in llm_client.stream(
                messages=[
                    {"role": "system", "content": static_prompt},
                    {"role": "user", "content": dynamic_context},
                ],
                temperature=settings.TEMP_CHAT,
            ):
                if item_type == "delta":
                    for text in parser.feed(str(item)):
                        yield _delta(text)
                else:
                    usage = item
                    assert isinstance(usage, LLMUsage)
                    await add_session_usage(
                        db,
                        payload.session_id,
                        tokens=usage.total_tokens,
                        cost_cny=usage.cost_cny,
                    )

            reply, raw_model_state = parser.finalize()
            model_state = SessionState.model_validate(decode_json_object(raw_model_state))
            final_state = merge_chat_state(
                previous_state,
                model_state,
                role=current["role"],
                actual_rounds=actual_rounds,
                request_count=request_count,
                backend_contradiction=backend_contradiction,
            )
            latest = await get_session(db, payload.session_id)
            if (
                not final_state.should_stop
                and latest is not None
                and latest["estimated_cost_cny"] >= settings.MAX_COST_PER_SESSION_CNY
            ):
                final_state.should_stop = True
                final_state.stop_reason = "cost_limit"
            for item in reversed(qa):
                if item.get("client_message_id") == payload.client_message_id:
                    item["follow_up"] = reply
                    item["effective"] = True
                    item["kind"] = "normal"
                    break
            done_data = {
                "reply": reply,
                "state": final_state.model_dump(mode="json"),
                "should_stop": final_state.should_stop,
                "stop_reason": final_state.stop_reason,
            }
            await update_session(
                db,
                payload.session_id,
                actual_rounds=actual_rounds,
                stumped_streak=0,
                state_json=final_state.model_dump_json(),
                stop_reason=final_state.stop_reason or None,
                has_contradiction=1 if final_state.contradiction_detected else 0,
                sanitized_qa_json=json.dumps(qa, ensure_ascii=False),
                last_question=reply,
                last_request_status="completed",
                last_reply=reply,
                last_response_json=json.dumps(done_data, ensure_ascii=False),
                status="cost_stopped" if final_state.stop_reason == "cost_limit" else "active",
            )
            yield _state_event(final_state)
            yield _done(
                payload.session_id,
                reply,
                final_state,
                final_state.should_stop,
                final_state.stop_reason,
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                update_session(db, payload.session_id, last_request_status="failed")
            )
            raise
        except Exception as exc:
            code, message, retryable = _stream_exception(exc)
            await update_session(
                db,
                payload.session_id,
                last_request_status="failed",
                last_response_json=None,
            )
            yield _error(code, message, retryable)

    return _stream_response(generate())


def _normalized_evidence(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _contradiction_alert(project_text: str, qa: list[dict[str, Any]]) -> str:
    """降级时仅拼接已存在的矛盾证据，不生成新的事实或数字。"""
    for item in qa:
        answer = str(item.get("answer", ""))
        if answer and detect_percentage_contradiction(project_text, answer):
            resume_quote = next(
                (line for line in project_text.splitlines() if re.search(r"\d+(?:\.\d+)?\s*[%％]", line)),
                project_text[:200],
            )
            return f"简历原句“{resume_quote}” vs 第 {item.get('round', '')} 轮口述原句“{answer}”，两处百分比口径不一致。"
    return "本场检测到口述与简历存在事实或数据矛盾，请对照简历原文与问答记录复核。"


def _report_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _report_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _report_strings(item)]
    return []


def _validate_report(
    content: str,
    *,
    project_text: str,
    qa: list[dict[str, Any]],
    report_kind: str,
    contradiction_detected: bool,
) -> ReportSchema:
    """校验 Schema、原文引句、废话黑名单、轮次和数字证据。"""
    try:
        report = ReportSchema.model_validate(decode_json_object(content))
    except (ValueError, ValidationError) as exc:
        raise ReportValidationError(str(exc)) from exc
    if report_kind == "static":
        report.qa_highlights = []

    evidence_texts = [project_text]
    if report_kind == "full":
        for item in qa:
            for key in ("question", "answer", "follow_up"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    evidence_texts.append(value)
    normalized_corpus = [_normalized_evidence(text) for text in evidence_texts]
    for flaw in report.core_flaws:
        quote = _normalized_evidence(flaw.original_quote)
        if not quote or not any(quote in text for text in normalized_corpus):
            raise ReportValidationError(
                f"core_flaws.original_quote 无法在简历或对话中逐字锚定：{flaw.original_quote[:100]}"
            )
        if "【待补充：" not in flaw.actionable_rewrite:
            raise ReportValidationError(
                "core_flaws.actionable_rewrite 必须将 specific_gap 中的未知职责、过程或数据写为【待补充：具体内容】，不得直接补写经历"
            )

    output_strings = _report_strings(report.model_dump(mode="json"))
    for phrase in BLACKLISTED_PHRASES:
        if any(phrase in text for text in output_strings):
            raise ReportValidationError(f"命中废话黑名单：{phrase}")

    factual_sources = [project_text]
    if report_kind == "full":
        factual_sources.extend(
            str(item.get("answer", "")) for item in qa if item.get("effective")
        )
    provided_numbers = set(re.findall(r"\d+(?:\.\d+)?", "\n".join(factual_sources)))
    valid_rounds = {
        int(item["round"])
        for item in qa
        if item.get("effective") and isinstance(item.get("round"), int)
    }
    provided_numbers.update(str(number) for number in valid_rounds)
    for text in output_strings:
        without_placeholders = re.sub(r"【待补充：[^】]*】", "", text)
        for number in re.findall(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?", without_placeholders):
            if number not in provided_numbers:
                raise ReportValidationError(f"报告新增证据中不存在的数字：{number}")

    if contradiction_detected:
        report.consistency_alert = _contradiction_alert(project_text, qa)
    for highlight in report.qa_highlights:
        if highlight.round not in valid_rounds:
            raise ReportValidationError(f"qa_highlights.round={highlight.round} 不是有效问答轮次")
    if report_kind == "full":
        highlight_rounds = [highlight.round for highlight in report.qa_highlights]
        if not highlight_rounds or len(highlight_rounds) != len(set(highlight_rounds)):
            raise ReportValidationError("完整报告 qa_highlights 至少包含一条有效轮次评价，且不得重复")
    return report


async def _ensure_report_budget(db: aiosqlite.Connection, session_id: str) -> None:
    row = await get_session(db, session_id)
    if row is not None and row["estimated_cost_cny"] >= settings.MAX_COST_PER_SESSION_CNY:
        raise LLMError(
            "COST_LIMIT_EXCEEDED",
            "本场模型成本已达到上限，无法继续生成报告",
            retryable=False,
            http_status=429,
        )


@router.post("/report", response_model=ReportResponse)
async def generate_report(
    payload: SessionReportRequest,
    visitor_id: str = Depends(get_current_visitor),
    db: aiosqlite.Connection = Depends(get_db),
) -> ReportResponse:
    """P3 带错因重试一次，仍失败时再做一次真实纯文本生成并落库。"""
    row = await _owned_session(db, payload.session_id, visitor_id)
    if row["report_json"]:
        return ReportResponse.model_validate(_json_value(row["report_json"], {}))
    _ensure_llm_configured()
    if row["last_request_status"] == "processing":
        raise HTTPException(status_code=409, detail="当前回答仍在生成，请完成后再生成复盘")

    state = _row_state(row)
    qa = _row_qa(row)
    actual_rounds = int(row["actual_rounds"])
    stop_reason = row["stop_reason"] or payload.end_reason
    report_kind = (
        "static"
        if actual_rounds < 2
        or stop_reason == "stumped_streak"
        or state.stumped_streak >= settings.MAX_STUMPED_STREAK
        else "full"
    )
    project_text = row["sanitized_project_text"] or ""
    contradiction_detected = bool(row["has_contradiction"] or state.contradiction_detected)
    transcript_json = json.dumps(qa if report_kind == "full" else [], ensure_ascii=False)
    base_prompt = build_report_prompt(
        sanitized_project_text=project_text,
        full_qa_transcript=transcript_json,
        report_kind=report_kind,
        contradiction_detected=contradiction_detected,
    )
    correction_reasons: list[str] = []
    report: ReportSchema | None = None
    retrying = AsyncRetrying(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(ReportValidationError),
        reraise=True,
    )
    try:
        async for attempt in retrying:
            with attempt:
                correction = correction_reasons[-1] if correction_reasons else ""
                prompt = build_report_prompt(
                    sanitized_project_text=project_text,
                    full_qa_transcript=transcript_json,
                    report_kind=report_kind,
                    contradiction_detected=contradiction_detected,
                    correction_reason=correction,
                )
                try:
                    await _ensure_report_budget(db, payload.session_id)
                    content, usage = await llm_client.complete(
                        messages=[{"role": "user", "content": prompt}],
                        temperature=settings.TEMP_REPORT,
                        json_mode=True,
                        max_tokens=5000,
                    )
                    await add_session_usage(
                        db,
                        payload.session_id,
                        tokens=usage.total_tokens,
                        cost_cny=usage.cost_cny,
                    )
                    report = _validate_report(
                        content,
                        project_text=project_text,
                        qa=qa,
                        report_kind=report_kind,
                        contradiction_detected=contradiction_detected,
                    )
                except ReportValidationError as exc:
                    correction_reasons.append(str(exc))
                    raise
                except (ValueError, ValidationError) as exc:
                    wrapped = ReportValidationError(str(exc))
                    correction_reasons.append(str(exc))
                    raise wrapped from exc
    except ReportValidationError:
        report = None
    except LLMError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message) from exc

    generated_at = datetime.now(timezone.utc).isoformat()
    if report is not None:
        response = ReportResponse(
            session_id=payload.session_id,
            report_kind=report_kind,
            degraded=False,
            consistency_alert=report.consistency_alert,
            core_flaws=report.core_flaws,
            qa_highlights=report.qa_highlights,
            next_killer_questions=report.next_killer_questions,
            raw_text="",
            actual_rounds=actual_rounds,
            stop_reason=stop_reason,
            generated_at=generated_at,
        )
    else:
        failure_reason = correction_reasons[-1] if correction_reasons else "未知结构校验错误"
        try:
            await _ensure_report_budget(db, payload.session_id)
            raw_text, usage = await llm_client.complete(
                messages=[{
                    "role": "user",
                    "content": build_degraded_report_prompt(base_prompt, failure_reason),
                }],
                temperature=settings.TEMP_REPORT,
                json_mode=False,
                max_tokens=5000,
            )
            await add_session_usage(
                db,
                payload.session_id,
                tokens=usage.total_tokens,
                cost_cny=usage.cost_cny,
            )
        except LLMError as exc:
            raise HTTPException(status_code=exc.http_status, detail=exc.message) from exc
        response = ReportResponse(
            session_id=payload.session_id,
            report_kind=report_kind,
            degraded=True,
            consistency_alert=_contradiction_alert(project_text, qa) if contradiction_detected else "",
            core_flaws=[],
            qa_highlights=[],
            next_killer_questions=[],
            raw_text=raw_text.strip(),
            actual_rounds=actual_rounds,
            stop_reason=stop_reason,
            generated_at=generated_at,
        )

    response_json = response.model_dump_json()
    cursor = await db.execute(
        """
        UPDATE sessions
        SET report_json = ?, status = 'completed', stop_reason = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE session_id = ? AND report_json IS NULL
        """,
        (response_json, stop_reason, payload.session_id),
    )
    await db.commit()
    if cursor.rowcount == 0:
        latest = await get_session(db, payload.session_id)
        if latest is not None and latest["report_json"]:
            return ReportResponse.model_validate(_json_value(latest["report_json"], {}))
    await insert_event(
        db,
        visitor_id,
        "finish_session",
        session_id=payload.session_id,
        payload={
            "report_kind": report_kind,
            "degraded": response.degraded,
            "actual_rounds": actual_rounds,
        },
    )
    return response


@router.get("/{session_id}", response_model=SessionSnapshot)
async def restore_session(
    session_id: str,
    visitor_id: str = Depends(get_current_visitor),
    db: aiosqlite.Connection = Depends(get_db),
) -> SessionSnapshot:
    """返回数据库真源，供前端刷新后恢复完整会话。"""
    row = await _owned_session(db, session_id, visitor_id)
    project = ProjectCard.model_validate(_json_value(row["project_json"], {}))
    report = _json_value(row["report_json"], None) if row["report_json"] else None
    return SessionSnapshot(
        session_id=session_id,
        role=row["role"],
        difficulty=row["difficulty"],
        state=_row_state(row),
        qa=_row_qa(row),
        report=report if isinstance(report, dict) else None,
        project=project,
        status=row["status"],
    )
