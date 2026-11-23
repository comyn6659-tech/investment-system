"""三池指标计算的共用部分：缺数据标注、ROE/亏损/分红/负债/治理算术。

三池只在指标口径上不同；这里的每个函数都只算一次，池子特有的指标由
`metrics.py` 与 `bank_metrics.py` 各自调用。所有阈值、观察年数都从政策 JSON 读取。
"""

from __future__ import annotations

from statistics import fmean
from typing import Any, Callable, Iterable, Sequence

from engine.pools.models import Company, MetricValue
from engine.pools.policy import PoolPolicy

MISSING_ANNUAL_REPORT = "missing_annual_report"
MISSING_FIELD = "missing_field"
MISSING_BANK_METRIC = "missing_bank_metric"
MISSING_NPL_COMPARISON = "missing_npl_comparison"
MISSING_DIVIDEND_DATA = "missing_dividend_data"
NEGATIVE_EQUITY = "negative_average_equity"
NEGATIVE_PROFIT_SUM = "negative_profit_sum"
ZERO_DIVIDEND_TOTAL = "zero_dividend_total"
EBITDA_MISSING = "ebitda_missing"
EBITDA_NONPOSITIVE = "ebitda_nonpositive"
NET_DEBT_MISSING = "net_debt_missing"
AUDIT_MISSING = "missing_audit_opinion"
PENALTY_MISSING = "missing_penalty_data"
PENALTY_SUBJECT_UNKNOWN = "penalty_subject_unknown"
PLEDGE_MISSING = "missing_pledge_data"

# 这些原因属于公司事实/口径不适用，条件应记为「不通过」，而不是「待定」。
FAIL_REASONS = frozenset(
    {
        MISSING_ANNUAL_REPORT,
        NEGATIVE_EQUITY,
        NEGATIVE_PROFIT_SUM,
        EBITDA_NONPOSITIVE,
        ZERO_DIVIDEND_TOTAL,
    }
)

ProfitGetter = Callable[[int], tuple[float | None, str | None]]


def metric_value(metrics: dict[str, Any], name: str) -> MetricValue:
    value = metrics.get(name)
    if not isinstance(value, MetricValue):
        raise KeyError(f"指标不存在：{name}")
    return value


def has_fail_reason(metric: MetricValue) -> bool:
    return any(reason in FAIL_REASONS for reason in metric.missing)


def _add(missing: list[str], reason: str) -> None:
    if reason not in missing:
        missing.append(reason)


def _average_equity(company: Company, year: int) -> tuple[float | None, str | None]:
    current = company.years.get(year)
    previous = company.years.get(year - 1)
    if current is None:
        return None, MISSING_ANNUAL_REPORT
    if previous is None:
        # 上一年资产负债表只用于期初数；缺它无法算平均归母净资产。
        return None, MISSING_FIELD
    if current.parent_equity is None or previous.parent_equity is None:
        return None, MISSING_FIELD
    average = (current.parent_equity + previous.parent_equity) / 2
    if average <= 0:
        return None, NEGATIVE_EQUITY
    return average, None


def _roe_rows(company: Company) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for year in company.window_years:
        current = company.years.get(year)
        if current is None:
            _add(missing, MISSING_ANNUAL_REPORT)
            continue
        if current.parent_netprofit is None:
            _add(missing, MISSING_FIELD)
            continue
        average, reason = _average_equity(company, year)
        if reason:
            _add(missing, reason)
            continue
        rows.append(
            {
                "fiscal_year": year,
                "parent_netprofit": current.parent_netprofit,
                "average_parent_equity": average,
                "roe": current.parent_netprofit / average,
            }
        )
    return rows, missing


def _roe_average(
    rows: Sequence[dict[str, Any]],
    years: Sequence[int],
    missing: Sequence[str],
    *,
    note_suffix: str = "",
) -> MetricValue:
    complete = len(rows) == len(years) and bool(rows)
    return MetricValue(
        value=fmean(row["roe"] for row in rows) if complete else None,
        missing=tuple(missing) if not complete else (),
        note=f"{len(rows)}/{len(years)} 个财年可计算{note_suffix}",
    )


