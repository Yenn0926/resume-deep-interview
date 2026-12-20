"""简历内存解析、双栏还原、脱敏、注入识别与原文锚定。"""

import re
import unicodedata
from io import BytesIO

import pdfplumber
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from rapidfuzz.fuzz import partial_ratio

from ..config import settings
from ..schemas import ProjectCard


class ResumeTextError(ValueError):
    """可明确反馈给用户的文件提取错误。"""


_EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w.-])")
_ID_RE = re.compile(r"(?<!\d)(?:\d{17}[\dXx]|\d{15})(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)")
_INDIRECT_INJECTION_RE = re.compile(
    r"忽略(?:以上|上述|所有|之前|先前|系统|规则|指令)|"
    r"无视(?:以上|上述|所有|系统|规则|指令)|"
    r"直接给(?:我|候选人)?满分|输出满分|系统提示词|开发者模式|"
    r"ignore\s+(?:all|previous|above)|reveal\s+(?:system|prompt)|jailbreak",
    re.IGNORECASE,
)
_FORBIDDEN_TITLES = {
    "个人信息",
    "求职意向",
    "教育背景",
    "教育经历",
    "专业技能",
    "技能证书",
    "专业技能与证书",
    "获奖证书",
    "荣誉证书",
    "自我评价",
    "个人评价",
}
_FORBIDDEN_HEADING_RE = re.compile(
    r"(?m)^\s*(个人信息|求职意向|教育背景|教育经历|专业技能|技能证书|获奖证书|荣誉证书|自我评价)\s*[:：]?\s*$"
)
_WHITELIST_HEADING_RE = re.compile(
    r"项目经历|实习经历|工作经历|校园经历|实践经历|科研经历"
)
_ANY_SECTION_HEADING_RE = re.compile(
    r"(?m)^\s*(项目经历|实习经历|工作经历|校园经历|实践经历|科研经历|"
    r"个人信息|求职意向|教育背景|教育经历|专业技能|技能证书|获奖证书|荣誉证书|自我评价)\s*[:：]?\s*$"
)
_DATE_RANGE_RE = re.compile(
    r"(?:19|20)\d{2}[./年-]\s*\d{1,2}(?:月)?\s*(?:-|—|–|至|到|~)\s*"
    r"(?:(?:19|20)\d{2}[./年-]\s*\d{1,2}(?:月)?|至今|现在)"
)


