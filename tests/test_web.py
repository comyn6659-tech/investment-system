"""本地页面测试：入口与只读接口、总览/三池/账本/数据状态、页面与命令行一致、
页面写账本规则、禁用词与错误请求。

页面用与终端相同的引擎；价格固定用批量快照（analysis_date=2026-11-14）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from urllib.parse import quote

import pytest

from engine.app.company_type import TYPE_ORDER
from engine.app.plain import BANNED_TERMS
from engine.app.server import DEFAULT_PORT, HOST, STATIC_DIR, create_server, start_in_thread
from engine.app.web import WebApp
from engine.ledger import paths as ledger_paths

ROOT = Path(__file__).resolve().parent.parent
REPORTS = {
    "quality": ROOT / "data" / "quality-pool" / "report.json",
    "income": ROOT / "data" / "income-pool" / "report.json",
    "bank": ROOT / "data" / "bank-pool" / "report.json",
}
EQUITY_LEDGER = ROOT / "data" / "ledger" / "equity-conclusions.jsonl"
FORBIDDEN = ("建议买入", "建议卖出", "推荐买入", "推荐卖出", "强烈推荐", "建议加仓", "建议减仓")


# --- 本地页面 ---------------------------------------------------------------
def _request(url: str, *, method: str = "GET", payload: dict | None = None, timeout: int = 180):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"content-type": "application/json"} if body else {}
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.headers.get("Content-Type") or "", response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type") or "", exc.read().decode("utf-8")


def get_json(url: str):
    status, _ctype, body = _request(url)
    return status, json.loads(body) if body else {}


def post_json(url: str, payload: dict):
    status, _ctype, body = _request(url, method="POST", payload=payload)
    return status, json.loads(body) if body else {}


def get_text(url: str):
    return _request(url)


def _api(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


@pytest.fixture(scope="module")
def web():
    app = WebApp(allow_update=False, analysis_date=date(2026, 11, 14), write_ledger=False)
    server, url, _thread = start_in_thread(app)
    try:
        yield {"app": app, "server": server, "url": url}
    finally:
        server.shutdown()
        server.server_close()


def _ledger_rows() -> list[dict]:
    return [json.loads(line) for line in EQUITY_LEDGER.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_web_entrypoint_defaults_and_non_loopback_refused(web):
    path = ROOT / "web"
    assert path.is_file() and os.access(path, os.X_OK)
    assert "engine.app.server" in path.read_text(encoding="utf-8")
    assert HOST == "127.0.0.1" and DEFAULT_PORT == 8765
    with pytest.raises(ValueError):
        create_server(web["app"], host="0.0.0.0", port=0)


def test_server_listens_on_loopback_only(web):
    host, port = web["server"].server_address[0], web["server"].server_address[1]
    assert host == "127.0.0.1"
    assert web["url"] == f"http://127.0.0.1:{port}/"
    status, payload = get_json(_api(web["url"], "api/health"))
    assert (status, payload) == (200, {"status": "ok", "host": "127.0.0.1"})


def test_web_command_starts_and_prints_local_url():
    """`./web` 一条命令启动：打印本机地址、只监听 127.0.0.1、无需其它参数。"""
    venv_python = ROOT / ".venv" / "bin" / "python"
    args = ["--no-browser", "--no-update", "--port", "0"]
    command = [str(ROOT / "web")] + args if venv_python.exists() else [sys.executable, "-m", "engine.app.server"] + args
    env = os.environ.copy()
    env.setdefault("INVESTMENT_SYSTEM_TODAY", "2026-11-14")
    process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    holder: dict[str, str] = {}
    reader = threading.Thread(target=lambda: holder.update(line=process.stdout.readline() if process.stdout else ""),
                              daemon=True)
    reader.start()
    reader.join(60)
    try:
        assert not reader.is_alive(), "启动超时（./web 没有打印地址）"
        line = holder.get("line", "")
        match = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
        assert match, f"没有打印本机地址：{line!r}"
        status, payload = get_json(f"http://127.0.0.1:{match.group(1)}/api/health")
        assert (status, payload["host"]) == (200, "127.0.0.1")
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
            process.wait(timeout=15)


def test_page_has_five_sections_assets_and_no_external_resources(web):
    status, ctype, body = get_text(web["url"])
    assert status == 200 and "text/html" in ctype
    for label in ("提问", "买点总览", "三个池", "账本", "数据状态"):
        assert label in body
    for panel in ("ask", "overview", "pools", "ledger", "status"):
        assert f'id="panel-{panel}"' in body
    assert "指数" not in body
    for element in ('id="pool-search"', 'id="pool-industry"', 'id="pool-ownership"', 'id="pool-cycle"',
                    'id="overview-pool"', 'id="overview-industry"', 'id="overview-ownership"',
                    'id="ledger-input"', 'id="modal"'):
        assert element in body, element
    assert "http://" not in body and "https://" not in body
    expected_types = {"app.js": "javascript", "style.css": "text/css"}
    for name, content_type in expected_types.items():
        status, ctype, asset = get_text(_api(web["url"], f"static/{name}"))
        assert status == 200 and content_type in ctype and asset
        assert "http://" not in asset and "https://" not in asset
    script = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    for token in ("pool-search", "data-key", "data-code", "ledger-companies", "/api/recompute", "/api/company"):
        assert token in script, token
    for label in ("买点线", "合理价", "现价/合理价", "距买点线", "按已批准规则估出的每股价值，含假设，不是精确值；",
                  "买点线 = 合理价打折后与悲观价值取低者。", "data-sort=", "overviewSortHeader(", "price_over_fair_value"):
        assert label in script, label


def test_overview_payload_groups_by_type_and_carries_filters(web):
    status, payload = get_json(_api(web["url"], "api/overview"))
    assert status == 200
    rows, types = payload["rows"], payload["types"]
    assert rows and types == [item for item in TYPE_ORDER if item in types]
    assert {"好公司型", "好公司型＋收息型", "收息型", "银行池"} <= set(types)
    for row in rows:
        assert re.fullmatch(r"\d{6}", row["code"])
        assert row["conclusion"] in ("candidate_buy_point", "wait", "avoid")
        assert row["conclusion_label"]
        assert "industry" in row and "ownership" in row and "cycle" in row
        assert row["type"] in TYPE_ORDER
        assert "fair_value" in row and "price_over_fair_value" in row
    assert [row for row in rows if row["conclusion"] == "candidate_buy_point"]
    assert payload["data_date"] and payload["card_markdown"].splitlines()[0].startswith("**结论：")


def test_overview_fair_value_uses_latest_conclusion_and_v22_for_banks(web):
    from engine.app.bank_ranking import bank_ranking_rows

    status, payload = get_json(_api(web["url"], "api/overview"))
    assert status == 200
    latest: dict[str, dict] = {}
    for record in _ledger_rows():
        latest[str(record.get("code")).zfill(6)] = record
    bank_rows = {row["code"]: row for row in bank_ranking_rows(web["app"].service)}
    for row in payload["rows"]:
        if row["code"] in bank_rows:
            expected = (bank_rows[row["code"]].get("values") or {}).get("base")
        else:
            record = latest.get(row["code"])
            expected = None
            if record is not None and record.get("record_type") != "reversal" \
                    and record.get("conclusion") in ("candidate_buy_point", "wait", "avoid"):
                expected = (record.get("values") or {}).get("base")
        assert row["fair_value"] == expected, row["code"]
        if expected is None or row["price"] is None:
            assert row["price_over_fair_value"] is None, row["code"]
        else:
            assert row["price_over_fair_value"] == pytest.approx(row["price"] / expected * 100.0), row["code"]
    # 交通银行账本里最新一条仍是 v2.1 的旧合理价 10.85；总览必须用 v2.2 基准价值 7.59。
    old = (latest.get("601328") or {}).get("values") or {}
    if (latest.get("601328") or {}).get("policy_version") != "bank-valuation-v2.2":
        jiaotong = next(row for row in payload["rows"] if row["code"] == "601328")
        assert jiaotong["fair_value"] == pytest.approx(
            bank_rows["601328"]["values"]["base"]
        )
        assert jiaotong["fair_value"] != old.get("base")
    # 没有正式结论时，合理价与现价/合理价都留空
    blank = web["app"]._overview_row(
        {"code": "600486", "name": "扬农化工", "price": 10.0, "entry": None,
         "distance": None, "conclusion": "undetermined"},
        fair_value=None,
    )
    assert blank["fair_value"] is None and blank["price_over_fair_value"] is None


def test_pools_payload_matches_reports_and_has_columns(web):
    status, payload = get_json(_api(web["url"], "api/pools"))
    assert status == 200
    expected_counts = {name: len(json.loads(path.read_text(encoding="utf-8"))["in_pool"]) for name, path in REPORTS.items()}
    for key in ("quality", "income", "bank"):
        pool = payload["pools"][key]
        assert pool["count"] == expected_counts[key]
        assert len(pool["rows"]) == pool["count"]
        assert pool["columns"]
        labels = {metric["label"] for row in pool["rows"] for metric in row["metrics"]}
        for column in pool["columns"]:
            assert column in labels
        for row in pool["rows"]:
            assert re.fullmatch(r"\d{6}", row["code"])
            assert row["name"] and row["industry"] and row["ownership"] and row["cycle"]
            assert set(row) >= {"code", "name", "industry", "ownership", "cycle", "metrics"}
    bank_labels = {metric["label"] for row in payload["pools"]["bank"]["rows"] for metric in row["metrics"]}
    assert {"不良率", "拨备覆盖率", "核心一级"} <= bank_labels


def test_company_endpoint_returns_card_and_scorecard(web):
    reference = web["app"].service
    status, payload = get_json(_api(web["url"], "api/company?code=002594&pool=quality"))
    assert status == 200 and payload["ok"] is True
    assert payload["company_type"] == "池外"
    assert payload["card"]["markdown"] == reference.ask("比亚迪怎么样").markdown
    assert payload["scorecard"]["markdown"] == reference.ask("比亚迪在不在好公司池", detail=True).markdown
    assert payload["scorecard"]["in_pool"] is False
    assert "不在好公司池" in payload["scorecard"]["markdown"]
    assert "成绩单" in payload["scorecard"]["markdown"]

    status, in_pool = get_json(_api(web["url"], "api/company?code=600519&pool=quality"))
    assert status == 200 and in_pool["company_type"] == "好公司型＋收息型"
    assert in_pool["scorecard"]["in_pool"] is True
    assert in_pool["scorecard"]["markdown"] == reference.ask("贵州茅台在不在好公司池", detail=True).markdown


def test_index_endpoint_and_status_fields_are_gone(web):
    status, _payload = get_json(_api(web["url"], "api/indices"))
    assert status == 404
    status, payload = get_json(_api(web["url"], "api/status"))
    assert status == 200
    assert "hstech" not in payload["status"] and "index_pe_series_date" not in payload["status"]


def test_ledger_endpoint_lists_and_filters_with_reversals(web):
    status, payload = get_json(_api(web["url"], "api/ledger"))
    assert status == 200 and payload["total"] >= 110
    assert payload["returned"] == payload["total"] and payload["companies"]

    status, filtered = get_json(_api(web["url"], "api/ledger?q=600486"))
    assert status == 200 and filtered["returned"] >= 2
    assert all(row["code"] == "600486" for row in filtered["rows"])
    reversals = [row for row in filtered["rows"] if row["record_type"] == "reversal"]
    assert reversals and all(row["conclusion_label"] == "无法判断（改判）" for row in reversals)

    status, by_name = get_json(_api(web["url"], "api/ledger?q=" + quote("贵州茅台")))
    assert status == 200 and by_name["returned"] >= 1
    assert all(row["name"] == "贵州茅台" for row in by_name["rows"])


def test_status_endpoint_reports_data_date_update_and_reviews(web):
    status, payload = get_json(_api(web["url"], "api/status"))
    assert status == 200
    data = payload["status"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["quote_date"])
    assert data["equity_policy"]["policy_id"] == "equity-policy-v1.1"
    assert data["equity_policy"]["approved_at"] == "2026-11-12"
    assert data["pool_rules"]["next_review_date"] == "2027-11-13"
    assert data["bank_valuation"]["review_date"] == "2027-05-31"
    assert payload["next_review_date"] == "2027-05-31"
    assert data["update"]["run_at"]


def test_page_answers_match_the_engine_and_expand_detail(web):
    service = web["app"].service
    for question in ("贵州茅台怎么样", "招商银行怎么样", "沪深300 现在什么位置", "好公司池有哪些",
                     "恒生科技", "510300 能买吗"):
        status, payload = post_json(_api(web["url"], "api/ask"), {"question": question})
        expected = service.ask(question)
        assert status == 200, question
        assert payload["markdown"] == expected.markdown, question
        assert payload["intent"]["intent"] == expected.intent.name, question
    status, payload = post_json(_api(web["url"], "api/ask"), {"question": "贵州茅台怎么样", "detail": True})
    assert status == 200 and payload["detail"] is True
    assert "【详情】" in payload["markdown"]
    assert payload["markdown"].rstrip().endswith("不构成投资建议。")


@pytest.mark.parametrize("question", ("贵州茅台怎么样", "现在有哪些候选买点"))
def test_page_cards_match_cli_output(web, question):
    status, payload = post_json(_api(web["url"], "api/ask"), {"question": question})
    assert status == 200
    run = subprocess.run([sys.executable, "-m", "engine.app", "--no-update", question],
                         cwd=ROOT, capture_output=True, text=True, timeout=180)
    assert run.returncode == 0, run.stderr[-400:]
    assert payload["markdown"] == run.stdout.rstrip("\n"), question


def test_page_ask_writes_ledger_like_ask_and_skips_repeat():
    app = WebApp(allow_update=False, analysis_date=date(2026, 11, 14), write_ledger=True)
    server, url, _thread = start_in_thread(app)
    try:
        real_before = ledger_paths.ledger_hashes()
        status, first = post_json(_api(url, "api/ask"), {"question": "贵州茅台怎么样"})
        status2, second = post_json(_api(url, "api/ask"), {"question": "贵州茅台怎么样"})
        assert (status, status2) == (200, 200)
        assert first["data"]["ledger"]["status"] in ("added", "skipped")
        assert second["data"]["ledger"]["status"] == "skipped"
        assert ledger_paths.ledger_hashes() == real_before

        ledger = ledger_paths.ledger_dir() / "equity-conclusions.jsonl"
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        matching = [row for row in rows
                    if str(row.get("code")) == "600519" and row.get("analysis_date") == "2026-11-14"]
        assert matching, "页面提问没有写账本"
        assert len({row["snapshot_id"] for row in matching}) == len(matching)
        record = matching[-1]
        assert record["policy_version"] == "equity-policy-v1.1"
        assert record["snapshot_id"] and record["values"]["base"]
        trace = record.get("trace") or {}
        assert trace.get("policy", {}).get("sha256")
        assert trace.get("quote", {}).get("price_date") == record["price_date"]
    finally:
        server.shutdown()
        server.server_close()


def test_recompute_button_matches_cli_and_reports_unknown(web):
    rows = _ledger_rows()
    record = next((row for row in rows if row.get("trace")), None) or rows[0]
    status, payload = post_json(_api(web["url"], "api/recompute"), {"record_id": record["record_id"]})
    assert status == 200
    run = subprocess.run([sys.executable, "-m", "engine.app", "--recompute", record["record_id"]],
                         cwd=ROOT, capture_output=True, text=True, timeout=240)
    assert run.returncode in (0, 1, 2), run.stderr[-400:]
    assert json.loads(run.stdout) == payload
    assert payload["status"] in ("consistent", "inconsistent", "not_recomputable")

    reversal = next((row for row in rows if row.get("record_type") == "reversal"), None)
    if reversal is not None:
        status, payload = post_json(_api(web["url"], "api/recompute"), {"record_id": reversal["record_id"]})
        assert status == 200 and payload["status"] == "not_recomputable"
    status, payload = post_json(_api(web["url"], "api/recompute"), {"record_id": "concl-doesnotexist"})
    assert status == 200 and payload["status"] == "not_found"


def test_banned_terms_absent_from_cards_static_assets_and_list(web, card):
    questions = ("贵州茅台怎么样", "华荣股份怎么样", "杰克科技怎么样", "长江电力怎么样", "云南白药怎么样",
                 "招商银行怎么样", "平安银行怎么样", "比亚迪怎么样", "京东方A怎么样", "哪些到了买点",
                 "好公司池有哪些", "银行池里谁离买点最近", "数据状态")
    problems = [
        f"{question} 出现 {term!r}"
        for question in questions
        for term in tuple(BANNED_TERMS) + FORBIDDEN
        if term in card(question).markdown
    ]
    assert not problems, "\n".join(problems)
    for name in ("index.html", "app.js", "style.css"):
        text = (STATIC_DIR / name).read_text(encoding="utf-8")
        for word in FORBIDDEN:
            assert word not in text, (name, word)
    for question in ("招商银行怎么样", "平安银行怎么样", "星河科技怎么样"):
        status, payload = post_json(_api(web["url"], "api/ask"), {"question": question})
        assert status == 200
        for word in FORBIDDEN:
            assert word not in payload["markdown"], (question, word)


def test_bad_requests_are_rejected(web):
    status, payload = post_json(_api(web["url"], "api/ask"), {"question": ""})
    assert status == 400 and payload["error"]
    assert get_json(_api(web["url"], "api/company"))[0] == 400
    status, _payload = get_json(_api(web["url"], "api/not-exist"))
    assert status == 404
