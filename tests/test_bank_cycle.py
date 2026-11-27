"""银行周期表取数（T11a）：全部离线，用假接口夹具，不联网。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from engine.clock import TZ
from engine.data import bank_cycle
from engine.pools.tables import read_table, write_table

CLOCK = datetime(2026, 11, 14, 12, 30, tzinfo=TZ)
CODES = ("000001", "600036")


def _income(year, *, credit=5.0, asset=None, op=1000.0, tax=200.0, profit=700.0):
    return {
        "REPORT_DATE": f"{year}-12-31 00:00:00",
        "CREDIT_IMPAIRMENT_LOSS": credit,
        "ASSET_IMPAIRMENT_LOSS": asset,
        "OPERATE_PROFIT": op,
        "INCOME_TAX": tax,
        "PARENT_NETPROFIT": profit,
    }


def _balance(year, *, loan_advance=8000.0, preferred=0.0, perpetual=0.0):
    return {
        "REPORT_DATE": f"{year}-12-31 00:00:00",
        "LOAN_ADVANCE": loan_advance,
        "PREFERRED_SHARES": preferred,
        "PERPETUAL_BOND": perpetual,
    }


def _indicator(year, *, gross=10000.0, npl=100.0, overdue=110.0, ratio=2.5, eps=1.5, roe=11.0):
    return {
        "REPORT_DATE": f"{year}-12-31 00:00:00",
        "GROSSLOANS": gross,
        "NON_PERFORMING_LOAN": npl,
        "OVERDUE_LOANS": overdue,
        "LOAN_PROVISION_RATIO": ratio,
        "EPSJB": eps,
        "ROEJQ": roe,
    }


class FakeApi:
    """假接口：按 URL 分派并记录每次请求的参数，方便断言只抓了缺的年份。

    `max_dates` 用来模拟 F10 年度报表接口的实测行为：一次最多返回最近 5 个日期。
    """

    def __init__(self, *, income, balance, indicator, max_dates=None):
        self.income = income
        self.balance = balance
        self.indicator = indicator
        self.max_dates = max_dates
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, params, *, timeout=30):
        self.calls.append((url, dict(params)))
        if params.get("reportName") == "RPT_F10_FINANCE_MAINFINADATA":
            return {"result": {"data": [self.indicator[year] for year in sorted(self.indicator)]}}
        table = self.income if str(url).endswith("lrbAjaxNew") else self.balance
        wanted = sorted(int(item[:4]) for item in str(params["dates"]).split(","))
        if self.max_dates is not None:
            wanted = sorted(wanted, reverse=True)[: self.max_dates]
        return {"data": [table[year] for year in wanted if year in table]}


def _api(years) -> FakeApi:
    return FakeApi(
        income={year: _income(year) for year in years},
        balance={year: _balance(year) for year in years},
        indicator={year: _indicator(year) for year in years},
    )


def _bank_dir(tmp_path: Path, *, codes=CODES) -> Path:
    """临时 bank-pool：只有估值输入名单（决定抓哪些银行）。"""
    directory = tmp_path / "bank-pool"
    directory.mkdir()
    write_table(
        directory / "valuation-inputs.csv.gz",
        [{"code": code, "name": code} for code in codes],
        ["code", "name"],
        metadata={"kind": "bank_valuation_inputs"},
    )
    return directory


def _old_rows(years, *, codes=CODES, value="1.0") -> list[dict]:
    """表里已取到数据的旧行：关键列都填上标记值，用来检查不被覆盖。"""
    rows = []
    for code in codes:
        for year in years:
            row = {column: "" for column in bank_cycle.COLUMNS}
            row.update({"code": code, "fiscal_year": str(year)})
            row.update({column: value for column in bank_cycle.REQUIRED_COLUMNS})
            rows.append(row)
    return rows


def _blank_rows(years, *, codes=CODES) -> list[dict]:
    """上次留下的空行：主要指标有数，利润表/资产负债表全空（接口只回 5 个日期那次）。"""
    rows = []
    for code in codes:
        for year in years:
            row = {column: "" for column in bank_cycle.COLUMNS}
            row.update(
                {
                    "code": code,
                    "fiscal_year": str(year),
                    "gross_loans": "10000.0",
                    "npl": "100.0",
                    "overdue_loans": "110.0",
                    "loan_provision_ratio": "2.5",
                    "missing": f"impairment_loss：未取到 {year} 年报利润表",
                }
            )
            rows.append(row)
    return rows


def test_impairment_takes_credit_item_first_when_both_given():
    """两个科目都有值时取信用减值损失；实际科目写进 impairment_item。"""
    income = {2020: _income(2020, credit=5.0, asset=4.0)}
    row = bank_cycle.collect_rows(
        "000001", [2020], get=FakeApi(income=income, balance={}, indicator={})
    )[0]
    assert (row["impairment_item"], float(row["impairment_loss"])) == (
        "CREDIT_IMPAIRMENT_LOSS", 5.0
    )


def test_impairment_uses_credit_item_in_2018_when_early_adopter():
    """2018 年提前执行新准则的银行只给 CREDIT_IMPAIRMENT_LOSS（平安、招商等 14 家）。"""
    income = {2018: _income(2018, credit=6.0, asset=None)}
    row = bank_cycle.collect_rows(
        "000001", [2018], get=FakeApi(income=income, balance={}, indicator={})
    )[0]
    assert (row["impairment_item"], float(row["impairment_loss"])) == (
        "CREDIT_IMPAIRMENT_LOSS", 6.0
    )


def test_impairment_uses_asset_item_in_2020_when_only_asset_given():
    """2020 年只给 ASSET_IMPAIRMENT_LOSS 的银行（如工商银行 2019–2022）也要取到。"""
    income = {2020: _income(2020, credit=None, asset=4.0)}
    row = bank_cycle.collect_rows(
        "601398", [2020], get=FakeApi(income=income, balance={}, indicator={})
    )[0]
    assert (row["impairment_item"], float(row["impairment_loss"])) == (
        "ASSET_IMPAIRMENT_LOSS", 4.0
    )


def test_impairment_blank_when_neither_item_given():
    income = {2020: _income(2020, credit=None, asset=None)}
    row = bank_cycle.collect_rows(
        "601398", [2020], get=FakeApi(income=income, balance={}, indicator={})
    )[0]
    assert row["impairment_loss"] == "" and row["impairment_item"] == ""
    assert (
        "impairment_loss：接口未返回 CREDIT_IMPAIRMENT_LOSS / ASSET_IMPAIRMENT_LOSS"
        in row["missing"]
    )


def test_rows_carry_annual_metrics_and_order():
    rows = bank_cycle.collect_rows("000001", [2020, 2018], get=_api([2020, 2018]))
    by_year = {row["fiscal_year"]: row for row in rows}
    assert list(by_year) == ["2020", "2018"]  # 新的年份排在前面
    assert by_year["2020"]["impairment_item"] == "CREDIT_IMPAIRMENT_LOSS"
    assert float(by_year["2020"]["impairment_loss"]) == 5.0
    assert by_year["2020"]["missing"] == ""
    assert (by_year["2020"]["gross_loans"], by_year["2020"]["npl"]) == (10000.0, 100.0)
    assert (by_year["2020"]["overdue_loans"], by_year["2020"]["loan_provision_ratio"]) == (
        110.0, 2.5
    )
    assert (float(by_year["2020"]["eps_basic"]), float(by_year["2020"]["weighted_roe"])) == (
        1.5, 11.0
    )
    assert float(by_year["2020"]["preferred_shares"]) == 0.0


def test_indicator_request_asks_for_eps_and_weighted_roe():
    """v2.2 修订 3 要用 EPSJB、ROEJQ；两列都从已在用的主要指标接口取。"""
    api = _api([2025])
    bank_cycle.collect_rows("000001", [2025], get=api)
    columns = next(
        params["columns"] for _url, params in api.calls
        if params.get("reportName") == "RPT_F10_FINANCE_MAINFINADATA"
    )
    assert "EPSJB" in columns and "ROEJQ" in columns
    assert "eps_basic" in bank_cycle.REQUIRED_COLUMNS
    # 加权 ROE 只用于趋势外推，取不到不算缺（不触发整年重抓）。
    assert "weighted_roe" not in bank_cycle.REQUIRED_COLUMNS


def test_statements_are_requested_in_batches_of_five_dates():
    """接口一次只回最近 5 个日期（实测）；11 个年报要分 3 批，否则 2015–2020 全空。"""
    years = list(range(2015, 2026))
    api = FakeApi(
        income={year: _income(year) for year in years},
        balance={year: _balance(year) for year in years},
        indicator={year: _indicator(year) for year in years},
        max_dates=5,
    )
    rows = bank_cycle.collect_rows("000001", years, get=api)
    assert sorted(int(row["fiscal_year"]) for row in rows) == years
    assert all(
        row["impairment_loss"] != "" and row["loan_advance"] != "" and row["operate_profit"] != ""
        for row in rows
    )
    statement_calls = [params for _url, params in api.calls if "dates" in params]
    assert len(statement_calls) == 6  # 利润表 3 批 + 资产负债表 3 批
    assert all(len(str(params["dates"]).split(",")) <= 5 for params in statement_calls)


def test_missing_cells_stay_blank_with_reason_and_are_not_filled():
    income = {2020: {"REPORT_DATE": "2020-12-31 00:00:00", "CREDIT_IMPAIRMENT_LOSS": 5.0}}
    row = bank_cycle.collect_rows(
        "600000", [2020], get=FakeApi(income=income, balance={}, indicator={})
    )[0]
    assert row["impairment_loss"] == 5.0
    assert row["operate_profit"] == ""
    assert row["gross_loans"] == "" and row["preferred_shares"] == ""
    assert "operate_profit：接口未返回 OPERATE_PROFIT" in row["missing"]
    assert "preferred_shares：未取到 2020 年报资产负债表" in row["missing"]
    assert "gross_loans：未取到 2020 年主要指标" in row["missing"]


def test_update_appends_only_new_years_and_keeps_old_rows(tmp_path):
    directory = _bank_dir(tmp_path)
    write_table(
        directory / "credit-cycle.csv.gz",
        _old_rows(range(2015, 2025)),
        bank_cycle.COLUMNS,
        metadata={"kind": "bank_credit_cycle"},
    )
    api = _api([2025])
    result = bank_cycle.update_credit_cycle(bank_dir=directory, now=CLOCK, get=api)
    assert (result["rows_added"], result["rows_filled"], result["written"]) == (2, 0, True)
    requested = {params["dates"] for _url, params in api.calls if "dates" in params}
    assert requested == {"2025-12-31"}  # 已有年份不再请求
    rows = read_table(directory / "credit-cycle.csv.gz")
    assert len(rows) == 22
    assert {(row["code"], row["fiscal_year"]) for row in rows} >= {
        ("000001", "2025"), ("000001", "2024"), ("600036", "2025")
    }
    kept = [row for row in rows if row["fiscal_year"] == "2024"]
    assert [row["impairment_loss"] for row in kept] == ["1.0", "1.0"]  # 旧行原样保留
    meta = json.loads((directory / "credit-cycle.csv.gz.meta.json").read_text(encoding="utf-8"))
    assert meta["kind"] == "bank_credit_cycle" and meta["rows"] == 22
    assert meta["failures"] == {} and meta["fetched_at"] == CLOCK.isoformat(timespec="seconds")

    quiet = FakeApi(income={}, balance={}, indicator={})
    again = bank_cycle.update_credit_cycle(bank_dir=directory, now=CLOCK, get=quiet)
    assert (again["rows_added"], again["written"], quiet.calls) == (0, False, [])


def test_old_blank_years_are_refetched_and_filled(tmp_path):
    """重跑要把上次只取到 5 年的空行补上，已取到数据的年份不动。"""
    directory = _bank_dir(tmp_path)
    write_table(
        directory / "credit-cycle.csv.gz",
        _blank_rows(range(2015, 2021)) + _old_rows(range(2021, 2026)),
        bank_cycle.COLUMNS,
        metadata={"kind": "bank_credit_cycle"},
    )
    api = FakeApi(
        income={year: _income(year) for year in range(2015, 2026)},
        balance={year: _balance(year) for year in range(2015, 2026)},
        indicator={year: _indicator(year) for year in range(2015, 2026)},
        max_dates=5,
    )
    result = bank_cycle.update_credit_cycle(bank_dir=directory, now=CLOCK, get=api)
    assert (result["rows_added"], result["rows_filled"]) == (12, 12)  # 2 家 × 6 个空行
    requested = {params["dates"] for _url, params in api.calls if "dates" in params}
    assert requested == {
        "2015-12-31,2016-12-31,2017-12-31,2018-12-31,2019-12-31",
        "2020-12-31",
    }
    rows = read_table(directory / "credit-cycle.csv.gz")
    assert len(rows) == 22
    for row in rows:
        assert row["impairment_loss"] != "" and row["loan_advance"] != ""
        assert row["missing"] == ""
    filled = [row for row in rows if row["fiscal_year"] == "2016"]
    assert [float(row["impairment_loss"]) for row in filled] == [5.0, 5.0]  # 优先取信用减值
    kept = [row for row in rows if row["fiscal_year"] == "2024"]
    assert [row["impairment_loss"] for row in kept] == ["1.0", "1.0"]  # 已有数据的行不动


def test_preferred_and_perpetual_blanks_do_not_trigger_refetch(tmp_path):
    """优先股、永续债取不到不算缺（v2.2 不用这两列），不应每次都重抓。"""
    directory = _bank_dir(tmp_path)
    rows = _old_rows(range(2015, 2026))  # 关键列齐全，优先股/永续债留空
    write_table(directory / "credit-cycle.csv.gz", rows, bank_cycle.COLUMNS,
                metadata={"kind": "bank_credit_cycle"})
    api = FakeApi(income={}, balance={}, indicator={})
    result = bank_cycle.update_credit_cycle(bank_dir=directory, now=CLOCK, get=api)
    assert (result["rows_added"], result["written"], api.calls) == (0, False, [])


def test_failure_is_recorded_and_not_filled(tmp_path):
    directory = _bank_dir(tmp_path)
    api = _api([2025])

    def get(url, params, *, timeout=30):
        if params.get("code") == "SZ000001":
            raise RuntimeError("对端限流 429")
        return api(url, params, timeout=timeout)

    result = bank_cycle.update_credit_cycle(bank_dir=directory, now=CLOCK, get=get)
    assert result["failures"] == {"000001": "RuntimeError: 对端限流 429"}
    assert result["rows_added"] == 11  # 只有 600036 的 11 个年报
    rows = read_table(directory / "credit-cycle.csv.gz")
    assert [row for row in rows if row["code"] == "000001"] == []  # 不写占位行
    assert {row["fiscal_year"] for row in rows if row["code"] == "600036"} == {
        str(year) for year in range(2015, 2026)
    }
    meta = json.loads((directory / "credit-cycle.csv.gz.meta.json").read_text(encoding="utf-8"))
    assert meta["failures"] == {"000001": "RuntimeError: 对端限流 429"}


def test_rows_missing_only_impairment_are_refetched_and_filled(tmp_path):
    """只缺 impairment_loss 的行也算没取到：重跑会补上，并按年选实际科目。"""
    directory = _bank_dir(tmp_path, codes=("000001", "601398"))
    rows = _old_rows(range(2015, 2026), codes=("000001", "601398"))
    for row in rows:
        row["impairment_loss"] = ""
    write_table(directory / "credit-cycle.csv.gz", rows, bank_cycle.COLUMNS,
                metadata={"kind": "bank_credit_cycle"})
    income = {year: _income(year) for year in range(2015, 2026)}
    income[2018] = _income(2018, credit=6.0, asset=None)   # 提前执行新准则的银行
    income[2020] = _income(2020, credit=None, asset=4.0)   # 仍报资产减值的银行
    api = FakeApi(
        income=income,
        balance={year: _balance(year) for year in range(2015, 2026)},
        indicator={year: _indicator(year) for year in range(2015, 2026)},
    )
    result = bank_cycle.update_credit_cycle(bank_dir=directory, now=CLOCK, get=api)
    assert (result["rows_added"], result["rows_filled"]) == (22, 22)
    by_key = {
        (row["code"], row["fiscal_year"]): row
        for row in read_table(directory / "credit-cycle.csv.gz")
    }
    assert (by_key[("000001", "2018")]["impairment_item"],
            float(by_key[("000001", "2018")]["impairment_loss"])) == (
                "CREDIT_IMPAIRMENT_LOSS", 6.0)
    assert (by_key[("601398", "2020")]["impairment_item"],
            float(by_key[("601398", "2020")]["impairment_loss"])) == (
                "ASSET_IMPAIRMENT_LOSS", 4.0)
    assert all(row["impairment_loss"] != "" for row in by_key.values())


def test_bank_list_comes_from_valuation_inputs(tmp_path):
    directory = _bank_dir(tmp_path, codes=("000001", "601398"))
    assert bank_cycle.bank_codes(directory) == ["000001", "601398"]


def test_fiscal_years_follow_annual_report_calendar():
    assert bank_cycle.fiscal_years(CLOCK) == list(range(2025, 2014, -1))
    assert bank_cycle.fiscal_years(datetime(2026, 3, 1, tzinfo=TZ))[0] == 2024


def test_update_cli_bank_cycle_dry_run_lists_steps(capsys):
    from engine.app import update_cli

    assert update_cli.main(["--bank-cycle", "--dry-run"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert all(re.fullmatch(r"\[\d{2}:\d{2}:\d{2}\] .+", line) for line in lines)
    assert any("计划：" in line for line in lines)
    assert any("[3/3]" in line for line in lines)
    assert "dry-run" in lines[-1]


def test_annual_bank_pool_rebuild_refreshes_cycle_table(monkeypatch, tmp_path):
    from engine.pools import collect

    calls = []
    monkeypatch.setattr(
        bank_cycle,
        "update_credit_cycle",
        lambda **kwargs: calls.append(kwargs) or {"rows_added": 0, "rows_total": 0},
    )
    source = SimpleNamespace(
        fetched_at="2026-11-14T12:30:00+08:00", fetch_bank_indicators=lambda code: []
    )
    collect.bank_indicator_table(source, tmp_path, ["000001"])
    assert calls and calls[0].get("note") is not None


def test_daily_update_bank_cycle_step_records_reason(monkeypatch):
    from engine.data import daily_update

    def boom(**_kwargs):
        raise RuntimeError("接口 567 封禁")

    monkeypatch.setattr(bank_cycle, "update_credit_cycle", boom)
    step = daily_update._bank_cycle_step(CLOCK, dry_run=False)
    assert step["step"] == "bank_cycle" and step["status"] == "error"
    assert "567" in step["error"]
    assert daily_update._bank_cycle_step(CLOCK, dry_run=True)["status"] == "skipped"
