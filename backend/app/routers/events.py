"""八类漏斗事件、安全审计与满意度反馈接口。"""

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException

from ..db import get_db, get_session, insert_event, update_session
from ..schemas import EventRequest
from .auth import get_current_visitor


router = APIRouter(prefix="/api/events", tags=["埋点"])
ALLOWED_RATINGS = {"很有收获", "问得一般", "有槽要吐"}


@router.post("")
async def record_event(
    payload: EventRequest,
    visitor_id: str = Depends(get_current_visitor),
    db: aiosqlite.Connection = Depends(get_db),
) -> dict[str, bool]:
    """校验事件类型和会话归属，反馈同步写入 sessions。"""
    session = None
    if payload.session_id:
        session = await get_session(db, payload.session_id)
        if session is None or session["visitor_id"] != visitor_id:
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")

    feedback: dict[str, str | None] = {}
    if payload.event_name == "submit_feedback":
        if session is None:
            raise HTTPException(status_code=422, detail="submit_feedback 必须提供有效 session_id")
        rating = payload.payload.get("rating")
        comment = payload.payload.get("comment")
        if not isinstance(rating, str) or rating not in ALLOWED_RATINGS:
            raise HTTPException(status_code=422, detail="rating 必须为很有收获、问得一般或有槽要吐")
        if comment is not None and (not isinstance(comment, str) or len(comment) > 1000):
            raise HTTPException(status_code=422, detail="comment 必须为不超过 1000 字的字符串")
        feedback = {
            "feedback_rating": rating,
            "feedback_comment": comment,
            "bad_case_tag": "feedback_negative" if rating == "有槽要吐" else None,
        }

    await insert_event(
        db,
        visitor_id,
        payload.event_name,
        session_id=payload.session_id,
        payload=payload.payload,
    )
    if feedback:
        await update_session(db, payload.session_id or "", **feedback)
    return {"ok": True}
