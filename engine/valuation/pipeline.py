"""单只标的完整评估流水线：快照与证据 → 适用性 → 估值 → 等级/结论。"""

from __future__ import annotations

import statistics
from typing import Any

from engine.data.snapshot import Snapshot
from engine.data.financials_annual import FinancialHistory, load_annual_history, load_dividend_records
from engine.data.financials_bridge import build_fcff_bridge
from engine.data.financials_dividends import DividendBook, build_dividend_book
from engine.valuation import grading
from engine.valuation.approximations import approximations
from engine.valuation import reason_codes as rc
from engine.valuation.company import CompanyInputs
from engine.valuation.discount import DiscountBuild, build_discount, leverage_guardrail, leverage_ratio
from engine.valuation.errors import PolicyModelError, ValuationError
from engine.valuation.evidence import BusinessEvidence, SelectionMetrics, decide
from engine.valuation.forecast import growth_paths, steady_growth, terminal_spec
from engine.valuation.inputs import extract_inputs
from engine.valuation.macro import normalized_risk_free
from engine.valuation.policy import EquityPolicy
from engine.valuation.scenarios import value_all_scenarios, value_scenario

_ALT_MODEL = {
    'equity_dcf_fcff': 'equity_dividend_discount', 'equity_dividend_discount': 'equity_dcf_fcff',
    'bank_dividend_discount': None,
}
_BANK_REQUIRED_FACTS = ('bank.cet1_ratio', 'bank.npl_ratio', 'bank.provision_coverage')
_DIVIDEND_MODEL = 'equity_dividend_discount'


def _usable_number(snapshot: Snapshot | None, fact_id: str) -> float | None:
    if snapshot is None:
        return None
    fact = snapshot.fact(fact_id)
    if fact is None or not fact.is_usable_number:
        return None
    return float(fact.value)


def _bank_evidence_ok(snapshot: Snapshot) -> bool:
    return all((_usable_number(snapshot, fact_id) is not None for fact_id in _BANK_REQUIRED_FACTS))


