"""对话入口的核心服务：规则化意图 → 取数 → 固定结构卡片。

系统内部不调用任何大模型；卡片由本模块生成，Claude 只负责原样呈现。
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from engine.ask.bank_cards import bank_card, is_bank
from engine.ask.cards import (
    ambiguous_card,
    etf_card,
    help_card,
    index_card,
    not_found_card,
    out_of_scope_card,
)
from engine.ask.intent import Intent, parse
from engine.ask.not_found import unknown_subject
from engine.ask.paths import (
    BANK_POLICY,
    BANK_REPORT,
    BANK_SNAPSHOT,
    INCOME_POLICY,
    INCOME_REPORT,
    INCOME_SNAPSHOT,
    MACRO,
    OWNERSHIP,
    POLICY,
    QUALITY_POLICY,
    QUALITY_REPORT,
    QUALITY_SNAPSHOT,
    ROOT,
)
from engine.ask.pool_cards import membership, pool_list, ranking
from engine.ask.resolve import Target, TargetIndex
from engine.ask.status_cards import changes_card, history_card, status_card
from engine.ask.stock_cards import stock_card
from engine.clock import now as clock_now
from engine.data import daily_update, quotes
from engine.data.trading_calendar import is_trading_day
from engine.ledger import paths as ledger_paths
from engine.monitor.ledger import MonitoringStore
from engine.pools import load_policy as load_pool_policy, load_snapshot_dir, read_table
from engine.valuation.batch import BatchStore
from engine.valuation.macro import load_macro_series
from engine.valuation.policy import load_policy


PRICE_INTENTS = {"stock", "bank", "index", "ranking", "pool_list", "status"}


@dataclass
class AskResult:
    markdown: str
    intent: Intent
    target: Target | None
    data: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "markdown": self.markdown,
            "intent": self.intent.to_dict(),
            "target": self.target.to_dict() if self.target else None,
            "data": self.data,
        }


class AskService:
    SCORECARD_FIELDS = (
        ("roe_average", "平均净资产收益率"),
        ("roe_recent_average", "近 3 年净资产收益率"),
        ("cash_conversion", "经营现金流与利润的匹配"),
        ("dividend_payout", "分红率"),
        ("net_debt_to_ebitda", "有息负债水平"),
        ("npl_ratio", "不良率"),
        ("provision_coverage", "拨备覆盖率"),
        ("core_tier1_ratio", "核心一级"),
    )

    def __init__(
        self,
        *,
        root: Path = ROOT,
        allow_update: bool = True,
        analysis_date: date | None = None,
        now: datetime | None = None,
        write_ledger: bool = True,
        ledger_path: Path | None = None,
        use_live_quotes: bool = True,
        update_timeout: float = 10.0,
        monitoring: MonitoringStore | None = None,
    ):
        self.root = root
        self.allow_update = allow_update
        self.clock = clock_now(default=now)
        self.analysis_date = analysis_date or self.clock.date()
        self.write_ledger = write_ledger
        # 读账本用仓库内已提交文件；写账本在测试环境变量下重定向到临时目录。
        self.ledger_path = ledger_paths.read_path("equity-conclusions.jsonl", explicit=ledger_path)
        self.write_ledger_path = ledger_paths.write_path(
            "equity-conclusions.jsonl", explicit=ledger_path
        )
        self.use_live_quotes = use_live_quotes
        self.update_timeout = float(update_timeout)
        self.monitoring = monitoring or MonitoringStore(ledger_paths.ledger_dir())
        self._batch: BatchStore | None = None
        self._target_index: TargetIndex | None = None
        self._policy = None
        self._macro = None
        self._quotes: dict[str, dict] | None = None
        self._pool_sets: dict[str, set[str]] | None = None
        self._pool_rows: dict[str, dict[str, dict]] | None = None
        self._ownership: dict[str, str] | None = None
        self._update_note: dict[str, Any] | None = None
        self._companies: dict[str, dict[str, Any]] = {}
        self._policies = {}
        self._exclusions: dict[str, dict[str, Any]] | None = None


    def reset_market_caches(self) -> None:
        """丢弃行情/快照/池/账本派生缓存；页面检测到新数据时调用（H6）。"""
        self._batch = None
        self._quotes = None
        self._pool_sets = None
        self._pool_rows = None
        self._ownership = None
        self._companies = {}
        self._exclusions = None
        self._target_index = None
        if hasattr(self, "_bank_ownership_map"):
            delattr(self, "_bank_ownership_map")


    @property
    def batch(self) -> BatchStore:
        if self._batch is None:
            self._batch = BatchStore()
        return self._batch


    @property
    def target_index(self) -> TargetIndex:
        if self._target_index is None:
            self._target_index = TargetIndex.load(self.batch)
        return self._target_index


    @property
    def policy(self):
        if self._policy is None:
            self._policy = load_policy(POLICY)
        return self._policy


    @property
    def macro(self):
        if self._macro is None:
            self._macro = load_macro_series(MACRO)
        return self._macro


    @property
    def quote_rows(self) -> dict[str, dict]:
        if self._quotes is None:
            try:
                self._quotes = quotes.latest_quotes()
            except Exception:  # noqa: BLE001 - 行情快照损坏时回退到批量快照
                self._quotes = {}
        return self._quotes


    @property
    def pool_sets(self) -> dict[str, set[str]]:
        if self._pool_sets is None:
            quality = json.loads(QUALITY_REPORT.read_text(encoding="utf-8"))
            income = json.loads(INCOME_REPORT.read_text(encoding="utf-8"))
            bank = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
            base = {
                "quality": {str(row["code"]).zfill(6) for row in quality["in_pool"]},
                "income": {str(row["code"]).zfill(6) for row in income["in_pool"]},
                "bank": {str(row["code"]).zfill(6) for row in bank["in_pool"]},
            }
            self._pool_sets = self.monitoring.effective_sets(base)
        return self._pool_sets


    @property
    def pool_rows(self) -> dict[str, dict[str, dict]]:
        if self._pool_rows is None:
            quality = json.loads(QUALITY_REPORT.read_text(encoding="utf-8"))
            income = json.loads(INCOME_REPORT.read_text(encoding="utf-8"))
            bank = json.loads(BANK_REPORT.read_text(encoding="utf-8"))
            self._pool_rows = {
                "quality": {str(row["code"]).zfill(6): row for row in quality["in_pool"]},
                "income": {str(row["code"]).zfill(6): row for row in income["in_pool"]},
                "bank": {str(row["code"]).zfill(6): row for row in bank["in_pool"]},
            }
        return self._pool_rows


    @property
    def exclusions(self) -> dict[str, dict[str, Any]]:
        if self._exclusions is None:
            self._exclusions = self.monitoring.all_exclusions()
        return self._exclusions


    @property
    def ownership(self) -> dict[str, str]:
        if self._ownership is None:
            self._ownership = {
                str(row["code"]).zfill(6): str(row.get("ownership") or "未标记")
                for row in read_table(OWNERSHIP)
            }
        return self._ownership


    def _pool_policy(self, pool: str):
        if pool not in self._policies:
            path = {"quality": QUALITY_POLICY, "income": INCOME_POLICY, "bank": BANK_POLICY}[pool]
            self._policies[pool] = load_pool_policy(path)
        return self._policies[pool]


    def _companies_for(self, pool: str) -> dict[str, Any]:
        if pool not in self._companies:
            path = {"quality": QUALITY_SNAPSHOT, "income": INCOME_SNAPSHOT, "bank": BANK_SNAPSHOT}[pool]
            _snapshot, companies, _stats = load_snapshot_dir(path)
            self._companies[pool] = {company.code: company for company in companies}
        return self._companies[pool]


    def _update(self) -> dict[str, Any] | None:
        if not self.allow_update:
            return None
        if self._update_note is not None:
            return self._update_note
        note: dict[str, Any] = {"attempted": False}
        try:
            if not is_trading_day(self.clock.date()):
                note = {
                    "attempted": False,
                    "status": "skipped",
                    "reason": "非交易日，跳过自动更新",
                }
            elif not daily_update.should_attempt(self.clock):
                state = daily_update.last_run()
                note = {
                    "attempted": False,
                    "status": state.get("status"),
                    "run_at": state.get("run_at"),
                    "reason": "今日已成功更新，跳过联网",
                }
            else:
                result: dict[str, Any] = {}

                def worker() -> None:
                    try:
                        result["payload"] = daily_update.run(now=self.clock, light=True)
                    except Exception as exc:  # noqa: BLE001
                        result["error"] = f"{type(exc).__name__}: {exc}"

                thread = threading.Thread(target=worker, daemon=True)
                started = time.monotonic()
                thread.start()
                thread.join(self.update_timeout)
                if thread.is_alive():
                    note = {
                        "attempted": True,
                        "status": "timeout",
                        "seconds": round(time.monotonic() - started, 1),
                        "reason": f"自动更新超过 {self.update_timeout:g} 秒",
                    }
                elif "error" in result:
                    note = {
                        "attempted": True,
                        "status": "failed",
                        "error": result["error"],
                    }
                else:
                    payload = result.get("payload") or {}
                    note = {
                        "attempted": True,
                        "status": payload.get("status", "ok"),
                        "run_at": payload.get("run_at"),
                        "steps": {item["step"]: item["status"] for item in payload.get("steps", [])},
                    }
        except Exception as exc:  # noqa: BLE001 - 失败不阻断回答
            note = {"attempted": True, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        self._update_note = note
        return note


    def _data_date(self, markdown: str) -> str:
        match = re.search(r"20\d\d-\d\d-\d\d", markdown)
        if match:
            return match.group(0)
        try:
            payload = quotes.latest_snapshot()
            if payload:
                return str(payload["price_date"])
        except Exception:  # noqa: BLE001
            pass
        return self.analysis_date.isoformat()


    def _update_notice(self, markdown: str) -> str | None:
        note = self._update_note or {}
        status = note.get("status")
        data_date = self._data_date(markdown)
        if status == "timeout":
            return (
                f"数据更新：自动更新超过 {self.update_timeout:g} 秒，本次未能更新；"
                f"数据截至 {data_date}。"
            )
        if status == "failed":
            return (
                "数据更新：自动更新失败（"
                + str(note.get("error") or "网络不可用")
                + f"）；数据截至 {data_date}，本次未能更新。"
            )
        if status == "skipped" and "非交易日" in str(note.get("reason") or ""):
            return f"数据更新：非交易日，未抓取新行情；数据截至 {data_date}。"
        return None


    def _stale_price_notice(self) -> str | None:
        """最新行情落后于应取日期时的提示；按当前时钟计算（页面长开也准确）。"""
        try:
            return quotes.stale_price_message(now=clock_now())
        except Exception:  # noqa: BLE001 - 行情清单异常不阻断回答
            return None


    def ask(self, question: str, *, detail: bool = False) -> AskResult:
        update_note = self._update()
        target = self.target_index.match(question)
        intent = parse(question, target)
        if intent.name == "stock" and is_bank(self, intent.target):
            intent = Intent("bank", target=intent.target)
        data: dict[str, Any] = {"update": update_note}
        if intent.name == "changes":
            markdown = changes_card(self, detail=detail)
        elif intent.name == "ambiguous":
            markdown = ambiguous_card(self, question, intent, target)
        elif intent.name == "out_of_scope":
            markdown = out_of_scope_card(self, question, intent)
        elif intent.name == "status":
            markdown = status_card(self, detail=detail)
        elif intent.name == "history":
            markdown = history_card(self, intent.target, detail=detail)
        elif intent.name == "ranking":
            result = ranking(self, intent, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        elif intent.name == "pool_list":
            result = pool_list(self, intent, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        elif intent.name == "membership":
            result = membership(self, intent, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        elif intent.name == "bank":
            result = bank_card(self, intent.target, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        elif intent.name == "index":
            result = index_card(self, intent.target, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        elif intent.name == "etf":
            result = etf_card(self, intent.target, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        elif intent.name == "stock":
            if is_bank(self, intent.target):
                result = bank_card(self, intent.target, detail=detail)
            else:
                result = stock_card(self, intent.target, detail=detail)
            markdown = result["markdown"]
            data.update(result["data"])
        else:
            subject = unknown_subject(question) if intent.name == "unrecognized" else None
            if subject:
                markdown = not_found_card(self, subject)
            else:
                markdown = help_card(self, intent)
        notice = self._update_notice(markdown)
        if notice:
            lines = markdown.splitlines()
            if lines and lines[-1] == "不构成投资建议。":
                lines.insert(len(lines) - 1, notice)
            else:
                lines.append(notice)
            markdown = "\n".join(lines)
        if not detail:
            markdown = "\n".join(self._clip(markdown.splitlines()))
        # 过期提示是卡片外的系统提醒，不占「卡片 ≤25 行」的正文行数
        stale = self._stale_price_notice()
        if stale and intent.name in PRICE_INTENTS:
            markdown = f"{stale}\n\n{markdown}"
        data["question"] = question
        return AskResult(markdown=markdown, intent=intent, target=target, data=data)


    @staticmethod
    def _clip(lines: list[str]) -> list[str]:
        """默认卡片不超过 25 行；超出时截断并提示用 --detail（保留末行免责声明）。"""
        if len(lines) <= 25:
            return lines
        keep_last = lines[-1] if lines and lines[-1].startswith("不构成投资建议") else None
        room = 24 if keep_last else 25
        clipped = lines[: room - 1]
        clipped.append("（内容较长已截断；加 --detail 查看全部）")
        if keep_last:
            clipped.append(keep_last)
        return clipped
