"""FastAPI 入口、启动初始化、跨域与前端静态托管。"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .db import init_db
from .routers import auth, events, resume, session


@asynccontextmanager
async def lifespan(_: FastAPI):
    """服务启动时建立 SQLite 双表与 WAL 并发模式。"""
    await init_db()
    yield


app = FastAPI(
    title="简历项目深挖助手 API",
    version="1.3.0",
    lifespan=lifespan,
)

origins = settings.cors_origin_list
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.include_router(auth.router)
app.include_router(resume.router)
app.include_router(session.router)
app.include_router(events.router)


@app.get("/api/health")
async def health() -> dict[str, str | bool]:
    """健康检查不暴露密钥，只说明真实模型是否已完整配置。"""
    return {
        "status": "ok",
        "llm_configured": settings.llm_configured,
        "model": settings.LLM_MODEL,
    }


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    """统一参数错误响应，保留字段定位信息供前端展示。"""
    return JSONResponse(
        status_code=422,
        content={
            "detail": "请求参数不符合要求，请检查后重试",
            "errors": jsonable_encoder(exc.errors()),
        },
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    """动态与静态 404 等异常均返回明确中文，不留下空白页面。"""
    detail = exc.detail
    if exc.status_code == 404 and detail == "Not Found":
        detail = "页面或接口不存在"
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=exc.headers,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_: Request, __: Exception) -> JSONResponse:
    """未预期异常不暴露堆栈、配置或密钥。"""
    return JSONResponse(status_code=500, content={"detail": "服务器内部错误，请稍后重试"})


FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
else:
    @app.get("/")
    async def frontend_missing() -> dict[str, str]:
        return {
            "status": "ok",
            "message": "后端 API 运行正常；frontend 静态目录不存在，页面暂未托管",
        }
