#!/usr/bin/env python
"""对话入口端到端验收：68 条固定问题 + 30 只测试股 + 三只指数 + 恒生科技 + 两家银行 + 三只 ETF。

指数按新格式（当前市盈率、近 5 年百分位、位置）检查；ETF 已删除支持，
只检查固定的一句范围说明。

输出：`data/ask/acceptance.json`

只读运行，不写正式结论账本。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from datetime import date  # noqa: E402

from engine.ask.formatting import ETF_REPLY  # noqa: E402
from engine.ask.service import AskService  # noqa: E402

QUESTION_SET = ROOT / "data" / "ask" / "questions.json"
QUALITY_REPORT = ROOT / "data" / "quality-pool" / "report.json"
OUT_JSON = ROOT / "data" / "ask" / "acceptance.json"
def _check_etf_reply(markdown: str) -> list[str]:
    """ETF 支持已删除：回答必须是固定一句范围说明。"""
    if markdown.strip() != ETF_REPLY:
        return [f"ETF 回复不是固定一句：{markdown!r}"]
    return []


FORBIDDEN = ("建议买入", "建议卖出", "推荐买入", "推荐卖出", "强烈推荐", "建议加仓", "建议减仓")
DATE_RE = re.compile(r"20\d\d-\d\d-\d\d")


def _check_markdown(markdown: str, *, research: bool = False, typed: bool = False) -> list[str]:
    problems = []
    raw_lines = markdown.splitlines()
    # H2：行情过期时 `./ask` 第一行是过期提示，验收检查内容从下一行开始
    lines = raw_lines
    if lines and lines[0].startswith("价格停在 ") and "请运行 ./update 或检查定时任务" in lines[0]:
        lines = lines[1:]
        if lines and not lines[0].strip():
            lines = lines[1:]
    first_ok = bool(lines) and (
        lines[0].startswith("**结论：") or (typed and lines[0].startswith("类型："))
    )
    if not first_ok:
        problems.append("第一行不是类型/结论")
    if typed and "提示：系统不判断护城河是否仍然存在" not in markdown:
        problems.append("缺护城河提示")
    if len(lines) > 25:
        problems.append(f"超过 25 行（{len(lines)}）")
    if not DATE_RE.search(markdown):
        problems.append("缺数据日期")
    if not any(term in markdown for term in ("来源", "数据与来源", "快照", "账本", "规则")):
        problems.append("缺来源")
    if "不构成投资建议" not in markdown:
        problems.append("缺免责声明")
    if raw_lines and raw_lines[-1] != "不构成投资建议。":
        problems.append("末行不是免责声明")
    for word in FORBIDDEN:
        if word in markdown:
            problems.append(f"禁用词：{word}")
    if research and "正式结论" in markdown:
        problems.append("研究模型出现正式结论")
    return problems


def _question_analysis_date() -> date:
    payload = json.loads(QUESTION_SET.read_text(encoding="utf-8"))
    raw = payload.get("analysis_date")
    if not raw:
        raise SystemExit("问题集 data/ask/questions.json 缺少 analysis_date，拒绝用写死日期兜底")
    return date.fromisoformat(str(raw))


def _question_run() -> list[dict]:
    payload = json.loads(QUESTION_SET.read_text(encoding="utf-8"))
    questions = payload["questions"]
    analysis_date = _question_analysis_date()
    service = AskService(
        allow_update=False,
        write_ledger=False,
        use_live_quotes=False,
        analysis_date=analysis_date,
    )
    rows = []
    for item in questions:
        result = service.ask(item["question"])
        expect = item["expect"]
        if result.intent.name == "etf":
            problems = _check_etf_reply(result.markdown)
        else:
            problems = _check_markdown(
                result.markdown, typed=result.intent.name in ("stock", "bank")
            )
        if result.intent.name != expect["intent"]:
            problems.append(f"意图 {result.intent.name} ≠ {expect['intent']}")
        code = result.target.code if result.target else None
        if expect.get("code") and code != expect["code"]:
            problems.append(f"代码 {code} ≠ {expect['code']}")
        if expect.get("conclusion") and result.data.get("conclusion") != expect["conclusion"]:
            problems.append(f"结论 {result.data.get('conclusion')} ≠ {expect['conclusion']}")
        for needle in expect.get("contains") or []:
            if needle not in result.markdown:
                problems.append(f"缺 {needle}")
        rows.append(
            {
                "id": item["id"],
                "category": item["category"],
                "question": item["question"],
                "expected_intent": expect["intent"],
                "actual_intent": result.intent.name,
                "code": code,
                "expected_conclusion": expect.get("conclusion"),
                "actual_conclusion": result.data.get("conclusion"),
                "lines": len(result.markdown.splitlines()),
                "passed": not problems,
                "problems": problems,
            }
        )
    return rows


def _single(service: AskService, question: str, *, research: bool = False) -> dict:
    result = service.ask(question)
    if result.intent.name == "etf":
        problems = _check_etf_reply(result.markdown)
    else:
        problems = _check_markdown(
            result.markdown,
            research=research,
            typed=result.intent.name in ("stock", "bank"),
        )
    return {
        "question": question,
        "intent": result.intent.name,
        "code": result.target.code if result.target else None,
        "conclusion": result.data.get("conclusion"),
        "lines": len(result.markdown.splitlines()),
        "passed": not problems,
        "problems": problems,
        "markdown": result.markdown,
    }


def _report_rows() -> dict:
    quality = json.loads(QUALITY_REPORT.read_text(encoding="utf-8"))
    stocks = [str(row["code"]).zfill(6) for row in quality["test_set"]]
    analysis_date = _question_analysis_date()
    service = AskService(
        allow_update=False,
        write_ledger=False,
        use_live_quotes=True,
        analysis_date=analysis_date,
    )
    names = {str(row["code"]).zfill(6): row["name"] for row in quality["test_set"]}
    stock_rows = []
    for code in stocks:
        result = service.ask(f"{names[code]}怎么样")
        problems = _check_markdown(
            result.markdown, typed=result.intent.name in ("stock", "bank")
        )
        stock_rows.append(
            {
                "code": code,
                "name": names[code],
                "intent": result.intent.name,
                "conclusion": result.data.get("conclusion"),
                "price": result.data.get("price"),
                "price_date": result.data.get("price_date"),
                "grade": result.data.get("grade"),
                "status": result.data.get("status"),
                "passed": not problems,
                "problems": problems,
            }
        )
    index_rows = []
    for question in ("沪深300 现在什么位置", "中证500 现在什么位置", "中证1000 现在什么位置", "恒生科技"):
        index_rows.append(_single(service, question, research=True))
    bank_rows = []
    for question in ("招商银行怎么样", "工商银行怎么样"):
        bank_rows.append(_single(service, question))
    etf_rows = []
    for question in ("510300 能买吗", "510500 能买吗", "512100 能买吗"):
        etf_rows.append(_single(service, question, research=True))
    return {
        "stocks": stock_rows,
        "indices": index_rows,
        "banks": bank_rows,
        "etfs": etf_rows,
    }


def main() -> int:
    question_rows = _question_run()
    sections = _report_rows()
    all_checks = [row["passed"] for row in question_rows]
    for key in ("stocks", "indices", "banks", "etfs"):
        all_checks.extend(row["passed"] for row in sections[key])
    payload = {
        "generated_at": __import__("datetime").datetime.now(
            __import__("zoneinfo").ZoneInfo("Asia/Singapore")
        ).isoformat(timespec="seconds"),
        "policy": "equity-policy-v1.1",
        "question_count": len(question_rows),
        "question_passed": sum(1 for row in question_rows if row["passed"]),
        "sections": sections,
        "questions": question_rows,
        "all_passed": all(all_checks),
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"问题集 {payload['question_passed']}/{payload['question_count']}；"
        f"测试股 {sum(1 for row in sections['stocks'] if row['passed'])}/{len(sections['stocks'])}；"
        f"指数 {sum(1 for row in sections['indices'] if row['passed'])}/{len(sections['indices'])}；"
        f"银行 {sum(1 for row in sections['banks'] if row['passed'])}/{len(sections['banks'])}；"
        f"ETF {sum(1 for row in sections['etfs'] if row['passed'])}/{len(sections['etfs'])}；"
        f"全部通过={payload['all_passed']}"
    )
    return 0 if payload["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