def _sensitivity(
    policy: EquityPolicy, *, model_id: str, inputs: CompanyInputs,
    discount: DiscountBuild, base_path: list[float], risk_free: float,
    base_value: float | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    rate = discount.wacc if model_id == 'equity_dcf_fcff' else discount.cost_of_equity
    for delta in (
        -policy.value('sensitivity.discount_rate_delta'),
        policy.value('sensitivity.discount_rate_delta'),
    ):
        try:
            outcome = value_scenario(
                policy, model_id=model_id, inputs=inputs, discount=discount, scenario='base',
                growth=base_path, risk_free=risk_free, discount_rate_override=rate + delta,
            )
            rows.append({
                'variable': 'discount_rate', 'delta': delta,
                'value_per_share': outcome.value_per_share,
                'change_pct': outcome.value_per_share / base_value - 1.0 if base_value else None,
            })
        except PolicyModelError as exc:
            rows.append({
                'variable': 'discount_rate', 'delta': delta, 'value_per_share': None,
                'change_pct': None, 'note': str(exc),
            })
    base_terminal = terminal_spec(
        policy, inputs, scenario='base', risk_free=risk_free,
        cost_of_equity=discount.cost_of_equity,
    )
    for delta in (
        -policy.value('sensitivity.terminal_growth_delta'),
        policy.value('sensitivity.terminal_growth_delta'),
    ):
        target = max(0.0, base_terminal.growth + delta)
        try:
            outcome = value_scenario(
                policy, model_id=model_id, inputs=inputs, discount=discount, scenario='base',
                growth=base_path, risk_free=risk_free, terminal_growth_override=target,
            )
            rows.append({
                'variable': 'terminal_growth', 'delta': delta,
                'effective_growth': outcome.terminal.growth,
                'value_per_share': outcome.value_per_share,
                'change_pct': outcome.value_per_share / base_value - 1.0 if base_value else None,
            })
        except PolicyModelError as exc:
            rows.append({
                'variable': 'terminal_growth', 'delta': delta, 'value_per_share': None,
                'change_pct': None, 'note': str(exc),
            })
    return rows


def continuity_guardrail_reasons(
    policy: EquityPolicy, *, route_conclusions: list[str], model_id: str,
    explicit_cash_sum: float | None, terminal_share: float | None,
) -> list[dict[str, str]]:
    """R2 的三项连续性护栏；空列表表示未触发。"""
    node = policy.node('terminal.continuity_guardrail')
    hits: list[dict[str, str]] = []
    if any((str(item).endswith('_by_default') for item in route_conclusions if item)):
        hits.append({
            'code': rc.TERMINAL_GUARDRAIL_BY_DEFAULT,
            'reason': '主模型按机制默认落入（*_by_default），不是适用性规则选中',
        })
    if model_id == 'equity_dcf_fcff' and explicit_cash_sum is not None and (explicit_cash_sum <= 0):
        hits.append({
            'code': rc.TERMINAL_GUARDRAIL_EXPLICIT_CASH,
            'reason': f'基准情景显式期 FCFF 合计 {explicit_cash_sum / 100000000.0:,.1f} 亿元 ≤ 0',
        })
    limit = float(node['terminal_share_max'])
    if terminal_share is not None and terminal_share >= limit:
        hits.append({
            'code': rc.TERMINAL_GUARDRAIL_TERMINAL_SHARE,
            'reason': f'基准情景终值占比 {terminal_share:.1%} ≥ {limit:.0%}',
        })
    return hits


def base_year_anomaly(
    policy: EquityPolicy, *, revenue_yoy: float | None, profit_yoy: float | None,
) -> list[str]:
    """R11：基期异常触发项说明；空列表表示未触发。"""
    node = policy.node('reporting.base_year_anomaly')
    parts: list[str] = []
    if revenue_yoy is not None and abs(revenue_yoy) > float(node['revenue_yoy_abs']['value']):
        parts.append(f'营业收入同比 {revenue_yoy:.1%}')
    if profit_yoy is not None and abs(profit_yoy) > float(node['profit_yoy_abs']['value']):
        parts.append(f'归母净利润同比 {profit_yoy:.1%}')
    return parts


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
    reason: str, status: str = 'insufficient_data',
) -> dict[str, Any]:
    """数据不足或不适用时，把原因写进同一套基础字段后原样返回。"""
    record.update(_base_record(
        code=record['code'], instrument_id=snapshot.instrument_id, name=name, industry=industry,
        status=status, status_reason=reason, as_of=snapshot.as_of,
    ))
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


def _base_year_change(
    record: dict[str, Any], inputs: CompanyInputs, history: FinancialHistory, base_year: int,
) -> tuple[float | None, float | None]:
    prior_year = history.year(base_year - 1)
    prior_revenue = prior_year.number('revenue') if prior_year is not None else None
    prior_profit = prior_year.number('net_profit_parent') if prior_year is not None else None
    revenue_yoy = inputs.revenue / prior_revenue - 1.0 if prior_revenue not in (None, 0) and prior_revenue > 0 else None
    profit_yoy = inputs.net_profit_parent / prior_profit - 1.0 if prior_profit not in (None, 0) and prior_profit > 0 and (inputs.net_profit_parent is not None) else None
    record['base_year_change'] = {
        'fiscal_year': base_year, 'revenue': inputs.revenue, 'prior_revenue': prior_revenue,
        'revenue_yoy': revenue_yoy, 'net_profit_parent': inputs.net_profit_parent,
        'prior_net_profit_parent': prior_profit, 'profit_yoy': profit_yoy,
    }
    return revenue_yoy, profit_yoy


