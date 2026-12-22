"""对比两次评测结果，输出优化前后的分数与规则指标变化。

用法：python eval/compare.py --before baseline --after v2
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "eval" / "runs"


def load_summary(tag: str) -> dict[str, Any]:
    path = RUNS / tag / "summary.json"
    if not path.exists():
        raise SystemExit(f"缺少 {path}，请先运行 score_eval.py --tag {tag}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_scores(tag: str) -> dict[str, dict[str, Any]]:
    path = RUNS / tag / "scores.jsonl"
    if not path.exists():
        return {}
    items = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return {item["case_id"]: item for item in items}


def delta(before: float, after: float) -> str:
    diff = round(after - before, 3)
    return f"{diff:+.3f}" if diff else "0"


def main() -> int:
    parser = argparse.ArgumentParser(description="对比两次评测")
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", required=True)
    args = parser.parse_args()

    before = load_summary(args.before)
    after = load_summary(args.after)

    rows: list[tuple[str, Any, Any]] = []

    for key, label in (
        ("pertinence", "追问针对性"),
        ("effectiveness", "追问有效性"),
        ("actionability", "反馈可操作性"),
    ):
        rows.append((label, before["avg"][key], after["avg"][key]))

    for key, label in (
        ("number_quote_rate", "引用数字比例"),
        ("caliber_rate", "追问口径比例"),
        ("duplicate_rate", "追问重复率"),
        ("multi_question_rate", "多问句率（观察）"),
        ("cross_dimension_rate", "跨维度堆问率"),
        ("protocol_leak_rate", "协议泄漏率"),
        ("empty_phrase_hits", "空话命中数"),
        ("flaw_anchor_rate", "报告证据锚定率"),
        ("report_ok_rate", "报告结构化成功率"),
    ):
        rows.append((label, before["rules"][key], after["rules"][key]))

    print(f"对比：{args.before} -> {args.after}")
    print(f"{'指标':<16}{'优化前':>10}{'优化后':>10}{'变化':>10}")
    print("-" * 48)
    for label, old, new in rows:
        print(f"{label:<16}{old:>10}{new:>10}{delta(old, new):>10}")

    before_scores = load_scores(args.before)
    after_scores = load_scores(args.after)
    common = sorted(set(before_scores) & set(after_scores))

    cases: list[dict[str, Any]] = []
    for case_id in common:
        old = before_scores[case_id]
        new = after_scores[case_id]
        cases.append(
            {
                "case_id": case_id,
                "before": old["judge"],
                "after": new["judge"],
                "before_rules": old["rules"],
                "after_rules": new["rules"],
            }
        )

    if cases:
        print("\n分用例变化（针对性 / 有效性 / 可操作性）")
        for item in cases:
            old = item["before"]
            new = item["after"]
            print(
                f"{item['case_id']:<8}"
                f"{old.get('pertinence','-')}->{new.get('pertinence','-')}  "
                f"{old.get('effectiveness','-')}->{new.get('effectiveness','-')}  "
                f"{old.get('actionability','-')}->{new.get('actionability','-')}"
            )

    result = {
        "before": args.before,
        "after": args.after,
        "metrics": [
            {"label": label, "before": old, "after": new, "delta": round(new - old, 3)}
            for label, old, new in rows
        ],
        "cases": cases,
    }
    out = RUNS / f"compare_{args.before}_vs_{args.after}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
