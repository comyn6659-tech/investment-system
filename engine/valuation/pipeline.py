"""单只标的完整评估流水线：快照与证据 → 适用性 → 两层价值 → 等级/结论。"""

from __future__ import annotations

from typing import Any, Iterable

from engine.data import ex_rights
from engine.data.financials_annual import FinancialHistory, load_annual_history, load_dividend_records
from engine.data.financials_bridge import build_fcff_bridge
from engine.data.financials_dividends import build_dividend_book
from engine.data.snapshot import Snapshot
from engine.valuation import critical, grading, guardrails
from engine.valuation import reason_codes as rc
from engine.valuation.company import CompanyInputs
from engine.valuation.discount import build_discount, leverage_guardrail, leverage_ratio
from engine.valuation.errors import PolicyModelError
from engine.valuation.evidence import BusinessEvidence, decide
from engine.valuation.inputs import extract_inputs
from engine.valuation.macro import normalized_risk_free
from engine.valuation.policy import EquityPolicy
from engine.valuation.record_inputs import (
    compute_selection_metrics, inputs_payload, price_fact, usable_number,
)
from engine.valuation.two_layer import (
    buy_line_value, normalized_nopat, profit_drop_to_lose_candidate, sensitivities,
    two_layer_values,
)


def _base_record(
    *, code: str, instrument_id: str, name: str | None, industry: str | None, status: str,
    status_reason: str, as_of: str | None,
) -> dict[str, Any]:
    return {
        'code': code, 'instrument_id': instrument_id, 'name': name, 'industry': industry,
        'status': status, 'status_reason': status_reason, 'as_of': as_of,
        'trial_conclusion': {
            'conclusion': 'undetermined', 'reason': f'状态 {status}：{status_reason}',
        },
        'grade': {'grade': 'C', 'unmet_conditions': ['route_not_evaluable']}, 'reason_codes': [],
    }


def _refuse(
    record: dict[str, Any], snapshot: Snapshot, *, name: str | None, industry: str | None,
    reason: str, status: str = 'insufficient_data', reason_codes: Iterable[str] = (),
) -> dict[str, Any]:
    """数据不足或模型拒绝时，把原因写进同一套基础字段后原样返回。"""
    record.update(_base_record(
        code=record['code'], instrument_id=snapshot.instrument_id, name=name, industry=industry,
        status=status, status_reason=reason, as_of=snapshot.as_of,
    ))
    record['reason_codes'] = list(reason_codes)
    return record


def _snapshot_summary(snapshot: Snapshot, history: FinancialHistory) -> dict[str, Any]:
    return {
        'facts': len(snapshot.facts),
        'annual_years': [year.fiscal_year for year in history.years],
        'price_source': (snapshot.coverage.get('price') or {}).get('source_id'),
        'statement_source_ids': (snapshot.coverage.get('financial_statements') or {}).get('source_ids'),
        'share_source': (snapshot.coverage.get('share_count') or {}).get('source_id'),
        'company_profile_source': (snapshot.coverage.get('company_profile') or {}).get('source_id'),
    }


def _leverage_record(policy: EquityPolicy, inputs: CompanyInputs, discount: Any) -> dict[str, Any]:
    """杠杆护栏与三档阈值敏感性；超过护栏只是不给结论，不猜价值。"""
    leverage = leverage_guardrail(policy, leverage_ratio(discount.net_debt, discount.market_cap))
    thresholds = [
        float(x) for x in policy.node('quality.leverage_guardrail')['sensitivity_thresholds']['values']
    ]
    leverage['sensitivity'] = [
        {'threshold': threshold, 'exceeded': leverage['ratio'] > threshold}
        for threshold in thresholds
    ]
    return leverage


def _record_bridge(
    policy: EquityPolicy, record: dict[str, Any], history: FinancialHistory, base_year: int,
) -> Any | None:
    """现金流勾稽只展示：失败或超容差都写进记录，不改状态、不进等级。"""
    try:
        bridge = build_fcff_bridge(
            history, base_year, tolerance=policy.value('quality.bridge_tolerance'),
        )
    except Exception as exc:  # noqa: BLE001 - 勾稽失败只记录原因，不影响估值
        record['bridge'] = {'error': f'{type(exc).__name__}: {exc}'}
        return None
    record['bridge'] = bridge.to_dict()
    return bridge


def _dividend_warning(policy: EquityPolicy, inputs: CompanyInputs) -> dict[str, Any] | None:
    """分红超过经营现金流减资本开支：只做卡片警示，不再参与等级（条目五第 3 条）。"""
    node = policy.node('reporting.dividend_warning')
    dividends = inputs.dividend_3y_total
    ocf_capex = inputs.ocf_capex_3y_total
    if inputs.dividend_missing_years or dividends is None or ocf_capex is None:
        return None
    excess = dividends - ocf_capex
    if excess <= 0:
        return None
    return {
        'window_years': int(node['window_years']), 'dividends': dividends,
        'ocf_minus_capex': ocf_capex, 'excess': excess,
    }


