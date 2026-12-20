"""访问口令校验、JWT 签发与 Bearer 鉴权。"""

import hmac
from datetime import datetime, timedelta, timezone

import aiosqlite
import jwt
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..config import settings
from ..db import get_db, insert_event
from ..schemas import AuthVerifyRequest, AuthVerifyResponse


router = APIRouter(prefix="/api/auth", tags=["认证"])
bearer = HTTPBearer(auto_error=False)
TOKEN_TTL_SECONDS = 12 * 60 * 60


@router.post("/verify", response_model=AuthVerifyResponse)
async def verify_passcode(
    payload: AuthVerifyRequest,
    db: aiosqlite.Connection = Depends(get_db),
) -> AuthVerifyResponse:
    """口令使用常量时间比较，成功后写入 verify_pass 并签发 12 小时 JWT。"""
    if not settings.JWT_SECRET:
        raise HTTPException(status_code=503, detail="服务端未配置 JWT_SECRET，暂时无法签发访问令牌")
    if not hmac.compare_digest(
        payload.passcode.encode("utf-8"), settings.PASSCODE.encode("utf-8")
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="访问口令错误")

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=TOKEN_TTL_SECONDS)
    token = jwt.encode(
        {
            "sub": payload.visitor_id,
            "iat": now,
            "exp": expires_at,
            "type": "access",
        },
        settings.JWT_SECRET,
        algorithm="HS256",
    )
    await insert_event(db, payload.visitor_id, "verify_pass")
    return AuthVerifyResponse(
        access_token=token,
        expires_in=TOKEN_TTL_SECONDS,
        visitor_id=payload.visitor_id,
    )


async def get_current_visitor(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> str:
    """验证签名、有效期与令牌用途，返回匿名访客标识。"""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少 Bearer 访问令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not settings.JWT_SECRET:
        raise HTTPException(status_code=503, detail="服务端未配置 JWT_SECRET，无法验证访问令牌")
    try:
        claims = jwt.decode(
            credentials.credentials,
            settings.JWT_SECRET,
            algorithms=["HS256"],
            options={"require": ["sub", "exp", "iat"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="访问令牌已过期，请重新验证口令",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="访问令牌无效，请重新验证口令",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    if claims.get("type") != "access" or not isinstance(claims.get("sub"), str):
        raise HTTPException(status_code=401, detail="访问令牌用途或访客标识无效")
    return claims["sub"]
