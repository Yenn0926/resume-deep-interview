"""应用配置与环境变量读取。"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    """从 backend/.env 或进程环境读取配置。"""

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    PASSCODE: str = "INTERVIEW2026"
    RATE_LIMIT_PER_HOUR: int = Field(default=10, ge=1)
    MAX_EFFECTIVE_ROUNDS: int = Field(default=6, ge=1)
    MAX_TOTAL_REQUESTS: int = Field(default=12, ge=1)
    MAX_STUMPED_STREAK: int = Field(default=2, ge=1)
    LLM_TIMEOUT_SEC: int = Field(default=15, ge=1)
    TEMP_PARSE: float = Field(default=0.2, ge=0, le=2)
    TEMP_CHAT: float = Field(default=0.6, ge=0, le=2)
    TEMP_REPORT: float = Field(default=0.2, ge=0, le=2)
    MAX_COST_PER_SESSION_CNY: float = Field(default=0.20, gt=0)
    LOW_CONFIDENCE_THRESHOLD: float = Field(default=0.75, ge=0, le=1)
    MAX_UPLOAD_MB: int = Field(default=10, ge=1)

    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://api.deepseek.com/v1"
    LLM_MODEL: str = "deepseek-chat"
    JWT_SECRET: str = ""
    DATABASE_PATH: str = str(BACKEND_DIR / "interview.db")
    CORS_ORIGINS: str = "*"
    LLM_INPUT_PRICE_PER_MILLION: float = Field(default=2.0, ge=0)
    LLM_OUTPUT_PRICE_PER_MILLION: float = Field(default=8.0, ge=0)

    @property
    def database_file(self) -> Path:
        """将相对数据库路径固定到 backend，避免启动目录影响数据位置。"""
        path = Path(self.DATABASE_PATH).expanduser()
        if not path.is_absolute():
            path = BACKEND_DIR / path
        return path.resolve()

    @property
    def cors_origin_list(self) -> list[str]:
        """支持逗号分隔的跨域来源配置。"""
        return [item.strip() for item in self.CORS_ORIGINS.split(",") if item.strip()]

    @property
    def llm_configured(self) -> bool:
        """只有密钥、地址和模型名齐全时才允许发起模型调用。"""
        return bool(
            self.LLM_API_KEY.strip()
            and self.LLM_BASE_URL.strip()
            and self.LLM_MODEL.strip()
        )


@lru_cache
def get_settings() -> Settings:
    """返回进程级只读配置实例。"""
    return Settings()


settings = get_settings()
