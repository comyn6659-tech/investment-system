# 交付入口

| 项目 | 内容 |
|---|---|
| 项目 | `/Users/comyn/Documents/投资/投资分析系统/investment-system/` |
| 本批 | 大修第一批：**拆除废料**（施工单 `batch9-demolition.md`，2026-11-22），一并验收第八批 |
| 提交 | 代码/数据/测试/文档见父提交；本文件单独提交 |
| 原则 | **只删不改**：三池成员结论/等级/合理价/悲观/乐观/买点线/名单与拆前逐项一致；账本旧记录与已批准规则逐字节不变；不留 archive/backup/old |

## 1. 删了什么（436 个已跟踪文件 + `__pycache__`/`data/cache` 残留/`data/logs`）

| 目录 | 删除 | 内容 |
|---|---:|---|
| `engine/` | 11 | `__main__`、`cli`、`diagnostics`、`assessment/`、`execution/`、`research/`、`backtest/{metrics,runner,state_machine}`、`reporting/{json_exporter,text_summary}` |
| `tools/` | 37 | 一次性工具（probe_*、render_*、预演/旧版估值、回测、试运行、修数、旧取数）；保留 12 个入口/建池脚本 |
| `tests/` | 8 | 只测被删代码或已删数据的测试文件；保留 32 个 |
| `scripts/` | 3 | `compare-capture`、`verify-clean-archive`、`verify-ledger-snapshots`（追踪不到） |
| `data/` | 280 | 9 份未批准草稿；`policy-trial`（国债序列已迁 `data/macro/`）；旧池快照 2 个与旧报告；`coverage/diagnostics/backtest/assumptions` 等历史产物 |
| `docs/archive`、`docs/evidence`、`examples/`、`SKILL.md` | 97 | 历史报告/截图/样例（`SKILL.md` 已并入 `CLAUDE.md`） |

**瘦身**：代码 `engine+tools+tests` **68,787 → 47,025 行（−21,762，−31.6%）**，233 → 177 个 .py；
data 142.1 MB → **69 MB（−52%）**，825 → 569 个文件；`data/policies` 18 → 9；`docs/` 63 → 3；测试 40 → 32 个文件。

保留：`./ask`、`./web`、`./update`、`run_annual_pools.py` 及 6 个建池/重跑脚本、`run_monitoring.py`、
安装/卸载脚本与 launchd 自检、8 份已批准规则/清单/分档、10 个账本、当前在用快照与序列、入口测试、68 题问答。
`engine/pipeline.py` 等**保留**：`./ask` 的指数/ETF 卡片调用 `Analyzer`，按施工单「以追踪结果为准」判定为在用。

## 2. 验收（拆前 vs 拆后，冻结项）

① 三池全部 232 家（质量 138/收息 142/银行 11）结论/等级/合理价/悲观/乐观/买点线 **逐项一致**；
② 三池成员名单 **一致**；③ 68 题问答 **逐字节一致**；④ 页面 overview/pools/status JSON **一致**；
⑤ `run_annual_pools.py --dry-run` 输出 **逐字节一致**。账本 10 个文件、已批准规则 8 个文件 **sha256 全部不变**。

能跑：`./update --check` `problems=[]`（launchd ok）；`./web --no-browser` 与四个接口正常；
`./ask "招商银行"` 正常（临时账本）；`run_monitoring.py check` `problems=[]`。
**测试 584 passed，用时 194.90 s**；问题集 **68/68，全部通过=True**。

## 3. 第八批验收（提交 `413e1bc`，B1–B6）与 11-20 收盘价核对

B1 回看最近 30 个交易日找缺口；B2 行情用腾讯历史日线补写并先抽样核对（误差<0.01 元）；
B3 官方序列/当日估值缺口补取、补不了记原因；B4 网络失败按 2s/5s/10s 重试 3 次、单步失败不阻断；
B5 缺口写入 update-log/`remaining_gaps`/页面/`./ask "数据状态"`；B6 含周末也补缺、行情日期逐行判断。
`data/pool-valuation/live/quotes-2026-11-20.json` 与公开源逐只核对：

| 代码 | 名称 | 快照收盘 | 新浪 | 东方财富 | 一致 |
|---|---|---:|---:|---:|---|
| 600519 | 贵州茅台 | 1485.75 | 1485.750 | 1485.75 | ✓ |
| 000001 | 平安银行 | 12.22 | 12.220 | 12.22 | ✓ |
| 601398 | 工商银行 | 9.40 | 9.400 | 9.40 | ✓ |

来源：`https://hq.sinajs.cn/list=sh600519,sz000001,sh601398`；
`https://push2his.eastmoney.com/api/qt/stock/kline/get`（`klt=101&fqt=0&beg=20261120&end=20261120`）；
快照 `source: backfill`（腾讯历史日线 `https://web.ifzq.gtimg.cn/appstock/app/fqkline/get`）。

## 4. 需要股东知道的差异

- 建池数据采集改读**已批准**规则（quality-pool-v1.2 / income-pool-v1），不再读已删草稿；
  批准记录载明参数与草稿逐项相同，当前名单/结论不受影响。
- 删除第四、五批旧快照/报告后，早期个别账本记录 `--recompute` 会如实返回「不可复算」并说明原因；
  **账本记录本身未改一字**。已批准规则逐字节未改，其中记录的国债序列历史路径由代码改指 `data/macro/`。
- 下一批起按施工单 §5：替换即同批删除旧物，DELIVERY 写删除项与净增减行数。

## 5. 复现

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider   # 584 passed
.venv/bin/python tools/run_ask_acceptance.py                                  # 68/68
./update --check && .venv/bin/python tools/run_monitoring.py check
.venv/bin/python tools/run_annual_pools.py --dry-run
```