def _inputs_payload(inputs: CompanyInputs) -> dict[str, Any]:
    return {
        'revenue': inputs.revenue, 'ebit_margin': inputs.ebit_margin, 'tax_rate': inputs.tax_rate,
        'da_pct': inputs.da_pct, 'capex_pct': inputs.capex_pct,
        'nwc_intensity': inputs.nwc_intensity, 'nwc_missing': inputs.nwc_missing,
        'payout': inputs.payout, 'payout_years': list(inputs.payout_years),
        'payout_missing_years': list(inputs.payout_missing_years), 'roe_latest': inputs.roe_latest,
        'roe_5y': inputs.roe_5y, 'revenue_cagr5': inputs.revenue_cagr5,
        'revenue_cagr3': inputs.revenue_cagr3, 'year1_growth': inputs.year1_growth,
        'year1_basis': inputs.year1_basis, 'debt': inputs.debt,
        'debt_components': inputs.debt_components,
        'missing_debt_components': list(inputs.missing_debt_components),
        'average_debt': inputs.average_debt, 'interest_expense': inputs.interest_expense,
        'interest_missing': inputs.interest_missing, 'monetary_funds': inputs.monetary_funds,
        'cash_equivalents_end': inputs.cash_equivalents_end,
        'cash_equivalents_component': inputs.cash_equivalents_component,
        'non_cash_equivalents': inputs.non_cash_equivalents,
        'operating_cash_need': inputs.operating_cash_need, 'available_cash': inputs.available_cash,
        'minority_equity': inputs.minority_equity, 'net_profit': inputs.net_profit,
        'net_profit_parent': inputs.net_profit_parent, 'minority_profit': inputs.minority_profit,
        'loan_advance': inputs.loan_advance,
        'accept_deposit_interbank': inputs.accept_deposit_interbank,
        'total_assets': inputs.total_assets, 'ocf_5y': inputs.ocf_5y, 'profit_5y': inputs.profit_5y,
        'loss_years': inputs.loss_years, 'loss_years_7': inputs.loss_years_7,
        'loss_missing_10': list(inputs.loss_missing_10),
        'loss_missing_7': list(inputs.loss_missing_7),
        'ocf_missing_years': list(inputs.ocf_missing_years),
        'dividend_3y_total': inputs.dividend_3y_total,
        'ocf_capex_3y_total': inputs.ocf_capex_3y_total,
        'dividend_missing_years': list(inputs.dividend_missing_years),
        'available_years': inputs.available_years, 'ebitda': inputs.ebitda,
        'ebit_margin_min_5y': inputs.ebit_margin_min_5y, 'net_margin_base': inputs.net_margin_base,
        'net_margin_min_5y': inputs.net_margin_min_5y, 'notes': list(inputs.notes),
    }


def _growth_payload(
    policy: EquityPolicy, inputs: CompanyInputs, paths: dict[str, list[float]],
) -> dict[str, Any]:
    return {
        'path_pessimistic': paths['pessimistic'], 'path_base': paths['base'],
        'path_optimistic': paths['optimistic'],
        'steady_growth': steady_growth(policy, inputs),
        'revenue_cagr5': inputs.revenue_cagr5, 'revenue_cagr3': inputs.revenue_cagr3,
        'year1_growth': inputs.year1_growth,
        'year1_basis': inputs.year1_basis,
    }


def _record_scenarios(
    record: dict[str, Any], *, policy: EquityPolicy, inputs: CompanyInputs,
    paths: dict[str, list[float]], scenarios: dict[str, Any],
) -> dict[str, float]:
    values = {name: scenario.value_per_share for name, scenario in scenarios.items()}
    record['growth'] = _growth_payload(policy, inputs, paths)
    record['values'] = values
    record['terminal'] = {name: scenario.terminal.to_dict() for name, scenario in scenarios.items()}
    record['scenario_detail'] = {name: scenario.detail for name, scenario in scenarios.items()}
    record['terminal_share'] = {name: scenario.terminal_share for name, scenario in scenarios.items()}
    return values