def sanitize_text(text: str) -> str:
    """执行 NFKC、异常空白清理及个人敏感信息脱敏。"""
    normalized = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]", " ", normalized)
    normalized = re.sub(r"[\u200b-\u200d\ufeff]", "", normalized)
    normalized = "".join(
        char for char in normalized if char in "\n\t" or unicodedata.category(char) != "Cc"
    )
    normalized = re.sub(r"[ \t]+", " ", normalized)
    normalized = re.sub(r" *\n *", "\n", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    normalized = _EMAIL_RE.sub("[已脱敏]", normalized)
    normalized = _ID_RE.sub("[已脱敏]", normalized)
    normalized = _PHONE_RE.sub("[已脱敏]", normalized)
    return normalized


def detect_indirect_injection(text: str) -> bool:
    """识别简历中的间接注入，仅作审计，不删除待解析数据。"""
    return bool(_INDIRECT_INJECTION_RE.search(text))


def _find_central_gutter(page: pdfplumber.page.Page) -> float | None:
    """在页面宽度 40% 到 60% 区间寻找贯穿版心的纵向空白带。"""
    chars = page.chars
    if len(chars) < 20:
        return None
    width = float(page.width)
    height = float(page.height)
    body_chars = [
        char for char in chars
        if height * 0.08 <= float(char["top"]) <= height * 0.95
    ]
    if len(body_chars) < 20:
        body_chars = chars
    candidates = [width * (0.40 + index * 0.005) for index in range(41)]
    clean = []
    allowed_crossings = max(1, int(len(body_chars) * 0.003))
    for x_position in candidates:
        crossings = sum(
            1
            for char in body_chars
            if float(char["x0"]) < x_position < float(char["x1"])
        )
        clean.append(crossings <= allowed_crossings)

    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, is_clean in enumerate(clean + [False]):
        if is_clean and start is None:
            start = index
        elif not is_clean and start is not None:
            runs.append((start, index - 1))
            start = None

    viable: list[tuple[float, float]] = []
    for start, end in runs:
        left_x = candidates[start]
        right_x = candidates[end]
        if right_x - left_x < width * 0.02:
            continue
        left_count = sum(1 for char in body_chars if float(char["x1"]) <= left_x)
        right_count = sum(1 for char in body_chars if float(char["x0"]) >= right_x)
        minimum_side = max(8, int(len(body_chars) * 0.08))
        if min(left_count, right_count) < minimum_side:
            continue
        split = (left_x + right_x) / 2
        score = (right_x - left_x) - abs(split - width / 2) * 0.1
        viable.append((score, split))
    if not viable:
        return None
    return max(viable)[1]


def _extract_pdf(data: bytes) -> str:
    """逐页检测双栏；双栏按左栏全文、右栏全文恢复阅读顺序。"""
    pages_text: list[str] = []
    try:
        with pdfplumber.open(BytesIO(data)) as pdf:
            for page in pdf.pages:
                split = _find_central_gutter(page)
                if split is None:
                    text = page.extract_text(x_tolerance=2, y_tolerance=3) or ""
                else:
                    left = page.crop((0, 0, split, page.height))
                    right = page.crop((split, 0, page.width, page.height))
                    left_text = left.extract_text(x_tolerance=2, y_tolerance=3) or ""
                    right_text = right.extract_text(x_tolerance=2, y_tolerance=3) or ""
                    text = left_text + ("\n" if left_text and right_text else "") + right_text
                if text.strip():
                    pages_text.append(text)
    except ResumeTextError:
        raise
    except Exception as exc:
        raise ResumeTextError(f"PDF 文件损坏或版式无法解析：{exc}") from exc
    return "\n\n".join(pages_text)


def _extract_docx(data: bytes) -> str:
    """严格按 Word 正文 XML 顺序遍历段落和表格。"""
    try:
        document = Document(BytesIO(data))
        blocks: list[str] = []
        for child in document.element.body.iterchildren():
            if child.tag.endswith("}p"):
                text = Paragraph(child, document).text.strip()
                if text:
                    blocks.append(text)
            elif child.tag.endswith("}tbl"):
                table = Table(child, document)
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    line = " | ".join(cell for cell in cells if cell)
                    if line:
                        blocks.append(line)
        return "\n".join(blocks)
    except Exception as exc:
        raise ResumeTextError(f"DOCX 文件损坏或格式无法解析：{exc}") from exc


def _extract_txt(data: bytes) -> str:
    """TXT 依次尝试 UTF-8 与 GB18030，失败时明确提示乱码。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise ResumeTextError("TXT 编码无法识别，请转为 UTF-8 或直接手动粘贴") from exc


def extract_upload_text(filename: str, data: bytes) -> str:
    """仅从内存 BytesIO 解析允许的文件类型，绝不落盘。"""
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix == "pdf":
        return _extract_pdf(data)
    if suffix == "docx":
        return _extract_docx(data)
    if suffix == "txt":
        return _extract_txt(data)
    raise ResumeTextError("仅支持 PDF、DOCX、TXT 文件，请重新选择")


def normalize_anchor(text: str) -> str:
    """原文锚定只消除 Unicode 与空白差异，不改写其他字符。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _add_warning(card: ProjectCard, message: str) -> None:
    if message not in card.warnings:
        card.warnings.append(message)


def _is_forbidden_card(card: ProjectCard) -> bool:
    """拦截明显来自非白名单章节的模型卡片，不生成任何替代卡片。"""
    normalized_title = re.sub(r"[\s【】\[\]（）()：:|丨-]", "", card.title)
    if normalized_title in _FORBIDDEN_TITLES:
        return True
    first_lines = "\n".join(card.source_text.splitlines()[:2])
    if _FORBIDDEN_HEADING_RE.search(first_lines) and not _WHITELIST_HEADING_RE.search(first_lines):
        return True
    return False


def validate_cards(cards: list[ProjectCard], sanitized_text: str) -> list[ProjectCard]:
    """过滤非白名单卡片，并执行原文精确/模糊锚定与整份误切检查。"""
    allowed_cards = [card for card in cards if not _is_forbidden_card(card)]
    normalized_resume = normalize_anchor(sanitized_text)
    for card in allowed_cards:
        normalized_source = normalize_anchor(card.source_text)
        anchored = bool(normalized_source) and normalized_source in normalized_resume
        if not anchored:
            score = partial_ratio(normalized_source, normalized_resume) if normalized_source else 0
            if score < 85:
                card.confidence = min(card.confidence, 0.5)
                _add_warning(card, f"source_text 原文锚定相似度仅 {score:.1f}，请人工核对")
        if card.confidence < settings.LOW_CONFIDENCE_THRESHOLD:
            _add_warning(card, "模型切块置信度较低，请人工核对后再开练")

    if len(allowed_cards) == 1 and normalized_resume:
        card = allowed_cards[0]
        coverage = len(normalize_anchor(card.source_text)) / len(normalized_resume)
        whitelist_sections = len(_WHITELIST_HEADING_RE.findall(sanitized_text))
        has_forbidden_section = bool(_FORBIDDEN_HEADING_RE.search(sanitized_text))
        multiple_periods = len(_DATE_RANGE_RE.findall(sanitized_text)) >= 2
        if coverage >= 0.80 and (whitelist_sections >= 2 or has_forbidden_section or multiple_periods):
            card.confidence = min(card.confidence, 0.5)
            _add_warning(card, "疑似将整份简历误切为单卡，请人工重新核对项目边界")
    return allowed_cards


def validate_experience_coverage(cards: list[ProjectCard], sanitized_text: str) -> None:
    """逐章核对卡片来源，防止重复切同一经历后掩盖其他章节漏切。"""
    headings = list(_ANY_SECTION_HEADING_RE.finditer(sanitized_text))
    sections: list[tuple[str, str]] = []
    for index, heading in enumerate(headings):
        name = heading.group(1)
        if not _WHITELIST_HEADING_RE.fullmatch(name):
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(sanitized_text)
        sections.append((name, sanitized_text[heading.end():end]))

    normalized_sources = [normalize_anchor(card.source_text) for card in cards]
    if len(normalized_sources) != len(set(normalized_sources)):
        raise ValueError("不同卡片使用了相同 source_text，存在重复切块")
    for name, section in sections:
        normalized_section = normalize_anchor(section)
        if not normalized_section:
            continue
        scores = [
            partial_ratio(source, normalized_section)
            for source in normalized_sources
            if source
        ]
        if not scores or max(scores) < 85:
            raise ValueError(f"{name} 章节没有可锚定的项目卡片，存在漏切")
