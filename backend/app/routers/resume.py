"""简历 Base64 内存解析与真实 P1 模型切块接口。"""

import asyncio
import base64
import binascii
import re

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from ..config import settings
from ..db import get_db, insert_event
from ..prompts.parse_prompt import build_parse_prompt
from ..schemas import ParseResponse, ProjectCard, ResumeParseRequest
from ..services.llm_client import LLMError, decode_json_object, llm_client
from ..services.parser import (
    ResumeTextError,
    detect_indirect_injection,
    extract_upload_text,
    sanitize_text,
    validate_cards,
    validate_experience_coverage,
)
from .auth import get_current_visitor


router = APIRouter(prefix="/api/resume", tags=["简历"])


def _llm_http_error(exc: LLMError) -> HTTPException:
    return HTTPException(status_code=exc.http_status, detail=exc.message)


@router.post("/parse", response_model=ParseResponse)
async def parse_resume(
    payload: ResumeParseRequest,
    visitor_id: str = Depends(get_current_visitor),
    db: aiosqlite.Connection = Depends(get_db),
) -> ParseResponse:
    """文件只在内存解析，模型失败时返回真实错误而非规则卡片。"""
    if not settings.llm_configured:
        raise HTTPException(status_code=503, detail="服务端未配置真实模型，无法解析简历")

    if payload.source == "paste":
        raw_text = payload.text or ""
    else:
        try:
            file_data = base64.b64decode(payload.content_base64 or "", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=422, detail="content_base64 不是合法的 Base64 文件内容") from exc
        max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
        if len(file_data) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"文件超过 {settings.MAX_UPLOAD_MB}MB 上限，请压缩后重试或手动粘贴",
            )
        try:
            raw_text = await asyncio.to_thread(
                extract_upload_text, payload.filename or "", file_data
            )
        except ResumeTextError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    sanitized_text = sanitize_text(raw_text)
    effective_length = len(re.sub(r"\s+", "", sanitized_text))
    if payload.source == "upload" and effective_length < 20:
        raise HTTPException(
            status_code=422,
            detail="可提取文本不足 20 字，文件可能是扫描件或存在乱码；请改用手动粘贴完整简历文本",
        )
    if payload.source == "paste" and effective_length == 0:
        raise HTTPException(status_code=422, detail="请粘贴真实的项目经历后再解析")

    injection_detected = detect_indirect_injection(sanitized_text)
    if injection_detected:
        await insert_event(
            db,
            visitor_id,
            "security_audit",
            payload={
                "category": "indirect_prompt_injection",
                "source": payload.source,
                "action": "keep_as_untrusted_data",
            },
        )

    expected_sections = len(re.findall(r"项目经历|实习经历|工作经历|校园经历|实践经历|科研经历", sanitized_text))
    total_tokens = 0
    total_cost = 0.0
    correction_reason = ""
    cards: list[ProjectCard] = []
    for _ in range(2):
        try:
            prompt = build_parse_prompt(sanitized_text)
            if correction_reason:
                prompt += (
                    "\n<correction>\n上一次结果未通过后端校验："
                    f"{correction_reason}\n请重新读取完整简历，补齐遗漏章节，只输出修正后的完整 JSON。\n</correction>"
                )
            content, usage = await llm_client.complete(
                messages=[{"role": "user", "content": prompt}],
                temperature=settings.TEMP_PARSE,
                json_mode=True,
                max_tokens=6000,
            )
            total_tokens += usage.total_tokens
            total_cost += usage.cost_cny
            decoded = decode_json_object(content)
            raw_cards = decoded.get("cards")
            if not isinstance(raw_cards, list):
                raise ValueError("模型 JSON 缺少 cards 数组")
            cards = [ProjectCard.model_validate(item) for item in raw_cards]
            cards = validate_cards(cards, sanitized_text)
            validate_experience_coverage(cards, sanitized_text)
            if len(cards) < expected_sections:
                raise ValueError(
                    f"原文包含 {expected_sections} 个白名单经历章节，结果仅有 {len(cards)} 张卡片，存在漏切"
                )
            break
        except LLMError as exc:
            raise _llm_http_error(exc) from exc
        except (ValueError, ValidationError) as exc:
            correction_reason = str(exc)
    else:
        raise HTTPException(
            status_code=502,
            detail=f"真实模型切块结果两次未通过结构校验：{correction_reason[:800]}",
        )

    if not cards:
        raise HTTPException(
            status_code=422,
            detail="真实模型未从白名单经历章节识别到可演练卡片，请检查文本或手动整理项目经历",
        )

    event_name = "manual_paste" if payload.source == "paste" else "upload_resume"
    await insert_event(
        db,
        visitor_id,
        event_name,
        payload={
            "card_count": len(cards),
            "injection_detected": injection_detected,
            "total_tokens": total_tokens,
            "estimated_cost_cny": total_cost,
        },
    )
    return ParseResponse(
        cards=cards,
        sanitized_text=sanitized_text,
        injection_detected=injection_detected,
    )
