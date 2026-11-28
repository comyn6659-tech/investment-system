"""T15-§4a 银行 v2.3 核心测试：k 锚定反解、最差年下限、缺锚定、价格过期与账本开关（全部离线）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from engine.ledger.records import bank_formal_enabled, record_bank
from engine.valuation import bank as bank_module
from engine.valuation import bank_anchor
from engine.valuation.bank_anchor import KAnchorError, anchor_payload, load_anchor
from engine.valuation.bank_value import implied_cost, value_at

ROOT = Path(__file__).resolve().parent.parent
YEARS = tuple(range(2016, 2026))


def _cycle_rows(code: str, *, roe_pct: float, eps: float = 1.0) -> list[dict[str, str]]:
    """10 年周期夹具：损失率 10/110 → 正常化不改变 ROE，基准 ROE ＝ 报告 ROE。"""
    return [
        {
            "code": code, "fiscal_year": str(year), "impairment_loss": "10",
            "operate_profit": "100", "eps_basic": str(eps), "weighted_roe": str(roe_pct),
            "gross_loans": "1000", "loan_provision_ratio": "2",
        }
        for year in YEARS
    ]


def _anchor_case() -> tuple[list[dict[str, str]], dict[str, dict[int, float]]]:
    """两家银行、10 个年末：市净率 1 倍时隐含 k 等于当年 ROE（10% 与 12%），中位数 11%。"""
    rows = _cycle_rows("000001", roe_pct=10.0) + _cycle_rows("600036", roe_pct=12.0)
    closes = {
        "000001": {year: 10.0 for year in YEARS},
        "600036": {year: 1.0 / 0.12 for year in YEARS},
    }
    return rows, closes


def test_implied_cost_is_inverse_of_value_formula_and_clips_out_of_range():
    """反解 k 代回正式公式等于市净率；解在区间之外时取下限/上限。"""
    for roe in (0.10, 0.12):
        k = implied_cost(1.0, roe, 0.02, 10, low=0.021, high=1.0)
        assert k == pytest.approx(roe, abs=1e-6)
        assert value_at(1.0, roe, k, 0.02, 10) == pytest.approx(1.0, abs=1e-6)
    # 股价高于「k 取下限时的模型价值」→ 隐含 k 低于可解区间，按原型取 2.1%。
    assert implied_cost(5.0, 0.10, 0.02, 10, low=0.021, high=1.0) == pytest.approx(0.021)
    # 股价低于「k 取上限时的模型价值」→ 隐含 k 高于可解区间，取上限。
    assert implied_cost(0.001, 0.10, 0.02, 10, low=0.021, high=1.0) == pytest.approx(1.0)


def test_anchor_payload_median_and_yearly_medians():
    rows, closes = _anchor_case()
    payload = anchor_payload(
        rows, closes, g=0.02, years=10, window_years=10, min_years=7,
        k_range=(0.021, 1.0), fetched_at="2026-11-28",
    )
    assert payload["sample_count"] == 20
    assert payload["anchor"] == pytest.approx(0.11)
    assert payload["quartiles"] == [pytest.approx(0.10), pytest.approx(0.12)]
    assert set(payload["yearly_medians"]) == {str(year) for year in YEARS}
    assert all(value == pytest.approx(0.11) for value in payload["yearly_medians"].values())
    assert payload["sample_years"] == [2016, 2025]
    assert payload["fetched_at"] == "2026-11-28"
    assert "基准 ROE 口径" in payload["method"]
    assert "klt=103" in payload["price_source"]


def test_refresh_writes_anchor_and_reports_progress(tmp_path, monkeypatch):
    rows, closes = _anchor_case()
    target = tmp_path / "k-anchor.json"
    fetches: list[str] = []
    notes: list[str] = []

    def fake_fetch(code, years, *, get=None, timeout=60):
        fetches.append(code)
        return dict(closes[code])

    monkeypatch.setattr(bank_anchor, "K_ANCHOR_PATH", target)
    monkeypatch.setattr(bank_anchor, "read_table", lambda path: list(rows))
    monkeypatch.setattr(bank_anchor, "fetch_year_end_closes", fake_fetch)
    result = bank_anchor.refresh_k_anchor(
        policy=bank_module.load_policy(), note=notes.append,
    )

    assert sorted(fetches) == ["000001", "600036"]
    assert result["file"] == str(target) and target.exists()
    assert result["anchor"] == pytest.approx(0.11) and result["sample_count"] == 20
    assert load_anchor(target)["anchor"] == pytest.approx(0.11)
    for word in ("银行名单", "月 K 1/2", "月 K 2/2", "反解隐含 k", "写锚定文件"):
        assert any(word in line for line in notes), word


def test_refresh_aborts_without_writing_when_a_bank_fails(tmp_path, monkeypatch):
    rows, closes = _anchor_case()
    target = tmp_path / "k-anchor.json"

    def failing_fetch(code, years, *, get=None, timeout=60):
        if code == "600036":
            raise RuntimeError("接口超时")
        return dict(closes[code])

    monkeypatch.setattr(bank_anchor, "K_ANCHOR_PATH", target)
    monkeypatch.setattr(bank_anchor, "read_table", lambda path: list(rows))
    monkeypatch.setattr(bank_anchor, "fetch_year_end_closes", failing_fetch)
    with pytest.raises(KAnchorError, match="未写 k 锚定文件"):
        bank_anchor.refresh_k_anchor(policy=bank_module.load_policy(), note=lambda line: None)
    assert not target.exists()


def test_committed_k_anchor_matches_draft():
    payload = load_anchor(ROOT / "data/bank-pool/k-anchor.json")
    assert payload is not None
    assert payload["anchor"] == pytest.approx(0.1537, abs=1e-9)
    assert payload["sample_count"] == 359
    low, high = payload["quartiles"]
    assert 0.11 < low < 0.13 and 0.17 < high < 0.19
    assert sorted(payload["yearly_medians"]) == [str(year) for year in YEARS]
    assert payload["sample_years"] == [2016, 2025]
    assert "东方财富月 K" in payload["price_source"]
    assert "报告 ROE 口径" in payload["caliber_note"]


def test_load_anchor_missing_returns_none_and_broken_file_raises(tmp_path):
    assert load_anchor(tmp_path / "missing.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(KAnchorError):
        load_anchor(broken)
    broken.write_text('{"anchor": 0.15}', encoding="utf-8")
    with pytest.raises(KAnchorError, match="缺字段"):
        load_anchor(broken)
    broken.write_text('{"anchor": 1.5}', encoding="utf-8")
    with pytest.raises(KAnchorError, match="anchor 非法"):
        load_anchor(broken)


def test_missing_k_anchor_makes_all_banks_undetermined(monkeypatch):
    monkeypatch.setattr(bank_module, "load_anchor", lambda: None)
    rows = bank_module.valuation_rows()
    assert len(rows) == 42
    for row in rows:
        assert row["cost_of_equity"] is None and row["k_anchor"] is None
        assert row["conclusion"] == "undetermined"
        assert bank_module.MISSING_ANCHOR_REASON in row["reasons"]
        assert all(value is None for value in row["values"].values())
        assert row["critical"]["items"] == []


def test_stale_price_makes_all_banks_undetermined_with_reason():
    rows = bank_module.valuation_rows(analysis_date=date(2026, 11, 28))
    assert len(rows) == 42
    for row in rows:
        assert row["price_freshness"]["status"] == "stale"
        assert "行情过期（2026-11-13）" in row["reasons"]
        assert row["conclusion"] == "undetermined"
    complete = next(row for row in rows if row["data_complete"] and row["in_bank_pool"])
    assert complete["values"]["base"] is not None  # 数字照算，只是不给结论


def test_price_freshness_same_three_trading_day_rule():
    fresh = bank_module.valuation_for("600036", analysis_date=date(2026, 11, 16))
    boundary = bank_module.valuation_for("600036", analysis_date=date(2026, 11, 18))
    stale = bank_module.valuation_for("600036", analysis_date=date(2026, 11, 19))
    assert fresh["price_freshness"] == {
        "status": "ok", "detail": None, "elapsed": 1, "limit": 3,
    }
    assert boundary["price_freshness"]["status"] == "ok"  # 13 日之后 3 个交易日仍可用
    assert stale["price_freshness"]["status"] == "stale"
    assert "行情过期（2026-11-13）" in stale["reasons"]


def test_valuation_rows_accepts_same_day_quotes():
    rows = bank_module.valuation_rows(
        lambda code: {"price": 999.0, "price_date": "2026-11-14"},
        analysis_date=date(2026, 11, 14),
    )
    assert all(row["price"] == 999.0 for row in rows)
    pool = [row for row in rows if row["in_bank_pool"]]
    assert pool and all(row["conclusion"] == "avoid" for row in pool)


def test_card_writes_missing_anchor_reason(service, monkeypatch):
    """缺 k-anchor.json：银行卡照常给数字区，但结论无法判断并写要先跑的取数命令。"""
    monkeypatch.setattr(bank_module, "load_anchor", lambda: None)
    text = service.ask("招商银行怎么样").markdown
    assert "缺资金成本锚定" in text
    assert "./update --bank-k-anchor" in text
    assert "资金成本 k：缺资金成本锚定，先跑 ./update --bank-k-anchor" in text


def test_bank_formal_ledger_is_disabled_while_pending_review(tmp_path):
    assert bank_formal_enabled() is False
    valuation = bank_module.valuation_for("600036")
    outcome = record_bank(
        valuation,
        ledger_path=tmp_path / "bank-conclusions.jsonl",
        analysis_date="2026-11-14",
        price_date="2026-11-13",
    )
    assert outcome["status"] == "skipped"
    assert "未批准" in outcome["reason"]
    assert not (tmp_path / "bank-conclusions.jsonl").exists()
