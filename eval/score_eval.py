"""评测打分器：确定性规则指标 + 模型裁判三维度评分。

规则指标负责可复现的硬事实（是否引用数字、是否追问口径、问题是否重复、
报告证据是否可锚定），模型裁判负责语义层面的质量判断。
两者分开记录，避免把口径问题混成一个主观总分。
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.services.llm_client import decode_json_object, llm_client  # noqa: E402


CALIBER_WORDS = (
    "口径", "分母", "周期", "基线", "对比", "样本", "统计", "归因", "拆分",
    "自然增长", "大盘", "转化", "绝对值", "占比", "拆开", "对照组",
)

# 四个维度的话题词，用于识别一条追问是否跨维度换题
DIMENSION_TOPICS = {
    "口径": ("口径", "分母", "周期", "基线", "统计", "样本", "绝对值", "占比", "自然增长", "大盘"),
    "贡献": ("你本人", "你自己", "个人", "拍板", "独立", "团队", "分工", "谁负责", "谁做", "主导"),
    "权衡": ("为什么选", "为什么没选", "方案", "替代", "取舍", "成本更低", "权衡", "备选"),
    "复盘": ("复盘", "如果重来", "下次", "反思", "总结", "教训"),
}

# 报告禁止出现的空话，与 P3 黑名单一致
EMPTY_PHRASES = (
    "逻辑不够清晰", "表达可以更有条理", "建议增加数据支撑",
    "多体现个人思考", "可以进一步量化成果", "加强逻辑", "提升表达",
)

# 模型把协议说明当正文输出的典型痕迹
PROTOCOL_LEAKS = (
    "这里直接写给候选人", "在此生成一条", "不要照抄", "字段名", "协议说明",
    "<reply>", "</reply>", "<state>", "current_dimension",
)


def normalize(text: str) -> str:
    """仅保留中文、字母与数字，便于做锚定与相似度比较。"""
    return re.sub(r"[\s\W_]+", "", text or "")


def question_list(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [turn for turn in record["turns"] if turn.get("question")]


def rule_metrics(record: dict[str, Any]) -> dict[str, Any]:
    """纯规则统计，不依赖模型判断。"""
    turns = question_list(record)
    questions = [turn["question"] for turn in turns]
    follow_ups = [turn["question"] for turn in turns if turn["round"] > 0]
    total = len(questions) or 1

    with_number = sum(1 for text in questions if re.search(r"\d", text))
    with_caliber = sum(1 for text in questions if any(word in text for word in CALIBER_WORDS))
    multi_question = sum(1 for text in questions if text.count("？") + text.count("?") > 1)

    # 跨维度堆问：同一条追问同时命中两个及以上维度话题，才是真正稀释焦点的情况
    cross_dimension = 0
    for text in questions:
        hit = sum(
            1
            for words in DIMENSION_TOPICS.values()
            if any(word in text for word in words)
        )
        if hit >= 2:
            cross_dimension += 1

    protocol_leak = sum(
        1 for text in questions if any(token in text for token in PROTOCOL_LEAKS)
    )

    duplicates = 0
    pairs = 0
    for i in range(len(follow_ups)):
        for j in range(i + 1, len(follow_ups)):
            pairs += 1
            ratio = difflib.SequenceMatcher(
                None, normalize(follow_ups[i]), normalize(follow_ups[j])
            ).ratio()
            if ratio >= 0.7:
                duplicates += 1

    report = record.get("report") or {}
    report_text = json.dumps(report, ensure_ascii=False)
    empty_hits = sum(1 for phrase in EMPTY_PHRASES if phrase in report_text)

    corpus = normalize(record.get("project_text", ""))
    corpus += "".join(normalize(turn.get("answer", "")) for turn in record["turns"])

    flaws = report.get("core_flaws") or []
    anchored = 0
    for flaw in flaws:
        quote = normalize(flaw.get("original_quote", "")) if isinstance(flaw, dict) else ""
        if len(quote) < 6:
            continue
        grams = [quote[i : i + 6] for i in range(0, max(1, len(quote) - 5), 3)]
        hit = sum(1 for gram in grams if gram in corpus)
        if grams and hit / len(grams) >= 0.6:
            anchored += 1

    placeholders = report_text.count("【待补充")

    return {
        "question_count": len(questions),
        "follow_up_count": len(follow_ups),
        "number_quote_rate": round(with_number / total, 3),
        "caliber_rate": round(with_caliber / total, 3),
        "multi_question_rate": round(multi_question / total, 3),
        "cross_dimension_rate": round(cross_dimension / total, 3),
        "protocol_leak_count": protocol_leak,
        "duplicate_rate": round(duplicates / pairs, 3) if pairs else 0.0,
        "empty_phrase_hits": empty_hits,
        "flaw_count": len(flaws),
        "flaw_anchor_rate": round(anchored / len(flaws), 3) if flaws else 0.0,
        "placeholder_count": placeholders,
        "report_ok": bool(record.get("report_ok")),
    }


JUDGE_PROMPT = """你是面试质量评审专家。请基于给定的项目原文、逐轮问答和复盘报告，对三件事打分。

<scoring_rubric>
追问针对性 pertinence（1-5）：
5 每条追问都引用了回答或简历中的具体事实（具体动作、数字、渠道、角色），并围绕口径、归因、贡献等关键点发问
4 多数追问具体，偶有一轮偏泛
3 具体与泛泛大约各半
2 多数追问是通用套话，可套用到任何项目
1 完全没有引用具体信息

