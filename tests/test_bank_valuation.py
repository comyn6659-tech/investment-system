"""银行专用估值 v2.1 测试：公式、政策、历史位置口径、银行池与非银行池卡片口径。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.app.bank_cards import bank_indicator, bank_inputs, bank_ownership
from engine.app.formatting import BANK_VALUATION_REVIEW_NOTE, AVOID_REVIEW_NOTE
from engine.app.service import AskService
from engine.data import launchd
from engine.pools.tables import read_table

ROOT = Path(__file__).resolve().parent.parent


# --- 银行估值 v2.1（公式、政策、历史位置） ---------------------------------
def _bank_v2_fixture():
    from engine.valuation.bank import BankValuationInputs, load_policy, value_bank
    from engine.valuation.policy import load_policy as load_equity_policy
    from engine.valuation.macro import load_macro_series

    policy = load_policy()
    equity_policy = load_equity_policy("data/policies/equity-policy-v1.1.json")
    macro = load_macro_series(Path(equity_policy.node("discount_rate.risk_free")["series_file"]))
    rows = {row["code"]: row for row in read_table(Path("data/bank-pool/valuation-v2/inputs.csv.gz"))}
    pool_codes = {"600036", "601398", "601166"}
    inputs = {code: BankValuationInputs.from_row(rows[code], in_bank_pool=code in pool_codes)
              for code in ("600036", "601398", "601166")}
    return policy, equity_policy, macro, inputs, value_bank


@pytest.mark.parametrize(("code", "roe", "decline_to", "optimistic", "bvps", "conclusion", "binding"), [
    ("600036", 0.1344, 0.0982, (0.1449 + 0.1622 + 0.1344) / 3, 46.867733, "candidate_buy_point", "pessimistic_value"),
    ("601166", 0.0915, 0.0445, (0.1064 + 0.0989 + 0.0915) / 3, 40.20864, "wait", None),
])
def test_bank_hand_calculation_with_roe_decline(code, roe, decline_to, optimistic, bvps, conclusion, binding):
    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs[code], policy, equity_policy, macro)
    assert abs(out["roe"]["base"] - roe) < 1e-12
    assert abs(out["decline_extrapolated"] - decline_to) < 1e-12
    assert abs(out["roe"]["pessimistic"] - decline_to) < 1e-12
    assert abs(out["roe"]["optimistic"] - optimistic) < 1e-12
    k = out["risk_free"] + out["equity_risk_premium"] + 0.02
    expected = {
        "pessimistic": bvps * (decline_to - 0.015) / (k - 0.015),
        "base": bvps * (roe - 0.02) / (k - 0.02),
        "optimistic": bvps * (optimistic - 0.025) / (k - 0.025),
    }
    for name, value in expected.items():
        assert abs(out["values"][name] - value) < 0.02, name
    assert out["conclusion"] == conclusion
    if binding:
        assert out["binding_condition"] == binding


def test_bank_implicit_return_and_card_line(monkeypatch):
    from engine.data import quotes

    policy, equity_policy, macro, inputs, value_bank = _bank_v2_fixture()
    out = value_bank(inputs["600036"], policy, equity_policy, macro)
    expected = 0.02 + (0.1344 - 0.02) / (42.93 / 46.867733)
    assert abs(out["implicit_return"] - expected) < 1e-12
    assert abs(out["implicit_return_vs_k"] - (expected - out["cost_of_equity"])) < 1e-12
    # 固定 2026-11-13 收盘价，避免每日行情推进改变卡片回归数字
    monkeypatch.setattr(quotes, "latest_snapshot", lambda: {
        "price_date": "2026-11-13",
        "rows": [{"code": "600036", "name": "招商银行", "price": 42.93,
                  "price_date": "2026-11-13", "previous_close": 42.80}],
    })
    text = AskService(allow_update=False, write_ledger=False).ask("招商银行怎么样").markdown
    assert "隐含长期回报率：约 14.5%" in text
    assert "描述性，不参与结论" in text


def test_bank_policy_is_approved_and_every_parameter_has_basis():
    policy = json.loads((ROOT / "data" / "policies" / "bank-valuation-v2.1.json").read_text(encoding="utf-8"))
    assert policy["status"] == "approved" and policy["approved"] is True
    approval = policy["approval"]
    assert (approval["approved_at"], approval["next_review"]) == ("2026-11-14", "2027-05-31")
    assert "决策④" in approval["decision"] and policy["known_gaps"] and policy["remediation"]
    for name, node in policy["parameters"].items():
        assert "basis" in node, name
    parameters = policy["parameters"]
    assert parameters["roe_base"]["mode"] == "min_latest_3y_5y"
    assert parameters["roe_pessimistic"]["mode"] == "min5y_deduction_or_decline_extrapolation"
    assert parameters["roe_optimistic"]["mode"] == "3y_avg"
    assert parameters["implicit_return"]["growth"] == 0.02 and policy["method"]["formula"]


def test_bank_history_position_uses_same_source(card):
    manifest = json.loads((ROOT / "data" / "bank-pool" / "valuation-v2" / "manifest.json").read_text(encoding="utf-8"))
    assert any("value_analysis" in source for source in manifest["sources"])
    assert any("dividend" in source for source in manifest["sources"]) and "同源" in manifest["tables"][1]["definition_note"]
    inputs = read_table(ROOT / "data" / "bank-pool" / "valuation-v2" / "inputs.csv.gz")
    ok = [row for row in inputs if row["history_status"] == "ok"]
    assert ok and all(int(float(row["history_months"])) >= 60 and row["history_start"] and row["history_end"] for row in ok)
    text = card("招商银行怎么样").markdown
    for word in ("市净率处于近 10 年", "股息率处于", "东方财富市场市净率", "未做换算"):
        assert word in text, word
    assert "不足 5 年" in card("兰州银行怎么样").markdown


def test_all_in_scope_banks_have_indicator_and_ownership(service):
    checked = 0
    for code, row in bank_inputs(service).items():
        if str(row.get("in_scope")) != "True":
            continue
        checked += 1
        indicator = bank_indicator(service, code)
        for key in ("npl_ratio", "provision_coverage", "core_tier1_ratio"):
            assert indicator.get(key) not in (None, ""), (code, key)
        assert bank_ownership(service, code), code
    assert checked > 0


# --- 允许的输出变化：复核提示与定时任务实际状态 ----------------------------
def test_review_notes_and_launchd_status(card):
    bank = card("招商银行怎么样").markdown
    assert f"提示：{BANK_VALUATION_REVIEW_NOTE}。" in bank
    for question in ("平安银行怎么样", "兰州银行怎么样"):
        assert BANK_VALUATION_REVIEW_NOTE not in card(question).markdown
    overview = card("现在有哪些候选买点").markdown
    bank_lines = [line for line in overview.splitlines() if line.startswith("- 600036 招商银行")]
    assert bank_lines and all(BANK_VALUATION_REVIEW_NOTE in line for line in bank_lines)

    avoid = card("杰克科技怎么样").markdown
    assert "**结论：回避**" in avoid
    assert f"提示：{AVOID_REVIEW_NOTE}。" in avoid
    for question in ("贵州茅台怎么样", "招商银行怎么样"):
        assert AVOID_REVIEW_NOTE not in card(question).markdown

    status = card("数据状态").markdown
    assert "每日定时任务需股东手动安装一次" not in status
    state = launchd.check_launchd(ROOT)["status"]  # 按本机实际安装状态显示
    expected = {"ok": "已安装且路径正确", "missing": "未安装", "mismatch": "路径不对", "invalid": "路径不对"}[state]
    assert f"每日定时任务：{expected}" in status


