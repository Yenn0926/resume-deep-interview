"""前后端 API 与模型结构化输出的 Pydantic 模型。"""

from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


Role = Literal["pm", "ops", "ba", "mt"]
Difficulty = Literal["coach", "pressure"]
Dimension = Literal[
    "metric_and_outcome",
    "personal_contribution",
    "tradeoff_rationale",
    "retrospective_attribution",
]


class AuthVerifyRequest(BaseModel):
    passcode: str = Field(min_length=1, max_length=256)
    visitor_id: str = Field(min_length=1, max_length=128)


class AuthVerifyResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    visitor_id: str


class ResumeParseRequest(BaseModel):
    text: str | None = Field(default=None, max_length=2_000_000)
    filename: str | None = Field(default=None, max_length=255)
    content_base64: str | None = Field(default=None, max_length=15_000_000)
    source: Literal["paste", "upload"]

    @model_validator(mode="after")
    def validate_input_shape(self) -> "ResumeParseRequest":
        """确保粘贴与上传两种输入严格二选一。"""
        if self.source == "paste":
            if self.text is None or self.filename is not None or self.content_base64 is not None:
                raise ValueError("粘贴模式只能提供 text")
        else:
            if self.text is not None or not self.filename or not self.content_base64:
                raise ValueError("上传模式必须提供 filename 和 content_base64，且不能提供 text")
        return self


class ProjectCard(BaseModel):
    """模型切块及人工确认后的单段经历。"""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(default_factory=lambda: uuid4().hex, min_length=1, max_length=64)
    title: str = ""
    start_time: str = ""
    end_time: str = ""
    description: str = ""
    has_data: bool = False
    source_text: str = ""
    confidence: float = Field(default=0.0, ge=0, le=1)
    warnings: list[str] = Field(default_factory=list)


class ParseResponse(BaseModel):
    cards: list[ProjectCard]
    sanitized_text: str
    injection_detected: bool


class SessionState(BaseModel):
    """后端状态机的可序列化状态，模型不能控制硬终止字段。"""

    model_config = ConfigDict(extra="ignore")

    current_dimension: Dimension = "metric_and_outcome"
    dimension_status: dict[Dimension, Literal["pending", "probing", "completed"]] = Field(
        default_factory=lambda: {
            "metric_and_outcome": "pending",
            "personal_contribution": "pending",
            "tradeoff_rationale": "pending",
            "retrospective_attribution": "pending",
        }
    )
    contradiction_detected: bool = False
    stumped_streak: int = Field(default=0, ge=0)
    actual_rounds: int = Field(default=0, ge=0)
    request_count: int = Field(default=0, ge=0)
    should_stop: bool = False
    stop_reason: str = ""
    route: str = ""
    dimension_probe_counts: dict[str, int] = Field(default_factory=dict)


class SessionStartRequest(BaseModel):
    project: ProjectCard
    role: Role
    difficulty: Difficulty
    confirmed: bool = False


class SessionChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    answer: str = Field(min_length=1, max_length=10_000)
    client_message_id: str = Field(min_length=1, max_length=128)


class SessionReportRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    end_reason: str = Field(default="manual", max_length=128)


class CoreFlaw(BaseModel):
    model_config = ConfigDict(extra="ignore")

    original_quote: str = Field(min_length=1)
    flaw_category: Literal[
        "指标口径缺失",
        "成果数据空白",
        "个人归因模糊",
        "缺乏方案权衡",
        "因果归因断层",
    ]
    specific_gap: str = Field(min_length=1)
    actionable_rewrite: str = Field(min_length=1)


class QAHighlight(BaseModel):
    model_config = ConfigDict(extra="ignore")

    round: int = Field(ge=1)
    tag: Literal["加分项", "踩坑点"]
    reason: str = Field(min_length=1)


class ReportSchema(BaseModel):
    """P3 结构化输出的严格约束。"""

    model_config = ConfigDict(extra="ignore")

    consistency_alert: str = ""
    core_flaws: list[CoreFlaw] = Field(default_factory=list, min_length=1, max_length=3)
    qa_highlights: list[QAHighlight] = Field(default_factory=list)
    next_killer_questions: list[str] = Field(min_length=2, max_length=2)


class ReportResponse(BaseModel):
    session_id: str
    report_kind: Literal["static", "full"]
    degraded: bool
    consistency_alert: str
    core_flaws: list[CoreFlaw]
    qa_highlights: list[QAHighlight]
    next_killer_questions: list[str]
    raw_text: str
    actual_rounds: int
    stop_reason: str
    generated_at: str


class EventRequest(BaseModel):
    event_name: Literal[
        "verify_pass",
        "upload_resume",
        "manual_paste",
        "click_gray_role",
        "start_session",
        "finish_session",
        "click_copy_rewrite",
        "submit_feedback",
        "security_audit",
    ]
    session_id: str | None = Field(default=None, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


class SessionSnapshot(BaseModel):
    session_id: str
    role: Role
    difficulty: Difficulty
    state: SessionState
    qa: list[dict[str, Any]]
    report: dict[str, Any] | None
    project: ProjectCard
    status: str