def _sensitivity_rows(
    policy: EquityPolicy, inputs: CompanyInputs, discount: Any, pools: Iterable[str],
    *, status: str, grade: str, price: float | None,
) -> list[dict[str, Any]]:
    """重算整套三档与买点线，并按敏感度档位重判结论（临界用）。"""
    rows = sensitivities(policy, inputs, discount, pools)
    for row in rows:
        tier_values = row.get('values')
        if not tier_values:
            continue
        row['buy_line'] = buy_line_value(policy, tier_values)
        row['value_per_share'] = tier_values['base']
        row['conclusion'] = grading.conclude(
            policy, grade=grade, status=status, price=price, values=tier_values,
        )['conclusion']
    return rows


def _values_at_cash(
    values: dict[str, float], parent: Any, *, from_cash: float, to_cash: float,
) -> dict[str, float] | None:
    """可用现金变化对三档每股价值的线性影响（现金按母公司占比、按股本摊）。"""
    shares = float(parent.bridge.shares or 0.0)
    if shares <= 0:
        return None
    ratio = 1.0 if parent.profit_share is None else float(parent.profit_share)
    shift = (float(to_cash) - float(from_cash)) * ratio / shares
    return {key: float(value) + shift for key, value in values.items()}


def _conclusion_at_cash(
    policy: EquityPolicy, *, grade: str, status: str, price: float | None,
    values: dict[str, float], parent: Any, from_cash: float, to_cash: float,
) -> str | None:
    adjusted = _values_at_cash(values, parent, from_cash=from_cash, to_cash=to_cash)
    if adjusted is None:
        return None
    return grading.conclude(
        policy, grade=grade, status=status, price=price, values=adjusted,
    )["conclusion"]


def _cash_sensitivity(
    policy: EquityPolicy, inputs: CompanyInputs, two_layer: Any, *,
    base_conclusion: str, grade: str, status: str, price: float | None,
) -> dict[str, Any]:
    """现金归属敏感度：现金按 0、要偿还净经营占用时的结论（只标注，不改正式结论）。"""
    values = dict(two_layer.values)
    parent = two_layer.parent
    available = float(inputs.available_cash)
    occupation = float(inputs.operating_occupation)
    output: dict[str, Any] = {
        "available_cash": available,
        "zero_conclusion": _conclusion_at_cash(
            policy, grade=grade, status=status, price=price, values=values,
            parent=parent, from_cash=available, to_cash=0.0,
        ),
        "operating_occupation": occupation,
        "items": dict(inputs.operating_occupation_items),
    }
    if occupation > 0:
        cash_after = max(0.0, available - occupation)
        output["occupation_cash"] = cash_after
        output["occupation_conclusion"] = _conclusion_at_cash(
            policy, grade=grade, status=status, price=price, values=values,
            parent=parent, from_cash=available, to_cash=cash_after,
        )
    else:
        output["occupation_cash"] = available
        output["occupation_conclusion"] = base_conclusion
    return output


def _profit_drop_target(
    record: dict[str, Any], inputs: CompanyInputs, two_layer: Any,
    values: dict[str, float], price: float | None,
) -> None:
    """把「再降 X%」写成从卡片经营利润算起、翻过去是等待还是回避（审查 2-4）。"""
    drop = record.get("candidate_profit_drop")
    if drop is None:
        return
    record["candidate_profit_drop_ebit"] = (
        float(inputs.ebit_fy) if inputs.ebit_ttm is None
        else min(float(inputs.ebit_fy), float(inputs.ebit_ttm))
    )
    if price is None or float(drop) >= 1.0 or float(drop) < 0.0:
        return
    floor = two_layer.parent.per_share(0.0)
    factor = 1.0 - float(drop)
    optimistic_at = floor + (float(values["optimistic"]) - floor) * factor
    record["candidate_drop_target"] = "avoid" if float(price) > optimistic_at else "wait"


def _model_values(
    policy: EquityPolicy, inputs: CompanyInputs, discount: Any, pools: Iterable[str],
) -> Any:
    """两层价值；正常化经营利润不为正时按政策不给三档价值。"""
    nopat0, source = normalized_nopat(policy, inputs)
    if nopat0 <= 0:
        raise _Refusal(
            reason=f'正常化经营利润 ≤ 0：{source}，两层价值不成立',
            status='partial', reason_codes=(rc.NORMALIZED_PROFIT_NONPOSITIVE,),
        )
    try:
        return two_layer_values(policy, inputs, discount, pools)
    except PolicyModelError as exc:
        raise _Refusal(reason=f'模型拒绝计算：{exc}', status='partial') from exc