def _record_bridge(
    policy: EquityPolicy, record: dict[str, Any], history: FinancialHistory, base_year: int,
) -> tuple[Any | None, str, str, list[str]]:
    """FCFF 与经营现金流勾稽；失败只降级状态，不中断估值。"""
    bridge = None
    status = 'complete'
    status_reason = '政策模型完整执行'
    reason_codes: list[str] = []
    try:
        bridge = build_fcff_bridge(
            history, base_year, tolerance=policy.value('quality.bridge_tolerance'),
        )
        record['bridge'] = bridge.to_dict()
        if bridge.reconciled is False:
            status = 'partial'
            status_reason = f"FCFF 与经营现金流勾稽差额占经营现金流 {bridge.reconciliation_relative:.1%}，超过政策容差 {policy.value('quality.bridge_tolerance'):.0%}：结果按 partial 输出"
            reason_codes.append(rc.BRIDGE_RECONCILIATION_GAP)
    except Exception as exc:
        status = 'partial'
        status_reason = f'现金流勾稽无法完成：{type(exc).__name__}: {exc}'
        record['bridge'] = {'error': str(exc)}
        reason_codes.append(rc.BRIDGE_RECONCILIATION_GAP)
    return bridge, status, status_reason, reason_codes


def _cross_check(
    policy: EquityPolicy, *, model_id: str, inputs: CompanyInputs, discount: DiscountBuild,
    base_growth: list[float], base_value: float, risk_free: float,
) -> tuple[dict[str, Any] | None, float | None]:
    """另一条路线的基准情景价值与分歧；v1.2 草案按政策口径把现金加回股息折现。"""
    alt_model = _ALT_MODEL.get(model_id)
    if alt_model is None:
        return None, None
    try:
        alt = value_scenario(policy, model_id=alt_model, inputs=inputs, discount=discount,
                             scenario='base', growth=base_growth, risk_free=risk_free)
    except PolicyModelError as exc:
        return {'model_id': alt_model, 'value_per_share': None, 'divergence': None, 'note': f'交叉检查无法计算：{exc}'}, None
    basis = policy.cross_check_basis()
    if basis is None:
        divergence = alt.value_per_share / base_value - 1.0
        return {'model_id': alt_model, 'value_per_share': alt.value_per_share, 'divergence': divergence,
                'note': '两条路线共用同一份财务事实与同一政策折现率；差异来自现金流与分配口径'}, divergence
    cash = inputs.available_cash / inputs.shares
    ddm = alt.value_per_share if alt_model == _DIVIDEND_MODEL else base_value
    adjusted = ddm + cash
    divergence = adjusted / base_value - 1.0 if alt_model == _DIVIDEND_MODEL else alt.value_per_share / adjusted - 1.0
    return {'model_id': alt_model, 'value_per_share': alt.value_per_share, 'divergence': divergence,
            'comparison_basis': basis, 'ddm_value_per_share': ddm, 'available_cash_per_share': cash,
            'ddm_with_cash_per_share': adjusted, 'note': '股息折现每股加回每股可抵扣现金后再比较；分歧仍按比较路线 ÷ 主路线算'}, divergence


