"""财报季测试：新快照与旧快照保留、估值切换、缺报表注明、结论变化与改判、
银行 v2.1 输入刷新、到期季度判定。

全部写入临时账本/临时目录；真实 `data/ledger` 与 `data/policies` 由 conftest 守护。
红线周扫与公告取数见 test_monitor.py。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine.app.service import AskService
from engine.app.stock_cards import stock_card
from engine.ledger.conclusions import ConclusionLedger, ConclusionRecord
from engine.monitor.bank_inputs import BankInputsRefreshError, refresh_inputs
from engine.monitor.batch import (
    BALANCE_COLUMNS,
    CASHFLOW_COLUMNS,
    INCOME_COLUMNS,
    annual_periods,
    build_balance_refresh,
    build_earnings_snapshot,
)
from engine.monitor.conclusions import refresh_conclusions
from engine.monitor.earnings import applied_seasons, run_due_earnings
from engine.monitor.ledger import MonitoringStore
from engine.pools.snapshot import build_snapshot_dir
from engine.pools.tables import read_table, write_table
from engine.valuation.bank import BankValuationInputs, current_inputs
from engine.data.financials_annual import load_annual_history, load_dividend_records
from engine.data.financials_dividends import build_dividend_book
from engine.valuation.batch import BatchStore, build_snapshot
from engine.valuation.inputs import extract_inputs
from engine.valuation.market import MarketContext

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Singapore")
TODAY = datetime(2026, 11, 17, 18, 30, tzinfo=TZ)


class FakeEarningsSource:
    def __init__(self, codes: list[str]):
        self.codes = codes

    def fetch_statement(self, statement: str, period: str) -> list[dict]:
        field = {"balance": ("TOTAL_PARENT_EQUITY", 1100), "income": ("PARENT_NETPROFIT", 110)}
        key, value = field.get(statement, ("NETCASH_OPERATE", 150))
        return [{"SECURITY_CODE": code, key: value, "REPORT_DATE": period} for code in self.codes]


class FakeBankBalanceSource:
    """银行资产负债表夹具：按代码给出归母净资产、其他权益工具、股本与报告期。"""

    def __init__(self, records: dict[str, dict]):
        self.records = records
        self.calls: list[tuple[str, str]] = []

    def fetch_balance(self, code: str, period: str) -> dict | None:
        self.calls.append((code, period))
        record = self.records.get(code)
        return dict(record) if record else None


class FakeBalanceSource:
    """只提供资产负债表；用来验证 --refresh-balance 只替换这一张表。"""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[tuple[str, str]] = []

    def fetch_statement(self, statement: str, period: str) -> list[dict]:
        self.calls.append((statement, period))
        assert statement == "balance"
        return [dict(row, REPORT_DATE=period) for row in self.rows]


# --- 财报季：新快照、旧快照保留、估值切换、缺报表注明、结论变化 -------------
def _write_table(tables: Path, name: str, kind: str, period: str, columns, rows) -> Path:
    path = tables / (f"{name}.csv.gz" if name in ("universe", "price", "shares", "industry") else f"{name}-{period}.csv.gz")
    write_table(path, rows, columns, metadata={
        "kind": kind, "report_date": period, "source_id": "test", "publisher": "test",
        "interface": "test", "url": "test", "retrieved_at": "2026-11-13T00:00:00+08:00",
        "definition_note": "fixture",
    })
    return path


def _make_pool(tmp_path: Path, codes: list[str]) -> tuple[Path, str]:
    """最小批量快照：资产负债表/利润表/现金流量表两年、行情、股本、行业。"""
    pool, tables = tmp_path / "pool-valuation", tmp_path / "cache"
    pool.mkdir()
    tables.mkdir()
    paths = [_write_table(tables, "universe", "universe", "", ["code", "name", "exchange"],
                          [{"code": c, "name": c, "exchange": "SH"} for c in codes])]
    for period in ("2024-12-31", "2025-12-31"):
        last = period.startswith("2025")
        paths.append(_write_table(tables, "balance", "balance_full", period, BALANCE_COLUMNS,
                                  [{"SECURITY_CODE": c, "TOTAL_PARENT_EQUITY": 1000 if last else 900,
                                    "CONTRACT_LIAB": 50, "ADVANCE_RECEIVABLES": 10, "PREPAYMENT": 5,
                                    "CONTRACT_ASSET": 3, "FINANCE_RECE": 2,
                                    "NOTE_ACCOUNTS_PAYABLE": 40, "ACCOUNTS_PAYABLE": 30,
                                    "REPORT_DATE": period} for c in codes]))
        paths.append(_write_table(tables, "income", "income_full", period, INCOME_COLUMNS,
                                  [{"SECURITY_CODE": c, "PARENT_NETPROFIT": 100 if last else 90, "REPORT_DATE": period} for c in codes]))
        paths.append(_write_table(tables, "cashflow", "cashflow_full", period, CASHFLOW_COLUMNS,
                                  [{"SECURITY_CODE": c, "NETCASH_OPERATE": 120, "REPORT_DATE": period} for c in codes]))
    paths.append(_write_table(tables, "price", "price", "2026-11-13", ["code", "name", "price", "price_date"],
                              [{"code": c, "name": c, "price": 10.0, "price_date": "2026-11-13"} for c in codes]))
    paths.append(_write_table(tables, "shares", "shares", "2025-12-31", ["code", "name", "end_date", "total_shares"],
                              [{"code": c, "name": c, "end_date": "2025-12-31", "total_shares": 100.0} for c in codes]))
    paths.append(_write_table(tables, "industry", "industry", "2025-12-31", ["code", "industry"],
                              [{"code": c, "industry": "测试"} for c in codes]))
    directory, manifest = build_snapshot_dir(
        paths, parent=pool, as_of="2026-11-13",
        window={"start_fy": 2016, "end_fy": 2025, "min_years": 7},
        scope={}, sources=[], untested_conditions=[], build_stats={},
    )
    (pool / "manifest.json").write_text(json.dumps({
        "current": directory.name, "snapshot_id": manifest["snapshot_id"],
        "content_hash": manifest["content_hash"], "as_of": "2026-11-13",
        "tables": len(manifest["tables"]), "total_bytes": manifest["total_bytes"],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return pool, manifest["snapshot_id"]


def _build_annual(pool: Path, cache: Path, codes: list[str], *, period: str = "2026-12-31"):
    return build_earnings_snapshot(
        season="2027-annual", period=period, kind="annual", source=FakeEarningsSource(codes),
        pool_dir=pool, cache_tables=cache, now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ),
    )


def test_earnings_builds_new_snapshot_keeps_old_and_notes_missing_report(tmp_path, monkeypatch):
    pool, old_id = _make_pool(tmp_path, ["600519", "000333", "600036"])
    old_dir = pool / json.loads((pool / "manifest.json").read_text(encoding="utf-8"))["current"]
    build = _build_annual(pool, tmp_path / "cache", ["600519", "600036"])
    pointer = json.loads((pool / "manifest.json").read_text(encoding="utf-8"))
    assert build.snapshot_id != old_id
    assert old_dir.exists() and build.directory.exists()
    assert pointer["current"] == build.directory.name and pointer["snapshot_id"] == build.snapshot_id
    assert pointer["earnings_latest_period"] == "2026-12-31"
    assert pointer["earnings_applied"][-1]["period"] == "2026-12-31"
    assert build.missing_companies == 1

    store = BatchStore(build.directory)
    assert store.has_period("600519", "2026-12-31")
    assert not store.has_period("000333", "2026-12-31")
    assert "财报未更新" in (store.report_note("000333") or "")
    assert "2026 年报" in (store.report_note("000333") or "")
    assert store.report_note("600519") is None

    facts = {fact.metric: fact.value for fact in build_snapshot(store, "600519").facts}
    assert (facts["net_profit_parent"], facts["equity_parent"]) == (110, 1100)
    import engine.ledger.trace as trace_module

    monkeypatch.setattr(trace_module, "ROOT", tmp_path)
    assert trace_module.batch_reference(store)["snapshot_id"] == build.snapshot_id
    monkeypatch.undo()

    # 缺报表的公司在卡片上注明「财报未更新」
    service = AskService(allow_update=False, use_live_quotes=False, analysis_date=date(2027, 5, 6), now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ),
                         monitoring=MonitoringStore(tmp_path / "monitor"), batch=store)
    import engine.valuation.equity as equity_module

    monkeypatch.setattr(equity_module.policy_trace, "batch_reference", lambda batch: {
        "kind": "batch_snapshot", "snapshot_id": str(batch.manifest.get("snapshot_id") or ""),
        "path": "data/pool-valuation/test", "manifest_sha256": "0" * 64})
    monkeypatch.setattr(equity_module.policy_trace, "batch_price_reference", lambda batch: {
        "kind": "batch_price", "snapshot_id": str(batch.manifest.get("snapshot_id") or ""),
        "price_date": "2026-11-13", "path": "data/pool-valuation/price.csv.gz", "sha256": "0" * 64})
    assert "财报未更新" in stock_card(service, service.target_index.match("000333"))["markdown"]


def _approved_equity_policy():
    """测试用「已批准」个股政策：分支上 v1.3 是待审查，正式账本写入路径要显式模拟批准。"""
    from types import SimpleNamespace

    return SimpleNamespace(
        policy_id="equity-policy-v1.3", policy_digest="pol-test",
        status="approved", approved=True, approval_label="已批准",
    )


def test_conclusion_change_appends_formal_then_reversal(tmp_path, monkeypatch):
    pool, _previous = _make_pool(tmp_path, ["600519", "000333", "600036"])
    build = _build_annual(pool, tmp_path / "cache", ["600519", "600036"])
    ledger_path = tmp_path / "equity-conclusions.jsonl"
    ledger = ConclusionLedger(ledger_path)
    ledger.append([ConclusionRecord(
        instrument_id="EQUITY:600519.SH", code="600519", analysis_date="2026-11-14",
        policy_version="equity-policy-v1.3", policy_digest="digest", snapshot_id="snap-old",
        price=100.0, price_date="2026-11-13",
        values={"pessimistic": 80.0, "base": 100.0, "optimistic": 120.0},
        grade="A", margin_of_safety=0.2, conclusion="wait", binding_condition="安全边际",
        recorded_at="2026-11-14T12:00:00+08:00",
    )])
    store = MonitoringStore(tmp_path)
    market = MarketContext(use_live_quotes=False, batch=BatchStore(build.directory))
    import engine.monitor.conclusions as conclusions_module

    def fake(conclusion: str) -> dict:
        return {
            "record": {
                "instrument_id": "EQUITY:600519.SH", "code": "600519", "snapshot_id": "snap-new",
                "price": 90.0, "price_as_of": "2026-11-17",
                "values": {"pessimistic": 85.0, "base": 110.0, "optimistic": 130.0},
                "grade": {"grade": "A", "margin_of_safety": 0.2}, "status": "complete",
                "trial_conclusion": {"conclusion": conclusion, "thresholds": {"binding_condition_text": "安全边际"}},
                "reason_codes": [],
            },
            "block": {"conclusion": conclusion},
        }

    def refresh(day: int) -> dict:
        return refresh_conclusions(market=market, analysis_date=date(2027, 5, day), ledger_path=ledger_path,
                                   store=store, now=datetime(2027, 5, day, 18, 30, tzinfo=TZ))

    monkeypatch.setattr(conclusions_module, "load_equity_policy", lambda path: _approved_equity_policy())
    monkeypatch.setattr(conclusions_module, "evaluate_equity", lambda code, **kwargs: fake("candidate_buy_point"))
    monkeypatch.setattr(
        conclusions_module, "effective_sets",
        lambda store=None: {"quality": {"600519"}, "income": set(), "bank": set()},
    )
    assert refresh(6)["changed"] == 1
    rows = ledger.load()
    assert len(rows) == 2
    assert (rows[-1]["conclusion"], rows[-1]["snapshot_id"]) == ("candidate_buy_point", "snap-new")
    assert any(item["type"] == "结论变化" for item in store.changes())

    monkeypatch.setattr(conclusions_module, "evaluate_equity", lambda code, **kwargs: fake("undetermined"))
    assert refresh(7)["changed"] == 1
    rows = ledger.load()
    assert len(rows) == 3
    assert rows[-1]["record_type"] == "reversal"
    assert rows[-1]["reversal_of"] == rows[1]["record_id"]
    assert any("无法判断（改判）" in item["detail"] for item in store.changes())


def _bank_input_fixture(tmp_path):
    """最小的银行估值输入表：一家银行、一份旧输入与清单。"""
    valuation = tmp_path / "bank-pool" / "valuation-v2"
    valuation.mkdir(parents=True)
    columns = [
        "code", "name", "in_scope", "report_date", "parent_equity", "other_equity_tool",
        "bvps", "shares", "price", "price_date", "roe_2021", "roe_2022", "roe_2023",
        "roe_2024", "roe_2025", "roe_3y_avg", "roe_5y_avg", "roe_5y_min", "npl_latest",
        "npl_5y_ago", "npl_change_5y", "provision_coverage", "loss_years_7",
        "data_complete", "pb_current",
    ]
    old_path = valuation / "inputs.csv.gz"
    write_table(old_path, [{
        "code": "600036", "name": "招商银行", "in_scope": "True", "report_date": "2025-12-31",
        "parent_equity": "1000", "other_equity_tool": "0", "bvps": "10", "shares": "100",
        "price": "9", "price_date": "2026-11-13", "roe_2021": "0.1", "roe_2022": "0.1",
        "roe_2023": "0.1", "roe_2024": "0.1", "roe_2025": "0.1", "roe_3y_avg": "0.1",
        "roe_5y_avg": "0.1", "roe_5y_min": "0.1", "npl_latest": "1.0", "npl_5y_ago": "1.0",
        "npl_change_5y": "0", "provision_coverage": "300", "loss_years_7": "0",
        "data_complete": "True", "pb_current": "0.9",
    }], columns, metadata={"table_id": "inputs", "kind": "bank_valuation_inputs"})
    (valuation / "manifest.json").write_text(
        json.dumps({"current_inputs": "inputs.csv.gz", "current_history": "history.csv.gz"}) + "\n", encoding="utf-8")
    return valuation, old_path


def test_bank_inputs_refresh_uses_bank_balance_and_new_quarter(tmp_path):
    """财报季从银行资产负债表刷新净资产：报告期更新到一季报，不沿用旧值。"""
    pool, _previous = _make_pool(tmp_path, ["600519", "600036"])
    build = _build_annual(pool, tmp_path / "cache", ["600519", "600036"])
    valuation, old_path = _bank_input_fixture(tmp_path)
    old_bytes = old_path.read_bytes()
    source = FakeBankBalanceSource({"600036": {
        "code": "600036", "report_date": "2027-03-31", "parent_equity": 1200.0,
        "other_equity_tool": 0.0, "share_capital": 100.0,
    }})
    result = refresh_inputs(
        batch=BatchStore(build.directory), bank_dir=valuation.parent,
        now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ), period="2027-03-31", source=source,
    )
    assert (result.period, result.rows_updated) == ("2027-03-31", 1)
    assert source.calls == [("600036", "2027-03-31")]
    assert old_path.read_bytes() == old_bytes
    new_path = current_inputs(valuation)
    assert new_path.name == "inputs-2027-03-31.csv.gz"
    row = read_table(new_path)[0]
    assert row["report_date"] == "2027-03-31"
    assert float(row["parent_equity"]) == 1200.0
    assert row["balance_source"] == "eastmoney.f10.balance"
    assert BankValuationInputs.from_row(row, in_bank_pool=True).bvps == pytest.approx(12.0)


def test_bank_inputs_refresh_fails_and_lists_missing_banks(tmp_path):
    """更新家数少于应更新家数：这一步报 failed，并列出缺哪几家，不写半成品。"""
    pool, _previous = _make_pool(tmp_path, ["600519", "600036"])
    build = _build_annual(pool, tmp_path / "cache", ["600519", "600036"])
    valuation, old_path = _bank_input_fixture(tmp_path)
    with pytest.raises(BankInputsRefreshError, match="应更新 1 家，实际 0 家.*600036"):
        refresh_inputs(
            batch=BatchStore(build.directory), bank_dir=valuation.parent,
            now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ), period="2027-03-31",
            source=FakeBankBalanceSource({}),
        )
    assert current_inputs(valuation) == old_path


def test_applied_seasons_reads_current_snapshot_manifest(tmp_path):
    pool, _previous = _make_pool(tmp_path, ["600519", "000333"])
    pointer = json.loads((pool / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(pointer["tables"], int)
    with pytest.raises(TypeError, match="tables"):
        annual_periods(pointer)

    applied = applied_seasons(pointer, day=date(2026, 11, 17), pool_dir=pool)
    assert "2026-annual" in applied
    assert "2026-interim" not in applied and "2026-q3" not in applied

    result = run_due_earnings(pool_dir=pool, source=FakeEarningsSource(["600519", "000333"]),
                              now=TODAY, dry_run=True)
    assert result["status"] == "applied"
    # 夹具只有年报、没有 2025 半年报/三季报，所以 2025 两个季度也算到期；
    # 关键是顶层指针的 int 不再被迭代，2026 半年报/三季报能正常进入刷新。
    seasons = [item["season"] for item in result["seasons"]]
    assert "2026-interim" in seasons and "2026-q3" in seasons
    assert seasons == sorted(seasons, key=lambda value: (value[:4], {"interim": 0, "q3": 1}[value[5:]]))
    assert all(item["snapshot_id"] == "(dry-run)" for item in result["snapshots"])
# --- 结论变化：银行估值草案期间不写正式账本 --------------------------------
def _old_formal(
    code: str, *, instrument: str, policy_version: str, conclusion: str = "wait",
) -> dict:
    from engine.ledger.conclusions import ConclusionRecord

    return ConclusionRecord(
        instrument_id=instrument,
        code=code,
        analysis_date="2026-11-14",
        policy_version=policy_version,
        policy_digest="digest",
        snapshot_id="snap-old",
        price=100.0,
        price_date="2026-11-13",
        values={"pessimistic": 80.0, "base": 100.0, "optimistic": 120.0},
        grade="A",
        margin_of_safety=0.2,
        conclusion=conclusion,
        binding_condition="安全边际",
        recorded_at="2026-11-14T12:00:00+08:00",
    )


def test_conclusion_step_writes_bank_record_when_policy_approved(tmp_path, monkeypatch):
    """批准后：每日更新的银行分支重跑 v3.0 结论，结论变化时写正式记录（字段齐全、可复算）。"""
    from engine.ledger.recompute import recompute
    from engine.monitor import conclusions as conclusions_module
    from engine.valuation import bank as bank_module

    payload = json.loads(
        (ROOT / "data/policies/bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    payload["status"] = "approved"
    payload["approved"] = True
    approved_path = tmp_path / "bank-valuation-v3.0-approved.json"
    approved_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    approved = bank_module.load_policy(approved_path)

    ledger_path = tmp_path / "equity-conclusions.jsonl"
    ledger = ConclusionLedger(ledger_path)
    ledger.append([_old_formal(
        "600036", instrument="EQUITY:600036.SH", policy_version="bank-valuation-v3.0",
        conclusion="candidate_buy_point",
    )])
    monkeypatch.setattr(conclusions_module, "load_bank_policy", lambda path: approved)
    monkeypatch.setattr(conclusions_module, "load_equity_policy", lambda path: _approved_equity_policy())
    monkeypatch.setattr(
        conclusions_module, "effective_sets",
        lambda store=None: {"quality": set(), "income": set(), "bank": {"600036"}},
    )
    result = conclusions_module.refresh_conclusions(
        market=MarketContext(use_live_quotes=False),
        analysis_date=date(2026, 11, 16),
        ledger_path=ledger_path,
        bank_codes={"600036"},
        store=MonitoringStore(tmp_path),
        now=datetime(2026, 11, 16, 18, 30, tzinfo=TZ),
    )
    rows = ledger.load()
    assert len(rows) == 2
    row = rows[-1]
    assert row["policy_version"] == "bank-valuation-v3.0"
    assert row["conclusion"] == "wait"
    assert row["bank"]["pb_percentile"] is not None and row["bank"]["history_months"] >= 60
    assert result["changed"] == 1 and result["bank_skipped"]["count"] == 0
    assert recompute(row)["status"] == "consistent"


def test_conclusion_step_skips_bank_ledger_when_policy_unapproved(tmp_path, monkeypatch):
    """每日更新的结论步骤：银行政策未批准时必须不重跑、不写银行账本，个股照常。

    v3.0 待独立审查：银行正式结论不重跑，只在结果里写原因；个股照常。
    """
    from datetime import date

    from engine.ledger.conclusions import ConclusionLedger
    from engine.monitor import conclusions as conclusions_module
    from engine.valuation import bank as bank_module
    from engine.valuation.market import MarketContext

    payload = json.loads(
        (ROOT / "data/policies/bank-valuation-v3.0.json").read_text(encoding="utf-8"))
    payload["status"] = "pending_review"
    payload["approved"] = False
    pending_path = tmp_path / "bank-valuation-v3.0-pending.json"
    pending_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    pending_bank = bank_module.load_policy(pending_path)
    monkeypatch.setattr(conclusions_module, "load_bank_policy", lambda path: pending_bank)

    ledger_path = tmp_path / "equity-conclusions.jsonl"
    ledger = ConclusionLedger(ledger_path)
    ledger.append([
        _old_formal("600036", instrument="EQUITY:600036.SH", policy_version="bank-valuation-v2.1"),
        _old_formal("600519", instrument="EQUITY:600519.SH", policy_version="equity-policy-v1.1"),
    ])
    before = len(ledger.load())

    def fake_stock(code: str, **kwargs) -> dict:
        return {
            "record": {
                "instrument_id": "EQUITY:600519.SH", "code": "600519", "snapshot_id": "snap-new",
                "price": 90.0, "price_as_of": "2026-11-17",
                "values": {"pessimistic": 85.0, "base": 110.0, "optimistic": 130.0},
                "grade": {"grade": "A", "margin_of_safety": 0.2}, "status": "complete",
                "trial_conclusion": {"conclusion": "candidate_buy_point",
                                     "thresholds": {"binding_condition_text": "安全边际"}},
                "reason_codes": [],
            },
            "block": {"conclusion": "candidate_buy_point"},
        }

    monkeypatch.setattr(conclusions_module, "load_equity_policy", lambda path: _approved_equity_policy())
    monkeypatch.setattr(conclusions_module, "evaluate_equity", fake_stock)
    monkeypatch.setattr(
        conclusions_module, "effective_sets",
        lambda store=None: {"quality": {"600519"}, "income": set(), "bank": {"600036"}},
    )
    store = MonitoringStore(tmp_path)
    result = conclusions_module.refresh_conclusions(
        market=MarketContext(use_live_quotes=False),
        analysis_date=date(2027, 5, 6),
        ledger_path=ledger_path,
        bank_codes={"600036"},
        store=store,
        now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ),
    )
    rows = ledger.load()
    # 个股照常追加一条；银行一行不加（仍只有原来的两条）。
    assert len(rows) == before + 1
    assert rows[-1]["code"] == "600519"
    assert sum(1 for row in rows if row["code"] == "600036") == 1
    # 规则切换起点：个股写 1 条起点记录（旧记录是别的规则版本），不算「结论变化」。
    assert result["starting"]["equity"]["written"] == 1
    assert result["baseline_changed"] == 1
    assert result["bank_skipped"]["count"] == 1
    assert "待独立审查" in result["bank_skipped"]["reason"]
    assert not any(item["code"] == "600036" for item in result["changes"])
    assert not any("600036" in str(item.get("detail", "")) for item in store.changes())


# --- §1 数据：--refresh-balance 只替换资产负债表，其它表与旧快照保留 -----------
def test_balance_refresh_replaces_one_table_and_keeps_rest(tmp_path):
    pool, old_id = _make_pool(tmp_path, ["600519", "000333"])
    old_pointer = json.loads((pool / "manifest.json").read_text(encoding="utf-8"))
    old_dir = pool / old_pointer["current"]
    source = FakeBalanceSource([
        {"SECURITY_CODE": "600519", "TOTAL_PARENT_EQUITY": 1200,
         "CONTRACT_LIAB": 50, "ADVANCE_RECEIVABLES": 10, "PREPAYMENT": 5,
         "CONTRACT_ASSET": 3, "FINANCE_RECE": 2,
         "NOTE_ACCOUNTS_PAYABLE": 40, "ACCOUNTS_PAYABLE": 30},
        {"SECURITY_CODE": "000333", "TOTAL_PARENT_EQUITY": 1300,
         "CONTRACT_LIAB": 60, "ADVANCE_RECEIVABLES": 0, "PREPAYMENT": 0,
         "CONTRACT_ASSET": 0, "FINANCE_RECE": 0,
         "NOTE_ACCOUNTS_PAYABLE": 0, "ACCOUNTS_PAYABLE": 0},
    ])
    build = build_balance_refresh(
        period="2025-12-31", source=source, pool_dir=pool,
        cache_tables=tmp_path / "cache2", now=datetime(2026, 11, 28, 21, 0, tzinfo=TZ),
    )
    pointer = json.loads((pool / "manifest.json").read_text(encoding="utf-8"))
    assert source.calls == [("balance", "2025-12-31")]
    assert build.snapshot_id != old_id and old_dir.exists() and build.directory.exists()
    assert pointer["current"] == build.directory.name
    assert pointer["earnings_applied"][-1]["kind"] == "balance_refresh"
    manifest = json.loads((build.directory / "manifest.json").read_text(encoding="utf-8"))
    names = [entry["file"] for entry in manifest["tables"]]
    assert names.count("balance-2025-12-31.csv.gz") == 1
    for name in ("balance-2024-12-31.csv.gz", "income-2025-12-31.csv.gz", "cashflow-2025-12-31.csv.gz"):
        assert name in names

    store = BatchStore(build.directory)
    facts = {fact.metric: fact.value for fact in build_snapshot(store, "600519").facts}
    assert facts["equity_parent"] == 1200
    assert facts["contract_liability"] == 50
    assert facts["advance_receipts"] == 10
    assert facts["prepayment"] == 5
    assert facts["contract_asset"] == 3
    assert facts["finance_receivables"] == 2
    assert facts["notes_payable"] == 40 and facts["accounts_payable"] == 30
    # 其它表没有重抓，仍按原值可用。
    assert facts["net_profit_parent"] == 100

    # 旧快照保持原值（只读）。
    old_store = BatchStore(old_dir)
    old_facts = {fact.metric: fact.value for fact in build_snapshot(old_store, "600519").facts}
    assert old_facts["equity_parent"] == 1000


def test_balance_refresh_rejects_non_annual_period(tmp_path):
    pool, _old_id = _make_pool(tmp_path, ["600519"])
    with pytest.raises(ValueError, match="YYYY-12-31"):
        build_balance_refresh(
            period="2025-06-30", source=FakeBalanceSource([]), pool_dir=pool,
            cache_tables=tmp_path / "cache2",
        )


def test_annual_history_reads_new_operating_fields(tmp_path):
    """白名单回归：批量快照 → Snapshot → 年报历史要能读到 7 个经营性科目。

    真实数据上曾漏加白名单，估值读不到这些科目；手算夹具直接构造 AnnualFinancials，
    绕过了 `load_annual_history`，所以没发现。这里从快照夹具走全路。
    修订 1 后这 7 个科目不再参与估值，仍要保留在快照里可读。
    """
    from engine.data.financials_annual import load_annual_history

    pool, _snapshot_id = _make_pool(tmp_path, ["600519"])
    current = json.loads((pool / "manifest.json").read_text(encoding="utf-8"))["current"]
    snapshot = build_snapshot(BatchStore(pool / current), "600519")
    latest = load_annual_history(snapshot).latest
    assert latest is not None and latest.fiscal_year == 2025
    for name, expected in (
        ("contract_liability", 50), ("advance_receipts", 10), ("prepayment", 5),
        ("contract_asset", 3), ("finance_receivables", 2),
        ("notes_payable", 40), ("accounts_payable", 30),
    ):
        assert latest.number(name) == pytest.approx(float(expected)), name


def test_balance_refresh_reports_steps_at_their_start(tmp_path):
    """--refresh-balance 进度：抓取前回调 [2/3]、生成新快照前回调 [3/3]。"""
    pool, _old_id = _make_pool(tmp_path, ["600519"])
    events: list[tuple[str, object]] = []
    build_balance_refresh(
        period="2025-12-31",
        source=FakeBalanceSource([{"SECURITY_CODE": "600519", "TOTAL_PARENT_EQUITY": 1200}]),
        pool_dir=pool, cache_tables=tmp_path / "cache2",
        now=datetime(2026, 11, 28, 21, 0, tzinfo=TZ),
        note=lambda message: events.append(("note", message)),
        on_step=lambda index: events.append(("step", index)),
    )
    steps = [value for kind, value in events if kind == "step"]
    assert steps == [2, 3]
    fetch_note = next(i for i, event in enumerate(events)
                      if event[0] == "note" and str(event[1]).startswith("联网抓取"))
    build_note = next(i for i, event in enumerate(events)
                      if event[0] == "note" and str(event[1]).startswith("生成新快照"))
    step2, step3 = events.index(("step", 2)), events.index(("step", 3))
    assert step2 < fetch_note < step3 < build_note


# --- T18 §3：规则切换起点记录、覆盖对象复核与追加前链校验 -------------------
def _switch_policies():
    from types import SimpleNamespace

    equity = SimpleNamespace(
        policy_id="equity-policy-v2.0", policy_digest="pol-equity",
        status="approved", approved=True, approval_label="已批准",
    )
    bank = {"policy_id": "bank-valuation-v3.0", "status": "approved", "approved": True}
    return equity, bank


def _fake_stock_result(conclusion: str, code: str) -> dict:
    return {
        "record": {
            "instrument_id": f"EQUITY:{code}.SH", "code": code,
            "snapshot_id": f"snap-{code}-{conclusion}",
            "price": 90.0, "price_as_of": "2026-11-17",
            "values": {"pessimistic": 85.0, "base": 110.0, "optimistic": 130.0},
            "grade": {"grade": "A", "margin_of_safety": 0.2}, "status": "complete",
            "trial_conclusion": {
                "conclusion": conclusion,
                "thresholds": {"binding_condition_text": "安全边际"},
            },
            "reason_codes": [],
        },
        "block": {"conclusion": conclusion},
        "name": code,
    }


def _fake_bank_valuation(conclusion: str) -> dict:
    return {
        "code": "600036", "name": "招商银行", "in_bank_pool": True, "in_scope": True,
        "price": 40.0, "price_date": "2026-11-13", "bvps": 46.87,
        "report_date": "2026-09-30", "pb": 0.85, "pb_percentile": 19.8,
        "history_months": 106, "history_end": "2026-10", "dy": 0.047,
        "dy_percentile": 68.9, "reported_roe": 0.1344, "roe_year": 2025,
        "cost_of_equity": 0.079, "growth": 0.02, "fair_pb": 1.94, "theory_price": 90.83,
        "critical": {"is_critical": False, "flips": [], "near": [], "items": [],
                     "threshold": 5.0},
        "conclusion": conclusion, "reasons": [], "reason": "",
        "price_freshness": {"status": "ok", "detail": None},
    }


def _switch_fixture(tmp_path, monkeypatch):
    from engine.monitor import conclusions as module

    equity, bank = _switch_policies()
    answers = {"600519": "candidate_buy_point", "000333": "undetermined", "600036": "wait"}
    monkeypatch.setattr(module, "load_equity_policy", lambda path: equity)
    monkeypatch.setattr(module, "load_bank_policy", lambda path: bank)
    monkeypatch.setattr(
        module, "effective_sets",
        lambda store=None: {"quality": {"600519", "000333"}, "income": set(),
                            "bank": {"600036"}},
    )
    monkeypatch.setattr(
        module, "evaluate_equity",
        lambda code, **kwargs: _fake_stock_result(answers[code], code),
    )
    monkeypatch.setattr(
        module, "bank_valuation_for", lambda code, **kwargs: _fake_bank_valuation(answers[code]),
    )
    from engine.valuation.market import MarketContext

    ledger_path = tmp_path / "equity-conclusions.jsonl"
    store = MonitoringStore(tmp_path)

    def refresh(day: int) -> dict:
        return module.refresh_conclusions(
            market=MarketContext(use_live_quotes=False),
            analysis_date=date(2026, 12, day), ledger_path=ledger_path,
            bank_codes={"600036"}, store=store,
            now=datetime(2026, 12, day, 18, 30, tzinfo=TZ),
        )

    return module, ledger_path, refresh, answers


def test_rule_switch_writes_starting_records_then_only_changes(tmp_path, monkeypatch):
    """夹具（§3）：批准当天写满起点记录；第二天不变不写；某家改判写一条。"""
    module, ledger_path, refresh, answers = _switch_fixture(tmp_path, monkeypatch)
    first = refresh(1)
    rows = ConclusionLedger(ledger_path).load()
    assert len(rows) == 3, "起点记录个数应等于覆盖对象数（2 家个股 + 1 家银行）"
    assert first["starting"]["equity"] == {"objects": 2, "written": 2, "undetermined": 1}
    assert first["starting"]["bank"] == {"objects": 1, "written": 1, "undetermined": 0}
    versions = {row["code"]: row["policy_version"] for row in rows}
    assert versions == {"600519": "equity-policy-v2.0", "000333": "equity-policy-v2.0",
                        "600036": "bank-valuation-v3.0"}
    undetermined = next(row for row in rows if row["code"] == "000333")
    assert undetermined["record_type"] == "start" and undetermined["conclusion"] == "undetermined"
    assert undetermined["reason_codes"] and undetermined["reason"]

    second = refresh(2)
    assert len(ConclusionLedger(ledger_path).load()) == 3 and second["changed"] == 0
    assert second["checked"] == 3 and second["status"] == "unchanged"

    answers["600519"] = "avoid"
    third = refresh(3)
    rows = ConclusionLedger(ledger_path).load()
    assert len(rows) == 4 and third["changed"] == 1
    assert rows[-1]["code"] == "600519" and rows[-1]["conclusion"] == "avoid"
    assert rows[-1]["policy_version"] == "equity-policy-v2.0"


def test_append_refused_when_ledger_chain_broken(tmp_path, monkeypatch):
    """删掉账本最后一行后再追加：链校验拒绝写入，报错，不重写锚点。"""
    module, ledger_path, refresh, answers = _switch_fixture(tmp_path, monkeypatch)
    refresh(1)
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    ledger_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    before = ledger_path.read_text(encoding="utf-8")
    answers["600519"] = "avoid"
    result = refresh(2)
    assert ledger_path.read_text(encoding="utf-8") == before, "链坏了还写入了新行"
    assert result["status"] == "failed"
    assert any("链校验失败" in str(item.get("error")) for item in result["errors"]), result
    assert result["changed"] == 0 and result["baseline_changed"] == 0, "账本没写成却记了变动"


# --- §1 最近 12 个月：抓本期同时抓去年同期（一季报、半年报） -----------------
class FakeRollingSource:
    """按报告期给营收、利润总额与归母净利润的财报夹具。"""

    def __init__(self, revenue: dict[str, float], pretax: dict[str, float]):
        self.revenue = revenue
        self.pretax = pretax

    def fetch_statement(self, statement: str, period: str) -> list[dict]:
        if statement == "income":
            row = {
                "SECURITY_CODE": "600519", "REPORT_DATE": period,
                "TOTAL_OPERATE_INCOME": self.revenue.get(period, 0.0),
                "TOTAL_PROFIT": self.pretax.get(period, 0.0),
                "INCOME_TAX": self.pretax.get(period, 0.0) * 0.25,
                "FINANCE_EXPENSE": 0.0,
                "PARENT_NETPROFIT": self.pretax.get(period, 0.0) * 0.75,
                "NETPROFIT": self.pretax.get(period, 0.0) * 0.75,
            }
            return [row]
        if statement == "balance":
            return [{"SECURITY_CODE": "600519", "TOTAL_PARENT_EQUITY": 1200.0,
                     "REPORT_DATE": period}]
        return [{"SECURITY_CODE": "600519", "NETCASH_OPERATE": 200.0,
                 "REPORT_DATE": period}]


def _rolling_inputs(tmp_path, *, interim_periods, revenues, pretax):
    pool, _old = _make_pool(tmp_path, ["600519"])
    source = FakeRollingSource(revenues, pretax)
    build = build_earnings_snapshot(
        season="2027-annual" if "2026-12-31" in revenues else "2027-interim",
        period="2026-12-31" if "2026-12-31" in revenues else "2027-06-30",
        kind="annual" if "2026-12-31" in revenues else "interim",
        interim_periods=interim_periods, source=source, pool_dir=pool,
        cache_tables=tmp_path / "cache", now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ),
    )
    store = BatchStore(build.directory)
    snapshot = build_snapshot(store, "600519")
    policy = __import__("engine.valuation.policy", fromlist=["load_policy"]).load_policy(
        ROOT / "data/policies" / "equity-policy-v2.0.json")
    history = load_annual_history(snapshot)
    book = build_dividend_book(load_dividend_records(snapshot), as_of=snapshot.as_of)
    inputs = extract_inputs(
        instrument_id=snapshot.instrument_id, snapshot=snapshot, history=history, book=book,
        shares=100.0, price=10.0, base_year=2026, policy=policy,
    )
    return store, inputs


def test_earnings_fetch_prior_year_q1_for_rolling_12m(tmp_path):
    """5/5 同时抓今年一季报与去年一季报：最近 12 个月 ＝ 2026 年报 ＋ 2027Q1 − 2026Q1。"""
    revenues = {"2026-12-31": 1000.0, "2027-03-31": 300.0, "2026-03-31": 250.0}
    pretax = {"2026-12-31": 200.0, "2027-03-31": 60.0, "2026-03-31": 50.0}
    store, inputs = _rolling_inputs(
        tmp_path, interim_periods=("2027-03-31", "2026-03-31"),
        revenues=revenues, pretax=pretax,
    )
    assert store.has_period("600519", "2027-03-31")
    assert store.has_period("600519", "2026-03-31")
    assert inputs.revenue_ttm == pytest.approx(1000.0 + 300.0 - 250.0)
    assert inputs.ebit_ttm == pytest.approx(200.0 + 60.0 - 50.0)
    assert inputs.interim_period == "2027-03-31" and inputs.interim_prior_missing is False


def test_earnings_fetch_prior_year_half_for_rolling_12m(tmp_path):
    """9/5 抓今年半年报与去年半年报（不复用一季报）。"""
    revenues = {"2026-12-31": 1000.0, "2027-06-30": 520.0, "2026-06-30": 480.0}
    pretax = {"2026-12-31": 200.0, "2027-06-30": 100.0, "2026-06-30": 90.0}
    store, inputs = _rolling_inputs(
        tmp_path, interim_periods=("2027-06-30", "2026-06-30"),
        revenues=revenues, pretax=pretax,
    )
    assert store.has_period("600519", "2027-06-30")
    assert inputs.revenue_ttm == pytest.approx(1000.0 + 520.0 - 480.0)
    assert inputs.interim_period == "2027-06-30" and inputs.interim_prior_missing is False


def test_earnings_missing_prior_year_notes_it_on_card(tmp_path):
    """有本期、缺去年同期：卡片写「有 [本期]，缺去年同期，最近 12 个月只用年报」。"""
    from engine.app.input_lines import input_lines

    record = {
        "base_year": 2026,
        "inputs": {
            "ebit_fy": 200.0, "ebit_ttm": None, "tax_rate": 0.25,
            "cash_equivalents": 100.0, "cash_operating_share": 0.02,
            "revenue_ttm": 1000.0, "available_cash": 80.0,
            "roe_5y": 0.12, "roe_ttm": None, "revenue_cagr5": 0.06,
            "ytd_revenue_yoy": None, "interim_period": "2027-03-31",
            "interim_prior_missing": True,
        },
        "two_layer": {"tax": {"statutory": 0.25, "explicit_years": 5}},
    }
    text = "\n".join(input_lines(record))
    assert "今年还没有定期报告" not in text
    assert "有 2027 一季报，缺去年同期，最近 12 个月只用年报" in text


# --- §2 送转股：除权后股本没更新就不给结论；财报季刷新股本后恢复 -------------
def _policy_and_macro():
    from engine.valuation.macro import load_macro_series, resolve_policy_series_file
    from engine.valuation.policy import load_policy

    policy = load_policy(ROOT / "data/policies" / "equity-policy-v2.0.json")
    series = policy.node("discount_rate.risk_free")["series_file"]
    return policy, load_macro_series(resolve_policy_series_file(series, root=ROOT))


def test_stock_undetermined_when_shares_older_than_ex_rights(tmp_path, monkeypatch):
    """10 转 2 后股本日期没更新：个股「无法判断（[日期] 除权，股本未更新）」（新 1-5）。"""
    from engine.data import ex_rights
    from engine.valuation.equity import evaluate_equity

    pool, _old = _make_pool(tmp_path, ["600519"])
    build = _build_annual(pool, tmp_path / "cache", ["600519"])
    path = tmp_path / "ex-rights.jsonl"
    path.write_text(json.dumps({
        "date": "2026-11-20", "code": "600519", "name": "贵州茅台",
        "previous_close": 10.0, "recorded_close": 12.0, "difference": -0.166667,
        "tolerance": 0.01,
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(ex_rights, "EX_RIGHTS_PATH", path)
    policy, macro = _policy_and_macro()
    import engine.valuation.equity as equity_module

    monkeypatch.setattr(equity_module.policy_trace, "batch_reference", lambda batch: {
        "kind": "batch_snapshot", "snapshot_id": str(batch.manifest.get("snapshot_id") or ""),
        "path": "data/pool-valuation/test", "manifest_sha256": "0" * 64})
    monkeypatch.setattr(equity_module.policy_trace, "batch_price_reference", lambda batch: {
        "kind": "batch_price", "snapshot_id": str(batch.manifest.get("snapshot_id") or ""),
        "price_date": "2026-11-13", "path": "data/pool-valuation/price.csv.gz",
        "sha256": "0" * 64})
    result = evaluate_equity(
        "600519", batch=BatchStore(build.directory), policy=policy, macro=macro,
        analysis_date=date(2026, 11, 21), pools=("quality",),
    )
    record = result["record"]
    assert record["status"] == "insufficient_data"
    assert "2026-11-20 除权，股本未更新" in str(record.get("status_reason"))
    assert result["block"]["conclusion"] == "undetermined"


class FakeSharesSource(FakeEarningsSource):
    """在普通财报夹具上多给一份最新股本。"""

    def fetch_shares(self) -> list[dict]:
        return [{
            "code": "600519", "name": "贵州茅台", "end_date": "2027-03-31",
            "total_shares": 120.0,
        }]


def test_earnings_refreshes_shares_and_share_date(tmp_path):
    """财报季刷新股本：总股本与股本日期一起更新，旧股本表不被留两份（新 1-5）。"""
    pool, _old = _make_pool(tmp_path, ["600519"])
    build = build_earnings_snapshot(
        season="2027-annual", period="2026-12-31", kind="annual",
        source=FakeSharesSource(["600519"]), pool_dir=pool,
        cache_tables=tmp_path / "cache", now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ),
    )
    assert build.rows["shares"] == 1
    store = BatchStore(build.directory)
    assert store.shares_for("600519") == pytest.approx(120.0)
    assert store.share_date_for("600519") == "2027-03-31"
    manifest = json.loads((build.directory / "manifest.json").read_text(encoding="utf-8"))
    assert sum(1 for entry in manifest["tables"] if entry["file"] == "shares.csv.gz") == 1


# --- T19-补：XR / DR 当天重抓股本，估值照常；取不到才无法判断 ------------------
def _ex_rights_rows(day: str = "2026-11-16") -> list[dict]:
    return [{"code": "600519", "name": "XR贵州茅台", "price": 10.0,
             "price_date": day, "previous_close": 10.0}]


def _patch_batch_trace(monkeypatch):
    import engine.valuation.equity as equity_module

    monkeypatch.setattr(equity_module.policy_trace, "batch_reference", lambda batch: {
        "kind": "batch_snapshot", "snapshot_id": str(batch.manifest.get("snapshot_id") or ""),
        "path": "data/pool-valuation/test", "manifest_sha256": "0" * 64})
    monkeypatch.setattr(equity_module.policy_trace, "batch_price_reference", lambda batch: {
        "kind": "batch_price", "snapshot_id": str(batch.manifest.get("snapshot_id") or ""),
        "price_date": "2026-11-13", "path": "data/pool-valuation/price.csv.gz",
        "sha256": "0" * 64})


def test_ex_rights_refetch_updates_shares_so_valuation_continues(tmp_path, monkeypatch):
    """XR 开头 → 当天重抓股本 → 个股用新股本与股本日期正常估值（T19-补 第 2 条）。"""
    from engine.data import ex_rights, live_shares
    from engine.monitor.shares_refresh import refresh_ex_rights_shares
    from engine.valuation.equity import evaluate_equity

    pool, _old = _make_pool(tmp_path, ["600519"])
    path = tmp_path / "ex-rights.jsonl"
    rows = _ex_rights_rows()
    ex_rights.detect_and_append(
        rows, price_date="2026-11-16", path=path,
        now=datetime(2026, 11, 16, 18, 30, tzinfo=TZ),
    )
    monkeypatch.setattr(ex_rights, "EX_RIGHTS_PATH", path)
    monkeypatch.setattr(live_shares, "SHARES_UPDATES_PATH", pool / "live" / "shares-updates.jsonl")
    result = refresh_ex_rights_shares(
        ex_rights.detect(rows, price_date="2026-11-16"),
        now=datetime(2026, 11, 16, 18, 30, tzinfo=TZ), source=lambda code: 120.0,
    )
    assert result["status"] == "ok" and result["codes"] == ["600519"]
    store = BatchStore(pool / str(json.loads((pool / "manifest.json").read_text(encoding="utf-8"))["current"]))
    assert store.shares_for("600519") == pytest.approx(120.0)
    assert store.share_date_for("600519") == "2026-11-16"

    _patch_batch_trace(monkeypatch)
    policy, macro = _policy_and_macro()
    result = evaluate_equity(
        "600519", batch=store, policy=policy, macro=macro,
        analysis_date=date(2026, 11, 17), pools=("quality",),
    )
    record = result["record"]
    assert record["shares"] == pytest.approx(120.0)
    assert record.get("ex_rights_date") is None
    assert "除权" not in str(record.get("status_reason") or "")


def test_ex_rights_refetch_failure_keeps_undetermined(tmp_path, monkeypatch):
    """XR 开头但重抓失败：不写股本更新，个股仍「无法判断（[日期] 除权，股本未更新）」。"""
    from engine.data import ex_rights, live_shares
    from engine.monitor.shares_refresh import refresh_ex_rights_shares
    from engine.valuation.equity import evaluate_equity

    pool, _old = _make_pool(tmp_path, ["600519"])
    path = tmp_path / "ex-rights.jsonl"
    rows = _ex_rights_rows()
    ex_rights.detect_and_append(
        rows, price_date="2026-11-16", path=path,
        now=datetime(2026, 11, 16, 18, 30, tzinfo=TZ),
    )
    monkeypatch.setattr(ex_rights, "EX_RIGHTS_PATH", path)
    live_path = pool / "live" / "shares-updates.jsonl"
    monkeypatch.setattr(live_shares, "SHARES_UPDATES_PATH", live_path)

    def broken(code: str) -> float:
        raise RuntimeError("接口超时")

    result = refresh_ex_rights_shares(
        ex_rights.detect(rows, price_date="2026-11-16"),
        now=datetime(2026, 11, 16, 18, 30, tzinfo=TZ), source=broken,
    )
    assert result["status"] == "error" and result["codes"] == []
    assert not live_path.exists()

    store = BatchStore(pool / str(json.loads((pool / "manifest.json").read_text(encoding="utf-8"))["current"]))
    assert store.share_date_for("600519") == "2025-12-31"
    _patch_batch_trace(monkeypatch)
    policy, macro = _policy_and_macro()
    result = evaluate_equity(
        "600519", batch=store, policy=policy, macro=macro,
        analysis_date=date(2026, 11, 17), pools=("quality",),
    )
    record = result["record"]
    assert record["status"] == "insufficient_data"
    assert "2026-11-16 除权，股本未更新" in str(record.get("status_reason"))
    assert result["block"]["conclusion"] == "undetermined"


def test_ex_rights_xd_only_is_not_recorded_and_shares_stay_untouched(tmp_path, monkeypatch):
    """XD 只现金分红：不记除权，也不重抓股本（T19-补 第 1 条）。"""
    from engine.data import ex_rights, live_shares
    from engine.monitor.shares_refresh import refresh_ex_rights_shares

    pool, _old = _make_pool(tmp_path, ["600519"])
    rows = [{"code": "600519", "name": "XD贵州茅台", "price": 9.0,
             "price_date": "2026-11-16", "previous_close": 10.0}]
    records = ex_rights.detect(rows, price_date="2026-11-16")
    assert records == []
    live_path = pool / "live" / "shares-updates.jsonl"
    monkeypatch.setattr(live_shares, "SHARES_UPDATES_PATH", live_path)
    result = refresh_ex_rights_shares(records, now=datetime(2026, 11, 16, 18, 30, tzinfo=TZ))
    assert result["status"] == "skipped"
    assert not live_path.exists()


def test_earnings_share_refresh_wins_over_older_live_update(tmp_path, monkeypatch):
    """财报季刷新后的股本日期更晚：批量快照的股本优先于旧的除权重抓记录。"""
    from engine.data import live_shares

    pool, _old = _make_pool(tmp_path, ["600519"])
    monkeypatch.setattr(live_shares, "SHARES_UPDATES_PATH", pool / "live" / "shares-updates.jsonl")
    live_shares.append([{
        "code": "600519", "total_shares": 90.0, "shares_date": "2026-11-16",
        "source": "test", "fetched_at": "2026-11-16T18:30:00+08:00",
    }])
    build = build_earnings_snapshot(
        season="2027-annual", period="2026-12-31", kind="annual",
        source=FakeSharesSource(["600519"]), pool_dir=pool,
        cache_tables=tmp_path / "cache", now=datetime(2027, 5, 6, 18, 30, tzinfo=TZ),
    )
    store = BatchStore(build.directory)
    assert store.shares_for("600519") == pytest.approx(120.0)
    assert store.share_date_for("600519") == "2027-03-31"