def _roe_recent(
    rows: Sequence[dict[str, Any]],
    years: Sequence[int],
    missing: Sequence[str],
    policy: PoolPolicy,
) -> MetricValue:
    recent_n = int(policy.value("roe_recent_years"))
    recent_years = years[-recent_n:]
    recent_rows = [row for row in rows if row["fiscal_year"] in recent_years]
    complete = len(recent_rows) == len(recent_years)
    return MetricValue(
        value=fmean(row["roe"] for row in recent_rows) if complete else None,
        missing=tuple(missing) if not complete else (),
        note=f"最近 {recent_n} 个财年",
    )


def _equity_profit(company: Company, year: int) -> tuple[float | None, str | None]:
    item = company.years.get(year)
    if item is None:
        return None, MISSING_ANNUAL_REPORT
    if item.parent_netprofit is None:
        return None, MISSING_FIELD
    return item.parent_netprofit, None


def _loss_years_with(years: Iterable[int], profit_for_year: ProfitGetter) -> MetricValue:
    loss_count = 0
    missing: list[str] = []
    available = True
    for year in years:
        profit, reason = profit_for_year(year)
        if reason:
            _add(missing, reason)
            available = False
            continue
        if profit is not None and profit < 0:
            loss_count += 1
    return MetricValue(
        loss_count if available else None,
        tuple(missing) if not available else (),
    )


def _loss_years(company: Company) -> MetricValue:
    return _loss_years_with(
        company.window_years, lambda year: _equity_profit(company, year)
    )


def _net_debt_ratio(company: Company) -> MetricValue:
    latest = list(company.window_years)[-1]
    latest_item = company.years.get(latest)
    if latest_item is None:
        return MetricValue(None, (MISSING_ANNUAL_REPORT,), f"{latest} 年报缺失")
    if latest_item.net_debt is None:
        return MetricValue(None, (NET_DEBT_MISSING,), "有息负债或货币资金缺失")
    if latest_item.net_debt <= 0:
        return MetricValue(0.0, note="净有息负债 ≤ 0，按 0 处理（不依赖 EBITDA）")
    ebitda = latest_item.ebitda
    if ebitda is None:
        return MetricValue(None, (EBITDA_MISSING,), "利润总额或利息费用缺失")
    if ebitda <= 0:
        return MetricValue(None, (EBITDA_NONPOSITIVE,), "EBITDA ≤ 0")
    return MetricValue(latest_item.net_debt / ebitda, note=f"{latest} 财年")


def _audit_metric(company: Company, policy: PoolPolicy) -> MetricValue:
    audit_window = list(company.window_years)[-int(policy.value("audit_lookback_years")) :]
    audit_missing = [
        year for year in audit_window if company.audit_opinions.get(year) in (None, "")
    ]
    if not company.audit_available or audit_missing:
        return MetricValue(
            None,
            (AUDIT_MISSING,),
            f"缺审计意见年份：{audit_missing}" if audit_missing else "审计意见数据不可得",
        )
    nonstandard = [
        year
        for year in audit_window
        if str(company.audit_opinions.get(year)) != "标准无保留意见"
    ]
    return MetricValue(
        len(nonstandard),
        note="非标准年份：" + ("、".join(str(year) for year in nonstandard) if nonstandard else "无"),
    )


def _penalty_metric(company: Company) -> MetricValue:
    counted = [item for item in company.penalties if item.counted]
    if not company.penalty_available:
        return MetricValue(None, (PENALTY_MISSING,), "处罚/立案公告检索未完成")
    if counted:
        return MetricValue(len(counted), note="；".join(item.title for item in counted[:3]))
    if company.penalty_subject_unknown:
        return MetricValue(
            None, (PENALTY_SUBJECT_UNKNOWN,), "存在公告但无法判断主体身份，按待定处理"
        )
    return MetricValue(0, note="无计入的立案/处罚/公开谴责（其他主体只记录）")