def _apply_guardrails(
    policy: EquityPolicy, *, grade: grading.GradeResult, status: str, status_reason: str,
    reason_codes: list[str], leverage: dict[str, Any], values: dict[str, float],
    model_id: str, route_conclusions: list[str], base_detail: dict[str, Any],
    terminal_share: float | None, revenue_yoy: float | None, profit_yoy: float | None,
) -> tuple[grading.GradeResult, str, str]:
    """R2 连续性、杠杆、悲观价值与基期异常四道护栏；触发即强制 C 级并降级状态。"""
    guardrail_notes: list[str] = []
    if leverage['exceeded']:
        grade = grading.force_grade_c(
            grade, 'leverage_guardrail',
            note=f"净有息负债占比 {leverage['ratio']:.1%} 超过杠杆护栏 {leverage['limit']:.0%}：研究价值仅供研究参考，不用于结论",
        )
        guardrail_notes.append(f"净有息负债占比 {leverage['ratio']:.1%} 超过杠杆护栏 {leverage['limit']:.0%}")
        reason_codes.append(rc.LEVERAGE_GUARDRAIL_EXCEEDED)
    hits = continuity_guardrail_reasons(
        policy, route_conclusions=route_conclusions,
        model_id=model_id, explicit_cash_sum=base_detail.get('explicit_fcff_sum'),
        terminal_share=terminal_share,
    )
    for hit in hits:
        reason_codes.append(hit['code'])
        guardrail_notes.append(hit['reason'])
    if hits:
        grade = grading.force_grade_c(
            grade, 'terminal_continuity_guardrail',
            note='；'.join((hit['reason'] for hit in hits)) + '：研究价值仅供研究参考，不用于结论',
        )
    if values['pessimistic'] <= 0:
        guardrail_notes.append(f"悲观情景每股价值 {values['pessimistic']:,.2f} 元 ≤ 0（利润率下行假设下自由现金流为负）")
        reason_codes.append(rc.PESSIMISTIC_VALUE_NONPOSITIVE)
        grade = grading.force_grade_c(
            grade, 'pessimistic_value_nonpositive', note='悲观情景价值非正：研究价值仅供研究参考，不用于结论',
        )
    anomaly_parts = base_year_anomaly(policy, revenue_yoy=revenue_yoy, profit_yoy=profit_yoy)
    if anomaly_parts:
        guardrail_notes.append('基期异常变动（' + '、'.join(anomaly_parts) + '）')
        reason_codes.append(rc.BASE_YEAR_ANOMALY)
        grade = grading.force_grade_c(
            grade, 'base_year_anomaly', note='基期口径可能断裂：按 R11 状态 partial、无法判断',
        )
    if guardrail_notes:
        if status == 'complete':
            status = 'partial'
        status_reason = '；'.join(guardrail_notes) + '。研究价值仅供研究参考，不用于结论'
    return grade, status, status_reason