class _Refusal(RuntimeError):
    """流水线内部：模型拒绝时带着状态与原因码退出。"""

    def __init__(self, *, reason: str, status: str = 'insufficient_data',
                 reason_codes: Iterable[str] = ()) -> None:
        self.reason = reason
        self.status = status
        self.reason_codes = tuple(reason_codes)
        super().__init__(reason)


def _conclusion_record(
    policy: EquityPolicy, record: dict[str, Any], *, grade: grading.GradeResult,
    status: str, price: float | None, values: dict[str, float],
) -> None:
    """结论与两组敏感度写回记录。"""
    conclusion = grading.conclude(
        policy, grade=grade.grade, status=status, price=price, values=values,
    )
    conclusion['is_trial_only'] = policy.approval_label != '已批准'
    conclusion['label'] = (
        f'正式结论（政策 {policy.policy_id}，{policy.approval_label}）'
        if policy.approval_label == '已批准'
        else f'待审查结论（政策 {policy.policy_id}，{policy.approval_label}）'
    )
    record['trial_conclusion'] = conclusion


def _run_policy_model(
    policy: EquityPolicy, *, record: dict[str, Any], inputs: CompanyInputs,
    price: dict[str, Any], name: str | None, industry: str | None,
    history: FinancialHistory, base_year: int, risk_free: dict[str, Any],
    pools: Iterable[str], discount: Any, snapshot: Snapshot,
) -> dict[str, Any]:
    """折现、两层价值、勾稽、等级与结论；每一步都写回同一个 record。"""
    record['base_year'] = base_year
    record['inputs'] = inputs_payload(inputs)
    record['discount'] = discount.to_dict()
    leverage = _leverage_record(policy, inputs, discount)
    record['leverage_guardrail'] = leverage
    try:
        two_layer = _model_values(policy, inputs, discount, pools)
    except _Refusal as refusal:
        return _refuse(
            record, snapshot, name=name, industry=industry, reason=refusal.reason,
            status=refusal.status, reason_codes=refusal.reason_codes,
        )
    _record_bridge(policy, record, history, base_year)
    values = dict(two_layer.values)
    record['two_layer'] = two_layer.to_dict()
    record['values'] = values
    record['candidate_profit_drop'] = profit_drop_to_lose_candidate(
        price=price['value'], buy_line=two_layer.buy_line,
        nopat0=two_layer.normalized_nopat, parent=two_layer.parent,
    )
    _profit_drop_target(record, inputs, two_layer, values, price['value'])
    record['dividend_warning'] = _dividend_warning(policy, inputs)
    grade = grading.evaluate_grade(policy, inputs=inputs)
    reason_codes: list[str] = []
    grade, status, status_reason = guardrails.apply_guardrails(
        grade=grade, status='complete', status_reason='政策模型完整执行',
        reason_codes=reason_codes, leverage=leverage, values=values,
    )
    record['reason_codes'] = reason_codes
    record['grade'] = grade.to_dict()
    _conclusion_record(
        policy, record, grade=grade, status=status, price=price['value'], values=values,
    )
    record['sensitivity'] = _sensitivity_rows(
        policy, inputs, discount, pools,
        status=status, grade=grade.grade, price=price['value'],
    )
    base_conclusion = str((record.get('trial_conclusion') or {}).get('conclusion') or 'undetermined')
    cash = _cash_sensitivity(
        policy, inputs, two_layer, base_conclusion=base_conclusion,
        grade=grade.grade, status=status, price=price['value'],
    )
    record['cash_sensitivity'] = cash
    occupation_flip = ""
    if cash.get("occupation_conclusion") and cash["occupation_conclusion"] != base_conclusion:
        occupation_flip = (
            f"要偿还经营占用 {float(cash['operating_occupation']) / 1e8:,.2f} 亿元时 → "
            f"{critical.CONCLUSION_LABELS.get(cash['occupation_conclusion'], '无法判断')}"
        )
    record['critical'] = critical.evaluate(
        base_conclusion=base_conclusion, price=price['value'],
        buy_line=buy_line_value(policy, values), optimistic_value=values.get('optimistic'),
        outcomes=record['sensitivity'], threshold=policy.value('critical.distance_threshold'),
        extra_flips=(occupation_flip,) if occupation_flip else (),
    ).to_dict()
    record['status'] = status
    record['status_reason'] = status_reason
    return record


