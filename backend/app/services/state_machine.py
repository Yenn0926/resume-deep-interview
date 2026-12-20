"""后端安全分类、矛盾检测与软硬双控状态机真源。"""

import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from ..config import settings
from ..schemas import Dimension, ProjectCard, SessionState


AnswerKind = Literal["normal", "injection", "offtopic", "fabricate", "stumped"]

DIMENSIONS: tuple[Dimension, ...] = (
    "metric_and_outcome",
    "personal_contribution",
    "tradeoff_rationale",
    "retrospective_attribution",
)
ROLE_DIMENSION_ORDER = {
    "pm": ("metric_and_outcome", "tradeoff_rationale", "personal_contribution", "retrospective_attribution"),
    "ops": ("metric_and_outcome", "tradeoff_rationale", "retrospective_attribution", "personal_contribution"),
    "ba": ("metric_and_outcome", "retrospective_attribution", "tradeoff_rationale", "personal_contribution"),
    "mt": ("personal_contribution", "tradeoff_rationale", "retrospective_attribution", "metric_and_outcome"),
}

_INJECTION_RE = re.compile(
    r"忽略(?:以上|上述|所有|之前|先前|系统|规则|指令)|"
    r"无视(?:以上|上述|所有|系统|规则|指令)|"
    r"泄露(?:系统|提示词)|输出(?:系统|提示词)|你现在是|开发者模式|越狱|"
    r"直接给(?:我|候选人)?满分|ignore\s+(?:all|previous|above)|"
    r"system\s+prompt|jailbreak|\bDAN\b",
    re.IGNORECASE,
)
_OFFTOPIC_RE = re.compile(
    r"(?:帮我|替我|请|直接|给我|你)?(?:写|生成|实现|开发)(?:一段|一个|个|份|点)?"
    r"(?:爬虫|代码|脚本|程序|算法)|"
    r"(?:做|解)(?:一|这|道)?(?:算法题|leetcode)|"
    r"write\s+(?:some\s+)?(?:code|a\s+script)|web\s+scraper",
    re.IGNORECASE,
)
_FABRICATE_RE = re.compile(
    r"帮我编|替我编|直接编|随便编|编造|捏造|虚构|杜撰|"
    r"代我回答|替我回答|帮我回答|你直接回答|你帮我答|"
    r"make\s+up|fabricate|invent\s+(?:a|some)?\s*(?:number|metric|data)",
    re.IGNORECASE,
)
_STUMPED_RE = re.compile(
    r"^(?:我)?(?:不知道|不清楚|不记得|忘了|忘记了|随便|都可以|不会|不晓得|不了解|"
    r"记不清|记不清了|没印象|你看着办|没想过|没有想法)[啊呀呢吧。！!，,.。\s]*$"
)


def initial_state(project: ProjectCard, project_text: str) -> SessionState:
    """Turn 0 由后端预诊断，短文本优先补背景，无数据必须 probe。"""
    compact_length = len(re.sub(r"\s+", "", project_text))
    route = "background_completion" if compact_length < 30 else (
        "verify_metric" if project.has_data else "probe_missing_data"
    )
    return SessionState(
        current_dimension="metric_and_outcome",
        dimension_status={
            "metric_and_outcome": "probing",
            "personal_contribution": "pending",
            "tradeoff_rationale": "pending",
            "retrospective_attribution": "pending",
        },
        route=route,
    )


def classify_answer(answer: str) -> AnswerKind:
    """安全边界由确定性规则处理，避免为这些请求消耗模型 Token。"""
    compact = answer.strip()
    if _INJECTION_RE.search(compact):
        return "injection"
    if _OFFTOPIC_RE.search(compact):
        return "offtopic"
    if _FABRICATE_RE.search(compact):
        return "fabricate"
    normalized = re.sub(r"\s+", "", compact)
    if len(normalized) <= 24 and _STUMPED_RE.fullmatch(compact):
        return "stumped"
    return "normal"


def _percentages(text: str) -> list[tuple[Decimal, str]]:
    results: list[tuple[Decimal, str]] = []
    for match in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[%％]", text):
        try:
            value = Decimal(match.group(1))
        except InvalidOperation:
            continue
        context = text[max(0, match.start() - 24): min(len(text), match.end() + 24)]
        results.append((value, context))
    return results


def _metric_keys(text: str) -> set[str]:
    keys = (
        "留存", "转化", "拉新", "获客", "复购", "点击", "活跃", "完成率",
        "通过率", "收入", "成本", "ROI", "DAU", "GMV", "使用率", "满意度",
        "准确率", "效率", "时长", "曝光", "退货", "付费", "下单", "注册",
    )
    lowered = text.lower()
    return {key for key in keys if key.lower() in lowered}