def _run_policy_model(
    policy: EquityPolicy, *, record: dict[str, Any], snapshot: Snapshot, inputs: CompanyInputs,
    price: dict[str, Any], name: str | None, industry: str | None,
    history: FinancialHistory, applicability: Any, model_id: str, base_year: int,
    risk_free: dict[str, Any],
) -> dict[str, Any]:
    """折现、三档价值、勾稽、交叉检查、等级与结论；每一步都写回同一个 record。"""
    record['base_year'] = base_year
    revenue_yoy, profit_yoy = _base_year_change(record, inputs, history, base_year)
    record['inputs'] = _inputs_payload(inputs)
    discount = build_discount(policy, inputs, risk_free=risk_free['normalized'])
    record['discount'] = discount.to_dict()
    leverage = leverage_guardrail(policy, leverage_ratio(discount.net_debt, discount.market_cap))
    thresholds = [float(x) for x in policy.node('quality.leverage_guardrail')['sensitivity_thresholds']['values']]
    leverage['sensitivity'] = [{
        'threshold': threshold, 'exceeded': leverage['ratio'] > threshold,
    } for threshold in thresholds]
    record['leverage_guardrail'] = leverage
    try:
        scenarios = value_all_scenarios(
            policy, model_id=model_id, inputs=inputs, discount=discount, risk_free=risk_free['normalized'],
        )
    except PolicyModelError as exc:
        return _refuse(record, snapshot, name=name, industry=industry, reason=f'模型拒绝计算：{exc}')
    paths = growth_paths(policy, inputs)
    values = _record_scenarios(record, policy=policy, inputs=inputs, paths=paths, scenarios=scenarios)
    bridge, status, status_reason, reason_codes = _record_bridge(policy, record, history, base_year)
    cross_check, divergence = _cross_check(
        policy, model_id=model_id, inputs=inputs, discount=discount,
        base_growth=paths['base'], base_value=values['base'], risk_free=risk_free['normalized'],
    )
    record['cross_check'] = cross_check
    approx = approximations(policy, inputs=inputs, base_value=values['base'], bridge=bridge)
    record['approximations'] = approx
    grade = grading.evaluate_grade(
        policy, inputs=inputs, base_value=values['base'], divergence=divergence,
        approximation_total_per_share=approx['total_impact_per_share'],
        approximation_unquantified=tuple(approx['unquantified']),
        family=applicability.family, bank_evidence_ok=_bank_evidence_ok(snapshot),
        model_id=model_id,
    )
    grade, status, status_reason = _apply_guardrails(
        policy, grade=grade, status=status, status_reason=status_reason, reason_codes=reason_codes,
        leverage=leverage, values=values, model_id=model_id,
        route_conclusions=[r.get('conclusion') for r in record['route'].get('reasons') or []],
        base_detail=scenarios['base'].detail, terminal_share=record['terminal_share'].get('base'),
        revenue_yoy=revenue_yoy, profit_yoy=profit_yoy,
    )
    record['reason_codes'] = reason_codes
    record['grade'] = grade.to_dict()
    conclusion = grading.conclude(
        policy, grade=grade.grade, status=status, price=price['value'], values=values,
        margin=grade.margin,
    )
    conclusion['is_trial_only'] = False
    conclusion['label'] = f'正式结论（政策 {policy.policy_id}，已批准）'
    record['trial_conclusion'] = conclusion
    record['margin_sensitivity'] = grading.margin_sensitivity(
        policy, grade=grade.grade, status=status, price=price['value'], values=values,
    )
    record['sensitivity'] = _sensitivity(
        policy, model_id=model_id, inputs=inputs, discount=discount, base_path=paths['base'],
        risk_free=risk_free['normalized'], base_value=values['base'],
    )
    record['status'] = status
    record['status_reason'] = status_reason
    return record


def _route_check(
    applicability: Any, *, snapshot: Snapshot, price: dict[str, Any] | None,
    shares: float | None, history: FinancialHistory,
) -> tuple[str | None, int | None, tuple[str, str, str | None] | None]:
    """适用性、价格、股本与年报检查；通过时返回主模型与基准财年，否则给出拒绝原因。"""
    if applicability.status == 'insufficient_evidence':
        return None, None, ('insufficient_data', '缺少结构化业务证据，无法判定路线', None)
    if applicability.status == 'family_not_implemented':
        category = applicability.applicable_model_category
        return None, None, (
            'unsupported',
            f'企业族 {applicability.family} 首版未实现路线：{category}',
            category,
        )
    model_id = applicability.primary_model
    if model_id is None:
        return None, None, ('insufficient_data', '适用性判定未给出主模型', None)
    if model_id == 'bank_dividend_discount' and (not _bank_evidence_ok(snapshot)):
        return None, None, (
            'insufficient_data',
            '银行路线缺少核心一级资本充足率、不良率、拨备覆盖率或监管下限证据，按政策不给正式结论',
            None,
        )
    if price is None or price['value'] <= 0:
        return None, None, ('insufficient_data', '缺少已收盘价格，无法做现价比较', None)
    if shares is None or shares <= 0:
        return None, None, ('insufficient_data', '缺少当前总股本', None)
    if history.latest is None:
        return None, None, ('insufficient_data', '没有年报数据', None)
    return model_id, history.latest.fiscal_year, None