def _route_check(
    applicability: Any, *, snapshot: Snapshot, price: dict[str, Any] | None,
    shares: float | None, history: FinancialHistory,
) -> tuple[int | None, tuple[str, str, str | None] | None]:
    """适用性、价格、股本与年报检查；通过时返回基准财年，否则给出拒绝原因。"""
    if applicability.status == 'insufficient_evidence':
        return None, ('insufficient_data', '缺少结构化业务证据，无法判定路线', None)
    if applicability.status == 'family_not_implemented':
        category = applicability.applicable_model_category
        return None, (
            'unsupported',
            f'企业族 {applicability.family} 首版未实现路线：{category}',
            category,
        )
    if applicability.family == 'bank':
        return None, (
            'unsupported', '银行走银行专用估值（v3.0），个股两层价值不适用于银行', '银行专用估值',
        )
    if price is None or price['value'] <= 0:
        return None, ('insufficient_data', '缺少已收盘价格，无法做现价比较', None)
    if shares is None or shares <= 0:
        return None, ('insufficient_data', '缺少当前总股本', None)
    if history.latest is None:
        return None, ('insufficient_data', '没有年报数据', None)
    return history.latest.fiscal_year, None


def evaluate_company(
    policy: EquityPolicy, *, snapshot: Snapshot | None, evidence: BusinessEvidence | None,
    macro: dict[str, Any], code: str, pools: Iterable[str], share_date: str | None = None,
) -> dict[str, Any]:
    """单只标的的政策结果（数据不足也返回如实状态）；pools 是该公司所在的池名。

    `share_date` 是估值所用股本对应的报告期；早于最近一次除权日时不给结论。
    """
    if snapshot is None:
        return _base_record(
            code=code, instrument_id=f'EQUITY:{code}',
            name=evidence.display_name if evidence else None,
            industry=evidence.industry_clue if evidence else None, status='insufficient_data',
            status_reason='没有固定快照', as_of=None,
        )
    history = load_annual_history(snapshot)
    book = build_dividend_book(load_dividend_records(snapshot), as_of=snapshot.as_of)
    metrics = compute_selection_metrics(snapshot, history, book)
    applicability = decide(evidence, metrics)
    price = price_fact(snapshot)
    shares = usable_number(snapshot, 'profile.total_shares')
    name = evidence.display_name if evidence is not None else None
    industry = evidence.industry_clue if evidence is not None else None
    stale_shares = ex_rights.share_stale(code, share_date)
    record: dict[str, Any] = {
        'code': code, 'instrument_id': snapshot.instrument_id, 'name': name, 'industry': industry,
        'as_of': snapshot.as_of, 'snapshot_id': snapshot.snapshot_id,
        'route': {
            'family': applicability.family, 'status': applicability.status,
            'primary_model': applicability.primary_model,
            'cross_check_model': applicability.cross_check_model,
            'reasons': list(applicability.reasons),
            'rejected': [r.to_dict() for r in applicability.rejected],
        },
        'price': price['value'] if price else None,
        'price_as_of': price['as_of'] if price else None, 'shares': shares, 'reason_codes': [],
        'evidence_id': evidence.evidence_id if evidence is not None else None,
        'snapshot': _snapshot_summary(snapshot, history),
    }
    if stale_shares is not None:
        _refuse(
            record, snapshot, name=name, industry=industry,
            reason=f"{stale_shares} 除权，股本未更新", status="insufficient_data",
            reason_codes=(rc.SHARES_STALE,),
        )
        record["share_date"] = share_date
        record["ex_rights_date"] = stale_shares
        return record
    base_year, refusal = _route_check(
        applicability, snapshot=snapshot, price=price, shares=shares, history=history,
    )
    if refusal is not None:
        status, reason, category = refusal
        _refuse(record, snapshot, name=name, industry=industry, status=status, reason=reason)
        if category is not None:
            record['route']['applicable_model_category'] = category
        return record
    risk_free = normalized_risk_free(policy, macro)
    record['risk_free'] = risk_free
    try:
        inputs = extract_inputs(
            instrument_id=snapshot.instrument_id, snapshot=snapshot, history=history, book=book,
            shares=shares, price=price['value'], base_year=base_year, policy=policy,
        )
    except PolicyModelError as exc:
        return _refuse(
            record, snapshot, name=name, industry=industry,
            reason=f'财务比率不可用：{exc}',
        )
    discount = build_discount(policy, inputs, risk_free=risk_free['normalized'])
    return _run_policy_model(
        policy, record=record, inputs=inputs, price=price, name=name, industry=industry,
        history=history, base_year=base_year, risk_free=risk_free, pools=pools,
        discount=discount, snapshot=snapshot,
    )


__all__ = ['evaluate_company']