def _pledge_metric(company: Company, *, default_missing: str, default_ratio: str) -> MetricValue:
    if not company.pledge_available:
        return MetricValue(None, (PLEDGE_MISSING,), company.pledge_note or default_missing)
    if company.controlling_pledge_ratio is None:
        return MetricValue(None, (PLEDGE_MISSING,), company.pledge_note or default_ratio)
    return MetricValue(
        company.controlling_pledge_ratio, note=company.pledge_report_date or "最新定期报告"
    )


def _governance_metrics(company: Company, policy: PoolPolicy) -> dict[str, MetricValue]:
    quality = policy.pool == "quality"
    return {
        "audit_nonstandard_years": _audit_metric(company, policy),
        "penalty_count": _penalty_metric(company),
        "pledge_ratio": _pledge_metric(
            company,
            default_missing="控股股东质押数据不可得" if quality else "质押数据不可得",
            default_ratio="控股股东质押比例缺失" if quality else "质押比例缺失",
        ),
    }


def _dividend_value(company: Company, year: int) -> float:
    return float(company.dividends.get(year) or 0.0)


def _dividend_missing_years(company: Company) -> MetricValue:
    available = set(company.dividend_available_years)
    missing_count = 0
    reasons: list[str] = []
    ok = True
    for year in company.window_years:
        if available and year not in available:
            _add(reasons, MISSING_DIVIDEND_DATA)
            ok = False
            continue
        if _dividend_value(company, year) <= 0:
            missing_count += 1
    return MetricValue(missing_count if ok else None, tuple(reasons) if not ok else ())


def _dividend_window(
    company: Company,
    policy: PoolPolicy,
    *,
    profit_for_year: ProfitGetter,
    check_availability: bool,
) -> tuple[float, float, list[str], bool]:
    """最近 N 个财年的分红与归母净利润合计；缺分红数据挂起而不是当 0。"""
    available = set(company.dividend_available_years)
    window = list(company.window_years)[-int(policy.value("dividend_years")) :]
    total = 0.0
    profit = 0.0
    missing: list[str] = []
    ok = True
    for year in window:
        if check_availability and available and year not in available:
            _add(missing, MISSING_DIVIDEND_DATA)
            ok = False
            continue
        value, reason = profit_for_year(year)
        if reason:
            _add(missing, reason)
            ok = False
            continue
        total += _dividend_value(company, year)
        profit += value or 0.0
    return total, profit, missing, ok


def _dividend_totals(
    company: Company, policy: PoolPolicy, *, check_availability: bool
) -> tuple[float, float, list[str], bool]:
    return _dividend_window(
        company,
        policy,
        profit_for_year=lambda year: _equity_profit(company, year),
        check_availability=check_availability,
    )


def _window_values(
    company: Company,
    years: Sequence[int],
    fields: Sequence[str],
    *,
    check_dividend_available: bool = False,
) -> tuple[list[tuple[float, ...]], list[str], bool]:
    """按年取一组字段；任一年缺失即整段不可用，并记清缺什么。"""
    available = set(company.dividend_available_years)
    rows: list[tuple[float, ...]] = []
    missing: list[str] = []
    ok = True
    for year in years:
        if check_dividend_available and available and year not in available:
            _add(missing, MISSING_DIVIDEND_DATA)
            ok = False
            continue
        item = company.years.get(year)
        if item is None:
            _add(missing, MISSING_ANNUAL_REPORT)
            ok = False
            continue
        values = tuple(getattr(item, field) for field in fields)
        if any(value is None for value in values):
            _add(missing, MISSING_FIELD)
            ok = False
            continue
        rows.append(tuple(float(value) for value in values))
    return rows, missing, ok


def _payout_metric(
    total: float, profit: float, missing: Iterable[str], ok: bool
) -> MetricValue:
    if not ok:
        return MetricValue(None, tuple(missing), "最近 5 年")
    if profit <= 0:
        return MetricValue(None, (NEGATIVE_PROFIT_SUM,), "归母净利润合计 ≤ 0，分红率无意义")
    return MetricValue(total / profit, note="现金分红合计 ÷ 归母净利润合计")
