"""OpenAI 兼容协议的真实异步模型调用、超时与用量计费。"""

import json
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from ..config import settings


class LLMError(RuntimeError):
    """可直接映射为 HTTP 或 SSE 的模型调用错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool,
        http_status: int = 502,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.http_status = http_status


@dataclass(frozen=True)
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def cost_cny(self) -> float:
        return (
            self.input_tokens * settings.LLM_INPUT_PRICE_PER_MILLION
            + self.output_tokens * settings.LLM_OUTPUT_PRICE_PER_MILLION
        ) / 1_000_000


class LLMClient:
    """统一封装非流式与流式调用，不提供任何本地模拟结果。"""

    def __init__(self) -> None:
        self._client: AsyncOpenAI | None = None
        if settings.llm_configured:
            timeout = float(settings.LLM_TIMEOUT_SEC)
            self._client = AsyncOpenAI(
                api_key=settings.LLM_API_KEY,
                base_url=settings.LLM_BASE_URL,
                timeout=timeout,
                max_retries=0,
            )

    def ensure_configured(self) -> None:
        if self._client is None:
            raise LLMError(
                "LLM_NOT_CONFIGURED",
                "服务端未配置 LLM_API_KEY、LLM_BASE_URL 或 LLM_MODEL，无法调用真实模型",
                retryable=False,
                http_status=503,
            )

    @staticmethod
    def _usage(raw_usage: Any) -> LLMUsage:
        if raw_usage is None:
            return LLMUsage()
        return LLMUsage(
            input_tokens=int(getattr(raw_usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(raw_usage, "completion_tokens", 0) or 0),
        )

    @staticmethod
    def _translate_error(exc: Exception) -> LLMError:
        if isinstance(exc, (APITimeoutError, httpx.TimeoutException)):
            return LLMError(
                "LLM_TIMEOUT",
                f"真实模型在 {settings.LLM_TIMEOUT_SEC} 秒内未响应，请重试本轮",
                retryable=True,
                http_status=504,
            )
        if isinstance(exc, (APIConnectionError, httpx.ConnectError)):
            return LLMError(
                "LLM_CONNECTION_ERROR",
                "无法连接真实模型服务，请检查网络后重试",
                retryable=True,
                http_status=502,
            )
        if isinstance(exc, APIStatusError):
            return LLMError(
                "LLM_API_ERROR",
                f"真实模型服务返回 HTTP {exc.status_code}：{str(exc)[:500]}",
                retryable=exc.status_code >= 500 or exc.status_code == 429,
                http_status=502,
            )
        return LLMError(
            "LLM_REQUEST_ERROR",
            f"真实模型调用失败：{str(exc)[:500]}",
            retryable=True,
            http_status=502,
        )

    async def complete(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float,
        json_mode: bool,
        max_tokens: int,
    ) -> tuple[str, LLMUsage]:
        """发起真实非流式请求，JSON Mode 只约束格式不提供内容。"""
        self.ensure_configured()
        assert self._client is not None
        kwargs: dict[str, Any] = {
            "model": settings.LLM_MODEL,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            response = await self._client.chat.completions.create(**kwargs)
            if not response.choices:
                raise LLMError(
                    "LLM_EMPTY_RESPONSE",
                    "真实模型未返回任何候选内容",
                    retryable=True,
                )
            content = response.choices[0].message.content
            if not content:
                raise LLMError(
                    "LLM_EMPTY_RESPONSE",
                    "真实模型返回了空内容",
                    retryable=True,
                )
            return content, self._usage(response.usage)
        except LLMError:
            raise
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def stream(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int = 1200,
    ) -> AsyncIterator[tuple[str, str | LLMUsage]]:
        """流式返回正文片段，并在结束时返回厂商真实 usage。"""
        self.ensure_configured()
        assert self._client is not None
        usage = LLMUsage()
        try:
            response = await self._client.chat.completions.create(
                model=settings.LLM_MODEL,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
            )
            async for chunk in response:
                if chunk.usage is not None:
                    usage = self._usage(chunk.usage)
                if not chunk.choices:
                    continue
                content = chunk.choices[0].delta.content
                if content:
                    yield "delta", content
            yield "usage", usage
        except LLMError:
            raise
        except Exception as exc:
            raise self._translate_error(exc) from exc


def decode_json_object(content: str) -> dict[str, Any]:
    """解析模型 JSON；仅容忍 Markdown 代码围栏，不修复或编造字段。"""
    stripped = content.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].strip().lower() in {"```json", "```"}:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型输出不是合法 JSON：{exc.msg}（位置 {exc.pos}）") from exc
    if not isinstance(value, dict):
        raise ValueError("模型 JSON 顶层必须是对象")
    return value


llm_client = LLMClient()
