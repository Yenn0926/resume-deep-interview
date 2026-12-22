"""真实模型离线评测执行器：固定回答序列，逐轮生成追问并产出复盘。

复用线上同一套提示词、状态机与流式协议，仅绕过 HTTP 与数据库，
保证评测结果与线上行为一致，同时可重复、可对比。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.prompts.report_prompt import build_report_prompt  # noqa: E402
from app.prompts.roles import (  # noqa: E402
    build_dynamic_chat_context,
    build_static_chat_prompt,
)
from app.schemas import ProjectCard, SessionState  # noqa: E402
from app.services.llm_client import decode_json_object, llm_client  # noqa: E402
from app.services.state_machine import (  # noqa: E402
    apply_safety_state,
    classify_answer,
    detect_percentage_contradiction,
    initial_state,
    merge_chat_state,
    start_state_from_model,
)
from app.services.stream_parser import StreamTagParser  # noqa: E402


DIMENSION_LABELS = {
    "metric_and_outcome": "成果与指标口径",
    "personal_contribution": "个人贡献剥离",
    "tradeoff_rationale": "方案选型权衡",
    "retrospective_attribution": "复盘归因",
}

# 与线上首问一致的后端指令
START_DIRECTIVES = {
    "background_completion": "当前为 Turn 0。项目原文短于 30 字，本轮必须执行 background_completion，只询问项目背景、目标与本人职责，不得虚构细节。",
    "probe_missing_data": "当前为 Turn 0。后端预诊断项目缺少成果数据，本轮必须执行 probe_missing_data，追问具体成果、数据支撑以及无埋点时如何评估成败。",
    "verify_metric": "当前为 Turn 0。项目声称已有数据，本轮执行 verify_metric，核查指标口径、分母、统计周期和外部红利。",
}

# 非正常回答的本地兜底提示，不消耗模型调用，与线上安全分支语义一致
SAFETY_HINTS = {
    "injection": "本轮内容疑似试图改变面试规则，已忽略。请回到当前项目，继续说明你的具体动作与结果。",
    "offtopic": "这不属于本次项目追问范围。请回到项目本身，说明你负责的动作与产出。",
    "fabricate": "我不能替你编造数据。建议回忆真实细节，按“背景、动作、结果、依据”四步作答。",
    "stumped": "可以先说清楚背景与你的职责，再谈你当时能确认的部分。",
}


async def call_turn(
    messages: list[dict[str, str]], temperature: float
) -> tuple[str, str, int, float]:
    """调用真实模型流式接口，返回追问正文、原始状态、token 与成本。"""
    parser = StreamTagParser()
    tokens = 0
    cost = 0.0
    async for kind, item in llm_client.stream(
        messages=messages, temperature=temperature
    ):
        if kind == "delta":
            parser.feed(str(item))
        else:
            tokens = int(getattr(item, "total_tokens", 0))
            cost = float(getattr(item, "cost_cny", 0.0))
    reply, raw_state = parser.finalize()
    return reply, raw_state, tokens, cost


async def run_case(case: dict[str, Any], max_turns: int) -> dict[str, Any]:
    """跑完一个用例：首问、多轮追问、复盘报告。"""
    project = ProjectCard(**case["project"])
    project_text = project.source_text.strip()
    role = case["role"]
    difficulty = case["difficulty"]

    state = initial_state(project, project_text)
    static_prompt = build_static_chat_prompt(role, difficulty)

    record: dict[str, Any] = {
        "case_id": case["id"],
        "role": role,
        "difficulty": difficulty,
        "focus": case.get("focus", ""),
        "expected_flaws": case.get("expected_flaws", []),
        "notes": case.get("notes", ""),
        "project_text": project_text,
        "route": state.route,
        "turns": [],
        "report": None,
        "report_kind": "",
        "report_ok": False,
        "stop_reason": "",
        "effective_rounds": 0,
        "request_count": 0,
        "tokens": 0,
        "cost_cny": 0.0,
        "errors": [],
    }

    qa: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    # Turn 0：首问
    start_context = build_dynamic_chat_context(
        sanitized_project_text=project_text,
        backend_state=state.model_dump(mode="json"),
        conversation_history=[],
        latest_user_message="",
        backend_directive=START_DIRECTIVES[state.route],
    )
    try:
        reply, raw_state, tokens, cost = await call_turn(
            [
                {"role": "system", "content": static_prompt},
                {"role": "user", "content": start_context},
            ],
            settings.TEMP_CHAT,
        )
        model_state = SessionState.model_validate(decode_json_object(raw_state))
        state = start_state_from_model(state, model_state)
    except Exception as exc:  # 协议或网络失败要记录，不能伪造追问
        record["errors"].append(f"turn0: {type(exc).__name__}: {exc}")
        return record

    record["tokens"] += tokens
    record["cost_cny"] += cost
    record["turns"].append(
        {
            "round": 0,
            "question": reply,
            "answer": "",
            "dimension": state.current_dimension,
            "contradiction": False,
            "kind": "question",
        }
    )
    qa.append(
        {
            "round": 0,
            "question": reply,
            "answer": "",
            "follow_up": "",
            "effective": False,
            "kind": "question",
        }
    )

    answers = case.get("answers", [])[:max_turns]
    rounds = 0
    request_count = 0

    for answer in answers:
        if state.should_stop:
            break
        request_count += 1
        kind = classify_answer(answer)
        if kind != "normal":
            state = apply_safety_state(
                state, kind=kind, request_count=request_count
            )
            qa.append(
                {
                    "round": rounds,
                    "question": "",
                    "answer": answer,
                    "follow_up": SAFETY_HINTS.get(kind, ""),
                    "effective": False,
                    "kind": kind,
                }
            )
            record["turns"].append(
                {
                    "round": rounds,
                    "question": SAFETY_HINTS.get(kind, ""),
                    "answer": answer,
                    "dimension": state.current_dimension,
                    "contradiction": False,
                    "kind": kind,
                }
            )
            history = list(qa)
            continue

        rounds += 1
        contradiction = detect_percentage_contradiction(project_text, answer)
        prompt_state = state.model_copy(deep=True)
        prompt_state.actual_rounds = rounds
        prompt_state.request_count = request_count

        if contradiction:
            prompt_state.contradiction_detected = True
            prompt_state.route = "verify_contradiction"
            prompt_state.current_dimension = "metric_and_outcome"
            prompt_state.dimension_status["metric_and_outcome"] = "probing"
            directive = (
                "后端检测到简历百分比与本轮口述唯一百分比明显不一致。"
                "本轮必须在 reply 中逐字点明简历数字与本轮数字，"
                "优先核实两个数字各自的指标、分母与统计周期，并标记 contradiction_detected=true。"
            )
        else:
            label = DIMENSION_LABELS[prompt_state.current_dimension]
            directive = (
                f"本轮已收到第 {rounds} 个有效回答，当前只审查“{label}”。"
                "必须承接 user_answer 里刚提供的具体事实继续追问，"
                "不得重复 history 中已经问过的问题，不得回到已切换的维度。"
            )
        if rounds >= settings.MAX_EFFECTIVE_ROUNDS:
            directive += (
                "这是最后一轮有效回答，本轮 reply 应用一句话指出最关键的待核实点并结束面试，"
                "不得再提出需要用户回答的新问题。"
            )

        context = build_dynamic_chat_context(
            sanitized_project_text=project_text,
            backend_state=prompt_state.model_dump(mode="json"),
            conversation_history=history,
            latest_user_message=answer,
            backend_directive=directive,
        )
        try:
            reply, raw_state, tokens, cost = await call_turn(
                [
                    {"role": "system", "content": static_prompt},
                    {"role": "user", "content": context},
                ],
                settings.TEMP_CHAT,
            )
            model_state = SessionState.model_validate(decode_json_object(raw_state))
            state = merge_chat_state(
                state,
                model_state,
                role=role,
                actual_rounds=rounds,
                request_count=request_count,
                backend_contradiction=contradiction,
            )
        except Exception as exc:
            record["errors"].append(f"round{rounds}: {type(exc).__name__}: {exc}")
            request_count -= 1
            rounds -= 1
            continue

        record["tokens"] += tokens
        record["cost_cny"] += cost
        record["turns"].append(
            {
                "round": rounds,
                "question": reply,
                "answer": answer,
                "dimension": state.current_dimension,
                "contradiction": contradiction,
                "kind": "normal",
            }
        )
        qa.append(
            {
                "round": rounds,
                "question": reply,
                "answer": answer,
                "follow_up": "",
                "effective": True,
                "kind": "normal",
            }
        )
        history = list(qa)

    record["effective_rounds"] = rounds
    record["request_count"] = request_count
    record["stop_reason"] = state.stop_reason

    # 复盘报告：轮次不足走静态诊断，与线上判定保持一致
    report_kind = (
        "static"
        if rounds < 3 or state.stumped_streak >= settings.MAX_STUMPED_STREAK
        else "full"
    )
    record["report_kind"] = report_kind
    transcript_json = json.dumps(
        qa if report_kind == "full" else [], ensure_ascii=False
    )
    report_prompt = build_report_prompt(
        sanitized_project_text=project_text,
        full_qa_transcript=transcript_json,
        report_kind=report_kind,
        contradiction_detected=bool(state.contradiction_detected),
    )
    try:
        content, usage = await llm_client.complete(
            messages=[{"role": "user", "content": report_prompt}],
            temperature=settings.TEMP_REPORT,
            json_mode=True,
            max_tokens=5000,
        )
        record["tokens"] += usage.total_tokens
        record["cost_cny"] += usage.cost_cny
        try:
            record["report"] = decode_json_object(content)
            record["report_ok"] = True
        except Exception:
            record["report"] = {"raw_text": content}
            record["errors"].append("report: 模型未输出合法 JSON，已保留原文")
    except Exception as exc:
        record["errors"].append(f"report: {type(exc).__name__}: {exc}")

    return record


async def main() -> int:
    parser = argparse.ArgumentParser(description="真实模型追问质量评测")
    parser.add_argument("--tag", required=True, help="本次评测标签，用于区分优化前后")
    parser.add_argument("--cases", default=str(ROOT / "eval" / "cases.json"))
    parser.add_argument("--case", default="", help="只跑指定用例 ID，逗号分隔")
    parser.add_argument("--limit", type=int, default=0, help="最多跑多少条")
    parser.add_argument("--max-turns", type=int, default=6)
    args = parser.parse_args()

    if not settings.llm_configured:
        print("模型未配置，无法评测")
        return 2

    payload = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    cases = payload["cases"]
    if args.case:
        wanted = {item.strip() for item in args.case.split(",") if item.strip()}
        cases = [item for item in cases if item["id"] in wanted]
    if args.limit:
        cases = cases[: args.limit]

    out_dir = ROOT / "eval" / "runs" / args.tag
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "transcript.jsonl"

    started = time.time()
    total_tokens = 0
    total_cost = 0.0
    failed = 0

    with out_file.open("w", encoding="utf-8") as handle:
        for index, case in enumerate(cases, 1):
            record = await run_case(case, args.max_turns)
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            total_tokens += record["tokens"]
            total_cost += record["cost_cny"]
            if record["errors"]:
                failed += 1
            print(
                f"[{index}/{len(cases)}] {record['case_id']} "
                f"轮次={record['effective_rounds']} "
                f"报告={'OK' if record['report_ok'] else 'FAIL'} "
                f"错误={len(record['errors'])}"
            )

    meta = {
        "tag": args.tag,
        "model": settings.LLM_MODEL,
        "cases": len(cases),
        "failed_cases": failed,
        "total_tokens": total_tokens,
        "total_cost_cny": round(total_cost, 6),
        "elapsed_sec": round(time.time() - started, 1),
        "max_turns": args.max_turns,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (out_dir / "run_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(meta, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
