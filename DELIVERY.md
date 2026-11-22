# 大修第二批（上）交付：指数线只留估值位置

日期 2026-11-22｜施工单 `batch10a-index-b.md`｜开工基准 `6a25722`｜本批只删不改（按施工单决定退役的内容除外）。

## 1. 做法

- **指数线只做估值位置**：沪深300 / 中证500 / 中证1000 用中证指数官网滚动市盈率日序列；恒生科技用恒生指数公司官方月度市盈率。输出一句话 + 三个数：当前市盈率（日期）、近 5 年百分位（5 年日频窗口，分位 = 100 ×（小于 + 0.5 × 等于）/ 有效观测数）、位置分档（沿用 `index-position-bands-v1` 阈值：偏低/较低/居中/较高/偏高）；历史不足 5 年（恒生科技）照实写「历史不足，暂不给位置」。不给买点、目标点位或仓位建议。页面「指数」页改为 4 行表格，分位走势图删除。
- **ETF 不再分析**：任何 ETF 问题只回一句「系统不分析 ETF，可以问它跟踪的指数，例如沪深300。」
- **§3 顺手修复**：「哪些到了买点」「现在有什么能买」「能买什么」现在返回买点总览的候选清单（与页面同源 `_ranking(pool=all)`，无新逻辑）。
- **每日更新的指数部分**只留官方市盈率序列刷新与补缺、恒生科技月度刷新；行情与监测步骤保持不变（否则价格与监测结果无法与开工前一致）。

## 2. 删了什么（同批删净，无备份目录）

- **代码 40 个文件（engine 32 + tools 1 + tests 7）**：`engine/pipeline.py`（Analyzer）、`engine/contracts/`、`engine/identity/`、`engine/reporting/`、`engine/decision/`、`engine/models/`、`engine/assumptions/`、`engine/signals/`（候选 A）、`engine/backtest/`、`engine/series/{profile,window}.py`、`engine/web/index_trend.py`、`engine/forward/official.py`、`engine/valuation/{runner,bank}.py`；`tools/update_signal_ledger.py`；7 个只测已删功能或已删模块的测试文件。新增 2 个：`engine/ask/index_line.py`、`tests/test_index_line.py`。个股结论仍在用的少量类型/函数已搬进使用方（原因码 → `engine/policy/reason_codes.py`；筛选指标/价格 → `engine/policy/trial.py`；中文标签 → `engine/ask/plain.py`；`DataStatus` → `engine/data/facts.py`），名称识别收敛为 `engine/ask/resolve.py` 一个精简查找。
- **数据 67 个文件**：2 个账本 `candidate-a-signals.jsonl`、`official-valuation-daily.jsonl`（随施工单决定退役）；`data/evidence/`、`data/snapshots/`；`data/series` 43 个只为信号/画像服务的序列（只留三只中证指数最新官方滚动市盈率）；`engine/web/static` 的走势图脚本与样式。
- **精简**：`data/registry/instruments.json` 只留代码、简称、常用别名、范围；`data/ask/aliases.json` 去掉未使用的 `index_aliases/etf_aliases`；`data/ledger/README.md` 与 README/CLAUDE/三份 docs 同步改写。
- **保留**：`data/policy-inputs/`（监测分类与年度重跑仍直接读取，按施工单「以追踪结果为准」保留）；8 个已批准规则文件逐字节未改。

## 3. 净减行数（物理行，`wc -l`）

| | 拆前 | 拆后 | 变化 |
|---|---|---|---|
| engine | 133 文件 / 32,008 行 | 102 文件 / 23,116 行 | −8,892（−27.8%） |
| tools | 12 / 4,990 | 11 / 4,794 | −196 |
| tests | 32 / 10,024 | 26 / 7,970 | −2,054 |
| 合计 | 57,022 | 35,880 | **−21,142（−37.1%）** |

data 569 文件 / 71.2 MB → 502 文件 / 61.4 MB；docs 3 份不变；账本 10 → 8；已批准规则 8 份不变。
**2.2 万行目标**：engine 物理行 23,116，差 1,116 行未达；按代码行（非空非注释）20,388 行已低于 2.2 万。剩余全部是每天仍要跑的行情补缺、监测、三池、复算与年度重跑代码，删掉会改变本批要求冻结的行为。

## 4. 冻结验收（拆前 → 拆后）

- 232 家（好公司 138 / 收息 142 / 银行 11，去重 232）：结论、等级、三档价值、买点线、距买点线、未满足条件**逐字节一致**；232 张卡片正文**逐字节一致**。
- 页面 `/api/overview`、`/api/pools` JSON **逐字节一致**。
- 14 个常用问题：13 个逐字节一致（茅台、招行、平安银行、水星家纺、泸州老窖、宁德时代、比亚迪、好公司池、最近变动、三种排行）；「数据是哪天的」仅指数相关行变化（删「官方当日估值账本」行、指数序列改标「官方估值序列」、退役类别的旧缺口不再列出）。
- 68 题：4 题指数 + 4 题 ETF 改为新期望；4 题状态随上面的指数行变化；5 题范围外/歧义仅「身份注册表 → 精简查找表」来源措辞变化；其余逐字节一致。68/68 通过。
- 保留的 8 个账本（equity-conclusions、三池、changes、monitoring-scans、hstech-monthly-valuation、update-log）与 8 份已批准规则**逐字节未变**；两个退役账本按决定删除并写入本节。
- `run_annual_pools.py --dry-run` 输出一致；`./update --check` `problems=[]`；`run_monitoring.py check` `problems=[]` 且 scans 4 / exclusions 0 / changes 11 与拆前一致；`./web --no-browser` 6 个接口正常；`./ask "招商银行怎么样"` 卡片一致。
- 测试 **424 项全部通过，用时 161.66 秒**。

## 5. 与施工单字面清单的差异（均有据）

1. `data/policy-inputs/` 未删：监测分类（`engine/monitoring/classify.py`）与年度重跑（`build_income_pool_data.py`、`build_governance_data.py`）仍直接读取，按「以追踪结果为准」保留。
2. 施工单 §1「每日更新只保留两个步骤」实现为**指数相关步骤**只留官方市盈率序列与恒生科技月度；行情与监测保留，否则无法满足「结果与开工前一致」。
3. 指数分位按施工单改用官方日序列计算；`index-position-bands-v1` 文件逐字节未改，其 `notes` 里「月度参考池」的旧说明与现实现不再对应，已在 `docs/规则说明.md` 标注。
4. 状态卡片、范围外/歧义卡片的措辞随删除而调整（见 §4），个股/银行/三池结论未受影响。

## 6. 复现

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider   # 424 passed
./ask --no-update "沪深300 现在什么位置"   # 新格式：PE（日期）+ 近 5 年分位 + 位置
./ask --no-update "510300 能买吗"          # 一句范围说明
./ask --no-update "哪些到了买点"           # 买点总览候选清单
.venv/bin/python tools/update.py --check && .venv/bin/python tools/run_monitoring.py check
```