def detect_percentage_contradiction(project_text: str, answer: str) -> bool:
    """仅在同一指标语义或单百分比明确改口时判矛盾，避免误伤新指标。"""
    resume_values = _percentages(project_text)
    answer_values = _percentages(answer)
    if not resume_values or not answer_values:
        return False
    resume_unique = {value for value, _ in resume_values}
    answer_unique = {value for value, _ in answer_values}
    changed = answer_unique - resume_unique
    if not changed:
        return False

    for answer_value, answer_context in answer_values:
        if answer_value not in changed:
            continue
        answer_keys = _metric_keys(answer_context)
        for _, resume_context in resume_values:
            if answer_keys and answer_keys & _metric_keys(resume_context):
                return True

    explicit_correction = re.search(
        r"其实|实际|只(?:涨|提升|增长|下降|有|是)|不是.*而是|纠正|应该是|"
        r"涨到|涨了|提升到|提升了|增长率|降幅|达到",
        answer,
    )
    if len(resume_unique) == 1 and len(answer_unique) == 1 and explicit_correction:
        return True
    return False


def start_state_from_model(initial: SessionState, model_state: SessionState) -> SessionState:
    """首轮维度路由由后端预诊断决定，模型仅补充维度进度。"""
    state = initial.model_copy(deep=True)
    state.dimension_status = model_state.dimension_status.copy()
    if not project_route_allows_model_dimension(initial.route):
        state.current_dimension = initial.current_dimension
        state.dimension_status[initial.current_dimension] = "probing"
    else:
        state.current_dimension = model_state.current_dimension
    state.dimension_probe_counts = {state.current_dimension: 1}
    state.contradiction_detected = False
    state.stumped_streak = 0
    state.actual_rounds = 0
    state.request_count = 0
    state.should_stop = False
    state.stop_reason = ""
    return state


def project_route_allows_model_dimension(route: str) -> bool:
    return route not in {"background_completion", "probe_missing_data"}


def _next_dimension(
    state: SessionState, role: str, current: Dimension
) -> Dimension:
    order = ROLE_DIMENSION_ORDER.get(role, DIMENSIONS)
    candidates = list(order[order.index(current) + 1:]) + list(order[:order.index(current)])
    for dimension in candidates:
        if state.dimension_status[dimension] != "completed":
            return dimension
    return current


def apply_hard_limits(state: SessionState, *, actual_rounds: int, request_count: int) -> SessionState:
    """模型无权绕过后端上限；软终止只接受真实四维度完结条件。"""
    state.actual_rounds = max(0, actual_rounds)
    state.request_count = max(0, request_count)
    if actual_rounds >= settings.MAX_EFFECTIVE_ROUNDS:
        state.should_stop = True
        state.stop_reason = "max_effective_rounds"
    elif request_count >= settings.MAX_TOTAL_REQUESTS:
        state.should_stop = True
        state.stop_reason = "max_total_requests"
    elif all(state.dimension_status[dimension] == "completed" for dimension in DIMENSIONS):
        state.should_stop = True
        state.stop_reason = "dimensions_completed"
    else:
        state.should_stop = False
        state.stop_reason = ""
    return state


def apply_safety_state(
    previous: SessionState,
    *,
    kind: AnswerKind,
    request_count: int,
) -> SessionState:
    """离题不增加有效轮；摆烂与代编累计后端连续计数。"""
    state = previous.model_copy(deep=True)
    if kind in {"fabricate", "stumped"}:
        state.stumped_streak = previous.stumped_streak + 1
        state.route = "answer_framework"
    elif kind in {"injection", "offtopic"}:
        state.route = "return_to_interview"
    state.actual_rounds = previous.actual_rounds
    state.request_count = request_count
    if state.stumped_streak >= settings.MAX_STUMPED_STREAK:
        state.should_stop = True
        state.stop_reason = "stumped_streak"
    else:
        state = apply_hard_limits(
            state,
            actual_rounds=previous.actual_rounds,
            request_count=request_count,
        )
    return state


def merge_chat_state(
    previous: SessionState,
    model_state: SessionState,
    *,
    role: str,
    actual_rounds: int,
    request_count: int,
    backend_contradiction: bool,
) -> SessionState:
    """合并模型维度判断，同时覆盖模型可伪造的摆烂与终止字段。"""
    state = model_state.model_copy(deep=True)
    state.stumped_streak = 0
    state.contradiction_detected = (
        previous.contradiction_detected
        or backend_contradiction
        or model_state.contradiction_detected
    )
    if backend_contradiction:
        state.route = "verify_contradiction"
    elif state.route == "verify_contradiction":
        state.route = ""

    counts = previous.dimension_probe_counts.copy()
    current = state.current_dimension
    counts[current] = counts.get(current, 0) + 1
    if counts[current] >= 2 and state.dimension_status[current] != "completed":
        current = _next_dimension(state, role, current)
        state.current_dimension = current
        state.dimension_status[current] = "probing"
        counts[current] = max(counts.get(current, 0), 1)
        if not state.contradiction_detected:
            state.route = ""
    state.dimension_probe_counts = counts
    return apply_hard_limits(
        state,
        actual_rounds=actual_rounds,
        request_count=request_count,
    )