def evaluate_company(
    policy: EquityPolicy, *, snapshot: Snapshot | None, evidence: BusinessEvidence | None,
    macro: dict[str, Any], code: str,
) -> dict[str, Any]:
    """单只标的的政策试运行结果（数据不足也返回如实状态）。"""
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
    shares = _usable_number(snapshot, 'profile.total_shares')
    name = evidence.display_name if evidence is not None else None
    industry = evidence.industry_clue if evidence is not None else None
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
    model_id, base_year, refusal = _route_check(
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
    return _run_policy_model(
        policy, record=record, snapshot=snapshot, inputs=inputs, price=price,
        name=name, industry=industry, history=history, applicability=applicability,
        model_id=model_id, base_year=base_year, risk_free=risk_free,
    )


def _payout_stats(
    book: DividendBook, history: FinancialHistory, shares: float | None,
) -> tuple[float | None, float | None, int, float | None]:
    from engine.data.financials_dividends import par_value, year_shares
    base_year = history.latest.fiscal_year if history.latest is not None else None
    par = par_value(history, base_year) if base_year is not None else None
    pays: list[float] = []
    for entry in book.years:
        if not entry.has_annual_final or entry.ordinary_per_share <= 0:
            continue
        annual = history.year(entry.fiscal_year)
        if annual is None:
            continue
        profit = annual.number('net_profit_parent')
        if profit is None or profit <= 0:
            continue
        count = year_shares(annual, par)
        if count is None or count <= 0:
            continue
        pays.append(entry.ordinary_per_share * count / profit)
    if not pays:
        return (None, None, 0, None)
    latest = pays[0]
    mean3 = statistics.fmean(pays[:3]) if len(pays) >= 3 else statistics.fmean(pays)
    cv = None
    if len(pays) >= 2 and statistics.fmean(pays) > 0:
        cv = statistics.pstdev(pays[:3]) / statistics.fmean(pays[:3])
    return (latest, mean3, len(pays), cv)


def compute_selection_metrics(
    snapshot: Snapshot | None, history: FinancialHistory | None, book: DividendBook | None,
) -> SelectionMetrics | None:
    """最近财年经营指标：资本开支强度、现金转化与派息统计。"""
    if snapshot is None or history is None:
        return None
    shares_fact = snapshot.fact('profile.total_shares')
    shares = float(shares_fact.value) if shares_fact and shares_fact.is_usable_number else None
    latest = history.latest
    if latest is None:
        return None
    capex = latest.number('capex')
    revenue = latest.number('revenue')
    profit = latest.number('net_profit_parent')
    capex_intensity = capex / revenue if capex is not None and revenue else None
    conversion = None
    try:
        bridge = build_fcff_bridge(history, latest.fiscal_year)
        if profit and profit > 0:
            conversion = bridge.fcff / profit
    except ValuationError:
        conversion = None
    payout_latest = payout_mean = cv = None
    years_observed = 0
    if book is not None:
        payout_latest, payout_mean, years_observed, cv = _payout_stats(book, history, shares)
    return SelectionMetrics(
        capex_intensity=capex_intensity, cash_conversion=conversion, payout_latest=payout_latest,
        payout_mean_3y=payout_mean, dividend_years_observed=years_observed,
        dividend_stability_cv=cv,
    )


def price_fact(snapshot: Snapshot | None) -> dict[str, Any] | None:
    """只有「已收盘 + 数值可用」的价格才允许用于现价比较。"""
    if snapshot is None:
        return None
    fact = snapshot.fact('price.close')
    if fact is None or not fact.is_usable_number:
        return None
    bar = snapshot.fact('price.bar_status')
    if bar is not None and str(bar.value) != 'closed':
        return None
    return {
        'value': float(fact.value), 'unit': 'CNY_per_share', 'currency': fact.currency or 'CNY',
        'as_of': fact.period, 'price_type': 'close_unadjusted', 'available_at': fact.available_at,
        'source': fact.source.to_dict() if fact.source else None,
        'bar_status': str(bar.value) if bar is not None else None,
    }


__all__ = ['compute_selection_metrics', 'evaluate_company', 'price_fact']