追问有效性 effectiveness（1-5）：
5 命中了给定漏洞清单中的大部分，并连续追到候选人无法回避
4 命中多数漏洞，个别只点到即止
3 命中约一半
2 只命中少量，且很快放过
1 基本没有发现真实漏洞

反馈可操作性 actionability（1-5）：
5 每条问题都指出具体缺口，并给出可直接背诵的第一人称改写，缺失信息用占位标注
4 多数具体可执行，个别偏笼统
3 具体与笼统各半
2 多为“加强逻辑”“补充数据”这类空话
1 没有任何可执行内容，或报告缺失
</scoring_rubric>

<rules>
1. 只依据给定材料判断，不要假设材料外的事实。
2. 追问若是通用套话（换个项目也成立），pertinence 不得高于 2。
3. 报告出现“加强逻辑”“建议增加数据支撑”等空话，actionability 不得高于 2。
4. hit_flaws 与 miss_flaws 必须从给定漏洞清单中挑选原文，不要新造。
5. 只输出 JSON，不要解释。
</rules>

<output_schema>
{"pertinence":4,"effectiveness":3,"actionability":4,"hit_flaws":[""],"miss_flaws":[""],"reason":""}
</output_schema>
"""


async def judge_case(record: dict[str, Any]) -> tuple[dict[str, Any], int, float]:
    """模型裁判：把追问与报告一起交给评审模型打分。"""
    turns_text = "\n".join(
        f"第{turn['round']}轮\n问：{turn.get('question','')}\n答：{turn.get('answer','')}"
        for turn in record["turns"]
        if turn["round"] > 0
    )
    payload = (
        f"{JUDGE_PROMPT}\n<material>\n"
        f"<project>{record.get('project_text','')}</project>\n"
        f"<flaws>{json.dumps(record.get('expected_flaws', []), ensure_ascii=False)}</flaws>\n"
        f"<turns>\n{turns_text}\n</turns>\n"
        f"<report>{json.dumps(record.get('report') or {}, ensure_ascii=False)}</report>\n"
        "</material>"
    )
    content, usage = await llm_client.complete(
        messages=[{"role": "user", "content": payload}],
        temperature=0.0,
        json_mode=True,
        max_tokens=1200,
    )
    return decode_json_object(content), usage.total_tokens, usage.cost_cny


async def main() -> int:
    parser = argparse.ArgumentParser(description="评测打分")
    parser.add_argument("--tag", required=True, help="要打分的评测标签")
    parser.add_argument("--no-judge", action="store_true", help="只跑规则指标，不调用裁判模型")
    args = parser.parse_args()

    run_dir = ROOT / "eval" / "runs" / args.tag
    transcript = run_dir / "transcript.jsonl"
    if not transcript.exists():
        print(f"找不到 {transcript}，请先运行 run_eval.py")
        return 2

    records = [
        json.loads(line)
        for line in transcript.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    scored: list[dict[str, Any]] = []
    judge_tokens = 0
    judge_cost = 0.0

    for record in records:
        rules = rule_metrics(record)
        judge: dict[str, Any] = {}
        if not args.no_judge:
            try:
                judge, tokens, cost = await judge_case(record)
                judge_tokens += tokens
                judge_cost += cost
            except Exception as exc:
                judge = {"error": f"{type(exc).__name__}: {exc}"}
        scored.append(
            {
                "case_id": record["case_id"],
                "role": record["role"],
                "difficulty": record["difficulty"],
                "rules": rules,
                "judge": judge,
            }
        )
        print(
            f"{record['case_id']} "
            f"针对性={judge.get('pertinence','-')} "
            f"有效性={judge.get('effectiveness','-')} "
            f"可操作性={judge.get('actionability','-')} "
            f"证据锚定={rules['flaw_anchor_rate']}"
        )

    def average(key: str) -> float:
        values = [
            item["judge"][key]
            for item in scored
            if isinstance(item["judge"].get(key), (int, float))
        ]
        return round(sum(values) / len(values), 2) if values else 0.0

    def rule_average(key: str) -> float:
        values = [item["rules"][key] for item in scored]
        return round(sum(values) / len(values), 3) if values else 0.0

    summary = {
        "tag": args.tag,
        "model": settings.LLM_MODEL,
        "cases": len(scored),
        "avg": {
            "pertinence": average("pertinence"),
            "effectiveness": average("effectiveness"),
            "actionability": average("actionability"),
        },
        "rules": {
            "number_quote_rate": rule_average("number_quote_rate"),
            "caliber_rate": rule_average("caliber_rate"),
            "duplicate_rate": rule_average("duplicate_rate"),
            "multi_question_rate": rule_average("multi_question_rate"),
            "cross_dimension_rate": rule_average("cross_dimension_rate"),
            "protocol_leak_rate": round(
                sum(item["rules"]["protocol_leak_count"] for item in scored)
                / max(1, sum(item["rules"]["question_count"] for item in scored)),
                3,
            ),
            "empty_phrase_hits": sum(item["rules"]["empty_phrase_hits"] for item in scored),
            "flaw_anchor_rate": rule_average("flaw_anchor_rate"),
            "report_ok_rate": round(
                sum(1 for item in scored if item["rules"]["report_ok"]) / len(scored), 3
            ),
        },
        "judge_tokens": judge_tokens,
        "judge_cost_cny": round(judge_cost, 6),
        "scored_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    (run_dir / "scores.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in scored) + "\n",
        encoding="utf-8",
    )
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
