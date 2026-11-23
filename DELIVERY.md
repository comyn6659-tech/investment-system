# 大修第二批（下）第①步：估值 + 账本合并（DELIVERY）

日期：2026-11-23　施工单：`设计文件/施工单与验收/batch10b-consolidate.md` §5①
本步只重组不改规则；所有业务输出与开工前（ee8c828）逐字节一致。替换即同批删除旧代码，无兼容层、无备份。

## 做法

把 7 组旧模块合并成两个包，同一件事只留一份实现：

| 新包 | 新模块（行数） | 旧来源（行数） |
|---|---|---|
| `engine/valuation` | model 561、inputs 810、evidence 556、grading 330、conclusion 233、pipeline 598、batch 367、bank 464、policy 199、reason_codes 102、freshness 87、errors 45（保留） | valuation/fcff+ddm+discounting 871、policy 3,904（equity/valuation/grading/trial/conclusion/reason_codes/freshness）、evidence 867、pool_valuation 499、bank 估值 4 文件 560 |
| `engine/ledger` | conclusions 323、paths 56、trace 152、recompute 323、`__init__` 45 | policy/conclusion_ledger 353、repro 624、ledger_paths 62 |

- 旧 26 个代码文件全部删除（`engine/policy/`、`engine/evidence/`、`engine/pool_valuation/`、`engine/repro/`、`engine/ledger_paths.py`、`engine/bank/{conclusion,inputs,history,valuation_v2}.py`、`engine/valuation/{fcff,ddm,discounting}.py`），并清掉 8 个历史空目录。
- 只改调用方 import（20 个文件）与 1 处测试内的源码路径断言；无逻辑改动。删除的两处零引用死代码：`candidate_multiple_table`、旧 `__all__` 中两个不存在的名字。

## 行数（wc -l 物理行）

| 范围 | 开工前 | 本步后 | 变化 |
|---|---:|---:|---:|
| 本步合并范围合计 | 7,341 | 5,206 | **−2,135（−29%）** |
| `engine` 全量 | 23,116 | **20,981** | −2,135（−9.2%） |
| `tools` | 4,794 | 4,794 | 0（第②步处理） |
| `tests` | 7,970 | 7,972 | +2（仅 import 行） |

上表是第①步交付时的行数；①-补按职责拆分后，各文件行数见文末“①-补”一节。

参考上限：valuation ≤3,000、ledger ≤600。实际 valuation 4,353、ledger 899，比参考上限多 1,652 行。差额来自“每项政策计算只留一份”后仍必须保留的部分：三情景与近似项（R4）、敏感性网格、政策校验、复算与追溯。继续压只能删披露计算或改输出，按施工单 §1 先报告差距，不凑数。全批 ≤12,000 行仍需第②③步在各自参考上限之外再压缩约 1,600 行。

## 验收（全部通过）

- 232 家三池成员卡片全文、三档价值/买点线/结论逐字节一致；68 题问答、14 个常用问题逐字节一致。
- 页面 overview/pools/status/indices 四个接口 JSON 逐字节一致；池页 4 行未变。
- 三池用已提交快照离线重跑（quality/income/bank，`--dry-run --no-ledger`）名单与逐条判定一致（报告仅 `generated_at` 不同）。
- 最近一次红线扫描（2026-11-17，232/232）按存储证据离线重放，逐家状态全部一致。
- 8 个账本、8 份已批准规则文件逐字节不变；`data/` 文件哈希不变；测试未写入真实账本。
- `./ask` 银行/指数/ETF/买点 4 类命令输出一致；`./update --check` 无问题。
- 测试 424 passed（171.7 秒），步骤③再按新结构重写并压到 ≤60 秒。

## 复现

基线工具在仓库外：`/tmp/batch10b/{capture.py,compare.py}`。验收命令：
`.venv/bin/python /tmp/batch10b/capture.py "$PWD" /tmp/batch10b/after1b` 后运行 `compare.py /tmp/batch10b/before /tmp/batch10b/after1b`（输出 `ALL FROZEN OUTPUTS IDENTICAL`）。

## 下一步

第②步（三池合并 + 年度重跑）已完成，见下文；第③步（data + monitor + app + 测试重写）等本步验收通过后开始。

## ①-补（2026-11-23 验收意见：结果通过，6 处代码质量先改）

只重构不改结果。改完基线逐字节复核通过，可进入第②步。

### 6 处修改

1. **超长函数 8 个全部拆到 ≤80 行**：`pipeline.evaluate_company` 289→61、`inputs.extract_inputs` 257→66、`grading.evaluate_grade` 171→69、`bank.value_bank` 164→73、`inputs.value_scenario` 122→17（拆出 `_fcff_scenario` 56、`_dividend_scenario` 55）、`batch.build_snapshot` 103→37、`evidence.decide` 91→16、`pipeline._approximations` 89→36（移入新 `approximations.py`）。拆出的都是命名单元：前置检查、报表比率、债务/现金窗口、估值路线、事实清单、护栏等。
2. **超长文件**：`inputs.py` 810→498，按职责拆成 `company.py` 32、`macro.py` 66、`discount.py` 96、`forecast.py` 111、`scenarios.py` 200；估值包最大文件 595 行（`pipeline.py`），全部 ≤600。
3. **写死日期**：`batch.py` 报告期兜底删除——季报表取不到 `report_date` 直接报错并写清是哪张表；快照 `as_of` 同样只认清单/显式覆盖，取不到就报错。卡片“+ 2026 三季报”改为从批量快照最新季报期推导（对 5,225 只逐一核对，输出条件与文字完全相同）；业务证据 `as_of` 取快照清单；`quality.cycle` 合成证据与验收工具不再写死日期。剩余 35 处日期字面量都是来源/批准日期文案（改了会改冻结卡片）或历史注释，不是取数兜底。
4. **静默吞错**：`policy.validate` 的 `except PolicyError: pass` 改为把错误写进 `problems` 返回；顺带修正这组数值校验此前读不到裸数字叶子（A/B 级安全边际）而实际未执行的问题，`_number` 同时支持 `{"value": …}` 与裸标量。已批准政策 `validate()` 仍返回 0 个 problems。
5. **旧名与双重别名**：`BankValuationV2Error`→`BankValuationError`；`DEFAULT_POLICY = POLICY`→只留 `POLICY`；`LEGACY_INPUTS/HISTORY`→`DEFAULT_INPUTS_FILE/DEFAULT_HISTORY_FILE`；三处报错文案统一为“银行估值 v2.1”。
6. **模块说明**：删去“合并自 engine.bank…”类来历，valuation/ledger 各模块开头统一写“它负责什么”。

### 自检数字

| 项 | 数字 |
|---|---|
| 最大文件行数（valuation / ledger） | 595（`pipeline.py`） / 332（`recompute.py`）；无文件 >600 |
| 最大函数行数（valuation / ledger） | 78（`conclusion.append_evaluation`）；无函数 >80 |
| 重复代码（valuation / ledger） | 重复函数体 0 组；≥6 行重复语句块 4 处，全是 `conclusions.py` 两个记录类同名字段的 `from_dict`（结构性同形，未动语义） |
| 重复代码（全 engine） | ≥3 行重复函数体 17 组，集中在第②步要合并的 quality/income/bank 三套池逻辑（15 组），monitoring、forward 各 1 组 |
| 行数 | engine 20,981→**21,486**（+505，拆分本身的 def/签名/docstring/return 开销）；valuation 4,849、ledger 905；比参考上限多 2,154 行，按 §1 报告差距，不删功能凑数 |
| 测试 | **424 passed**（159.8 秒） |
| `./update --check` | `problems: []` |
| 基线比对 | 18/18 artifacts 逐字节一致：`checked 18 baseline artifacts / ALL FROZEN OUTPUTS IDENTICAL` |
| 全市场逐条差分 | 5,225 只 ×（快照 + 业务证据 + 完整估值记录）+ 42 家银行估值，共 5,269 行，与修改前源码 **0 处差异** |
| 账本/规则/data | 8 个账本、8 份已批准规则、`data/` 哈希均不变 |

### 复现

`.venv/bin/python /tmp/batch10b/capture.py "$PWD" /tmp/batch10b/after_fix2`，再 `compare.py /tmp/batch10b/before /tmp/batch10b/after_fix2`（输出 `ALL FROZEN OUTPUTS IDENTICAL`）；逐条差分用 `/tmp/batch10b/dump_full.py` + `cmp_dump.py`（只归一化异常回溯的路径行）。

## ②（2026-11-23：三池合并 + 年度重跑）

按施工单 §1/§5② 把三池与年度重跑合并进 `engine/pools`，同批删除旧包与 `tools/` 的建池/重跑脚本；只改组织，不改规则与输出。

### 做法

- **三池共用一个筛选器**：`screener.evaluate_company / evaluate_pool` 只实现一次（范围、条件判定、状态、漏斗、只差一条、敏感性、测试集）；银行池不再有独立评估器，只由规则文件的范围口径与指标集区分。
- **指标只算一份**：`common.py`（ROE、亏损、分红、负债、审计、处罚、质押）＋`metrics.py`（好公司/收息）＋`bank_metrics.py`（银行专项）；阈值与观察年数全部来自政策 JSON。
- **读快照、写账本各一份**：`snapshot.py` 统一读/建快照（valuation、monitoring 也改用同一实现）；`ledger.py` 统一追加与复查三本池账本。
- **年度重跑并入 `./update --annual`**：按好公司池 → 稳定收息池 → 银行池顺序重跑并追加账本；`--dry-run` 只打印 3 个步骤。
- **同批删除**：`engine/quality`、`engine/income`、`engine/bank` 共 20 个文件 4,017 行；`tools/build_*`、`tools/run_*_pool`、`tools/run_annual_pools.py` 共 8 个脚本 4,338 行。删前核对：这些抓取脚本在干净检出（`data/cache` 为空）上缺 universe 表、硬编码旧快照路径，已无法完成全量重建；池快照以已提交文件为准，年度重跑不再重建快照。如需恢复全量抓取，另开施工单。
- 更新调用方 5 个文件（ask 服务、监测批量/银行输入、估值批量/银行）与 6 个测试文件的 import；删掉只测已删脚本的 2 个用例。`docs/` 的年度重跑与自检命令已同步改为 `./update --annual` / `./update --check`；`data/*/README` 里的旧模块路径留到第③步文档统一更新（本步不改 `data/` 任何文件，保证哈希不变）。

### 行数（wc -l 物理行）

| 范围 | 开工前 | 本步后 | 变化 |
|---|---:|---:|---:|
| `engine` 全量 | 21,486 | **20,650** | **−836** |
| `engine/pools` | 4,017（20 文件，三个包） | **3,185（14 文件）** | **−832** |
| 其中筛选/指标/判定/报告/账本/运行 | — | 2,448 | 在 2,500 参考上限内 |
| 其中快照表格读写与公司对象构造 | — | 737 | 施工单把建池快照放在 pools |
| `tools` | 4,794 | 468 | −4,326 |
| `tests` | 7,969 | 7,921 | −48 |

**12,000 行差距（按 §1 报告，不凑数）**：engine 还剩 20,650，距 12,000 差 8,650。第③步 data/monitor/app 当前合计 11,711 行，即使压到参考上限 2,500+1,800+2,000=6,300，全量也只能到约 15,239；且第①步 valuation 4,849、ledger 905 已比各自参考上限多 1,957。§1 参考上限之和本身是 12,400，与 12,000 矛盾。再往下只能删披露/报告素材或改输出；请决定接受 15,000 量级，还是调整目标/放宽范围。

### 验收

- **三池离线重跑**：5,225 只 × 3 池的 `status`/`reason`/逐条 condition（value、threshold、distance、missing、reason）/metrics、counts、funnel、near_misses、sensitivity、industry_distribution、test_set，以及 report.json（只归一日志时间 `generated_at`），与开工前逐项相同；临时基线比对 **0 差异**。
- **18 项既有基线**：14 项逐字节一致（页面 overview/pools/status、14 个常用问题、232 家卡片、账本/政策哈希、`./update --check`、ask CLI 等）。其余 4 项都是被删命令自身的输出，按施工单替换后不再存在：`09-annual-dry-run.txt`（旧 6 步“重建→重跑”→ 新 3 步“重跑”）、三个 `20-pool-*.json`（旧 `tools/run_*_pool.py` 的 stdout/报告）。新的等价物是 `engine.pools.runner`，其报告已由上面的逐项比对覆盖。
- **账本/规则**：三本池账本与其余 5 本账本、8 份已批准政策哈希不变。`./update --annual` 实跑：入池 138/142/11，三本账本均为“跳过（已存在）”、未新增记录；跑完已恢复 `data/*/report.json`（未提交数据变化）。
- **命令**：`./update --check` 无问题（输出与基线逐字节一致，07 项已复核）；`./update --annual --dry-run` 正常列出 3 个步骤；`./ask`、`./web` 输出与基线一致。
- **测试**：**422 passed**（227.7 秒；第③步按新结构重写并压到 ≤60 秒）。

### 自检（§6）

| 项 | 数字 |
|---|---|
| 最大文件（pools / engine） | 555（`screener.py`，≤600） / 2,148（`ask/service.py`，第③步处理） |
| 最大函数（pools / engine） | 74（`build_companies`，≤80） / 179（`financials/bridge.py`，第③步处理） |
| 嵌套层数（pools） | ≤4 层 |
| 重复代码（pools） | 重复函数体 0 组；≥10 行重复语句块 0 处 |
| 重复代码（engine 全量） | 重复函数体 11 组（开工前 17 组，减少 6 组）；池相关只剩 2 行的 `canonical_json`，其余都在第③步模块 |
| 兼容层/旧名/死代码 | 无；同时删掉未用的模型序列化、policy 辅助方法与 `runner.check_pool` |

### 复现

- 池逐项：用仓库外 `/tmp/batch10b/step2_capture_after.py` 重新抓取，与 `step2_before/step2_pools.json` 逐字段比对（`0 差异`；开工前基线由旧源码抓取，已固定）。
- 18 项：`capture.py` → `compare.py`（4 项已删命令输出除外）。
- 命令：`./update --check`、`./update --annual --dry-run`、`.venv/bin/python -m pytest -q`。

## T1 第②步收尾
提交：420d4d0
改了：
- engine/pools/collect.py +489/−0（新增）
- engine/pools/rebuild.py +325/−0（新增）
- engine/pools/progress.py +22/−0（新增）
- engine/pools/runner.py +43/−24
- engine/pools/ledger.py +5/−4
- engine/pools/common.py +121/−31
- engine/pools/metrics.py +54/−104
- engine/pools/bank_metrics.py +41/−68
- engine/monitoring/sources.py +6/−6
- engine/monitoring/earnings_source.py +49/−3
- tools/update.py +3/−1
- tests/test_pools_rebuild.py +211/−0（新增）
- tests/test_approval_and_hstech.py +7/−6
- docs/维护说明.md +18/−11
- docs/规则说明.md +5/−4
净增减：engine 20,650 → 21,565（+915）
自检：最大文件 555 行（engine/pools/screener.py）；最大函数 74 行（engine/pools/build.py:build_companies）；quality.py 重复窗口 0（engine/pools 范围）；本任务测试 86 个通过（1 个数据相关失败见「没做/存疑」）
没做/存疑：按任务卡未跑 `--rehearse`（交验收方）。`tests/test_approval_and_hstech.py::test_csi_pe_series_unchanged` 失败：工作区每日自动更新（18:30 启动，未提交）已把 `data/series/` 追加到 2026-11-23，断言仍指向 11-20 冻结序列；以 HEAD 数据 + 本次代码单跑该用例通过，与本次改动无关。工作区 `data/` 改动按任务卡未回滚、未提交。

## T2a 取数四个包合成 engine/data
提交：6fe4f17
改了：
- engine/data/http.py +175/−0（新增：联网请求与重试只此一份，合并 forward/retry.py 与 monitoring/sources.py 的 get_json/_get_text；可重试的网络错误才重试，567 直接抛出，429 加长等待）
- engine/forward/retry.py +0/−80（删除，并入 engine/data/http.py）
- engine/forward/quotes.py → engine/data/quotes.py +3/−3（只改 import）
- engine/forward/hstech.py → engine/data/hstech.py +3/−3（只改 import 与一处失效的 tools 引用）
- engine/forward/series.py → engine/data/index_series.py +3/−3（只改 import）
- engine/forward/update.py → engine/data/daily_update.py +3/−3（只改 import；series 改名 index_series）
- engine/forward/calendar.py → engine/data/trading_calendar.py +0/−0
- engine/forward/gaps.py → engine/data/trading_days.py +1/−1（只改 import）
- engine/forward/launchd.py → engine/data/launchd.py +0/−0
- engine/financials/annual.py → engine/data/financials_annual.py +3/−3（只改 import）
- engine/financials/bridge.py → engine/data/financials_bridge.py +1/−1（只改 import）
- engine/financials/dividends.py → engine/data/financials_dividends.py +0/−0
- engine/financials/periods.py → engine/data/financials_periods.py +0/−0
- engine/series/models.py → engine/data/series_store.py +0/−0
- engine/forward/__init__.py、engine/financials/__init__.py、engine/series/__init__.py +0/−3（删三个旧包，不留转发壳、不留旧包名）
- engine/monitoring/sources.py +15/−76（改为从 engine.data.http 导入；删掉本文件里的 get_json/_get_text/节流/UA；质押逐条重试改走 retry_call，失败仍写明原因）
- engine/monitoring/earnings_source.py +1/−1（只改 import）
- engine/pools/collect.py +2/−1（只改 import）
- engine/pools/runner.py +38/−8（年度重跑首行改为计划；[n/5] 各步真正开始时才打印；预演不打印第 5 步；删除预演分支用不到的 source 变量）
- engine/ask/service.py +7/−7、engine/ask/index_line.py +1/−1、engine/web/app.py +1/−1、engine/valuation/batch.py +1/−1、engine/valuation/freshness.py +1/−1、engine/valuation/inputs.py +2/−2、engine/valuation/pipeline.py +4/−4（只改 import）
- tests/test_applicability.py +1/−1、tests/test_approval_and_hstech.py +1/−1、tests/test_batch7_hotfix.py +1/−1、tests/test_batch8_hotfix.py +6/−5、tests/test_forward_update.py +3/−3、tests/test_index_line.py +1/−1、tests/test_usability.py +3/−3、tests/test_valuation_kernel.py +2/−2（只改 import）
- tools/update.py +2/−2（只改 import）
净增减：engine 21,565 → 21,627（+62）
自检：最大文件 857 行（engine/data/quotes.py）；最大函数 179 行（engine/data/financials_bridge.py:build_fcff_bridge）；quality.py 重复窗口 0（engine/data 范围）；本任务测试 133 个中 131 个通过
没做/存疑：
- 两个数据相关失败：`tests/test_index_line.py::test_three_csi_indices_have_official_pe_series_only` 与 `tests/test_approval_and_hstech.py::test_csi_pe_series_unchanged`。工作区每日自动更新（未提交）已把 `data/series/` 追加到 2026-11-23，断言仍指向 11-20 冻结序列；在 HEAD 数据的临时副本（git worktree，不含未提交数据）上用本任务代码跑**全套 424 passed**（172.6 秒），两例均通过，与本次改动无关。工作区 `data/` 按任务卡未回滚、未提交。
- 年度重跑第 2 步的打印位置：新快照在 `rebuild_pool` 内与抓数据同一次调用（先抓数、建快照、筛选），runner 看不到“开始建快照”的独立时刻；因此 [1/5]、[2/5] 在重建开始时按序打印，[3/5]、[4/5]、[5/5] 由 `run_pool` 在筛选/写报告/追加账本真正开始时回调打印。若要求第 2 步单独打印，需要改 `engine/pools/rebuild.py`（本任务文件清单外），请验收方定。
- 本任务 5 个 >80 行函数（bridge 179、quotes refresh 157、quotes _backfill 123、dividends 97、update run 87）与 quotes.py 857 行、_backfill 嵌套 6 层，都是任务卡 T2b 已列、本次只搬家未拆。`engine/data` 现 18 文件 3,916 行，高于 §1 参考上限 2,500；T2b 拆完 quotes 后约 3,660，仍高于参考值，原因是不删取数功能就无法再压。
- `engine/data/facts.py:validate` 被 quality.py 记 6 层嵌套：它是 if/elif 链，被计数器逐级相加，不是真实嵌套（既有代码，未动）。
- `docs/维护说明.md` 第 360 行仍写 `engine.forward.quotes.expected_price_date`；按任务卡只改 engine/、tests/、tools/update.py 的 import，文档留到 T7。
- 命令：`./update --check` 无问题；`./update --annual --dry-run` 首行为“计划：抓取数据 → 新快照 → 筛选 → 报告 → 追加账本（预演不追加）”，随后 [1/5]–[4/5]，不打印 [5/5]。按任务卡未跑真实联网演练（交验收方）。

## T2b 取数里的超长函数拆开
提交：8429c47
改了：
- engine/data/quotes.py +167/−450（857 → 574 行；`refresh` 157 → 26 行，拆出 `_refresh_base`/`_backfill_base`/`_skipped_result`/`_backfill_failed`/`_unfilled_result`/`_covered_result`/`_existing_entry`/`_snapshot_result`/`_write_live_snapshot`/`_live_snapshot_result`；补缺移到新模块）
- engine/data/quote_backfill.py +390/−0（新增：补缺实现；`_backfill` 123 行、嵌套 6 层拆成 `fill_missing`/`_context`/`_validate_day`/`_archived_reference`/`_rows_from_live`/`_rows_from_history`/`_write_days`/`_write_backfill`，均 ≤52 行、嵌套 ≤3）
- engine/data/quote_payload.py +75/−0（新增：实时快照与补缺快照的载荷构造与内容哈希）
- engine/data/quote_common.py +24/−0（新增：来源地址、快照版本、核对样本与错误类型，供三个行情模块共用）
- engine/data/financials_bridge.py +142/−52（`build_fcff_bridge` 179 → 54 行，拆出 `_ebit_parts`/`_nwc_bridge`/`_ebit_bridge_lines`/`_cashflow_bridge_lines`）
- engine/data/financials_dividends.py +74/−15（`build_dividend_book` 97 → 27 行，拆出 `_partition_dividends`/`_year_distributions`/`_ltm_paid`/`_dividend_notes`）
- engine/data/daily_update.py +38/−19（`run` 87 → 37 行，拆出 `_run_steps`/`_overall_status`/`_remaining_gaps`）
净增减：engine 21,627 → 22,001（+374）
自检：最大文件 574 行（engine/data/quotes.py）；最大函数 75 行（engine/data/index_series.py:refresh_official_series）；quality.py 重复窗口 0（engine/data 范围）；本任务测试 133 个中 131 个通过
没做/存疑：
- 两个数据相关失败：`tests/test_index_line.py::test_three_csi_indices_have_official_pe_series_only` 与 `tests/test_approval_and_hstech.py::test_csi_pe_series_unchanged`——工作区每日自动更新的未提交数据已把 `data/series/` 追加到 2026-11-23，断言仍指向 11-20；在 HEAD 数据的临时副本上用本任务代码跑**全套 424 passed**（168.3 秒），两例均通过，与本次改动无关。工作区 `data/` 按任务卡未回滚、未提交。
- 5 个目标函数已都在 80 行内：`refresh` 26、`_backfill` 入口 `fill_missing` 7（其下最大 52）、`build_fcff_bridge` 54、`build_dividend_book` 27、`run` 37；`_backfill` 原 6 层嵌套现最大 3 层。行数比 T2a 多 374 行是拆函数本身（def、文档、空行），没有新增功能；`engine/data` 4,290 行仍高于 §1 参考上限 2,500（原因见 T2a 回报）。
- 测试文件 0 改动：补缺依赖改用 `BackfillEnv` 在调用时注入，测试照旧替换 `quotes` 上的 `fetch_quotes`/`fetch_history`/`_codes`/`_names`/`LIVE_DIR` 即可生效。
- 拆分时按 §6 删了 3 处死代码：`_backfill` 第一次样本历史取数的 `history_errors` 从未被使用（现在只在“取不到任何收盘价”的失败原因里附上失败明细，正常路径输出不变）；`refresh` 里第二个 `if skip_network:` 分支不可达（前面已提前返回）；补缺后重算的 `expected` 未被使用。算法与正常路径输出未变，全套 424 passed 佐证。
- `engine/data/facts.py:validate` 被 quality.py 记 6 层嵌套，是 if/elif 链被计数器逐级相加（既有代码，未动）。
- 命令：`./update --check` 无问题；`./update --annual --dry-run` 首行计划、随后 [1/5]–[4/5]。按任务卡未跑真实联网演练（交验收方）。

## T3 监测包改名 engine/monitor 并去屎山
提交：9075a9b
改了：
- engine/monitoring/ → engine/monitor/（16 个文件整包改名，删旧包、不留转发壳；engine/、tests/、tools/ 的 import 全部改新路径）
- engine/monitor/sources.py +201/−314（703 → 590 行；`_pledge` 120 行拆成 `_pledge`/`_pledge_from_committed`/`_pledge_from_announcements`/`_latest_pledge`；2 处 ≥10 行重复的 `classify_event` 调用合并为 `_classified`；`_sina_events` 拆出 `_sina_list_rows`（嵌套 5 → 3/2 层）；删 2 个未使用 URL 常量；已提交快照读取移入新模块）
- engine/monitor/snapshots.py +135/−0（新增：三池当前快照、治理表（质押/审计/处罚）、股本与取数日期的只读实现，原属 sources.py）
- engine/monitor/pledge.py +147/−0（新增：质押基准日、明细日期解析、股东名归一、基准日后新旧比较，原属 sources.py）
- engine/monitor/classify.py +163/−70（311 → 404 行；`classify_event` 108 → 71 行，拆出 `_decide`/`_pending_basis`/`_tally`/`_identity`；删未使用的 `clean` 局部变量）
- engine/monitor/redline.py +110/−85（266 → 291 行；`evaluate_member` 94 → 29 行、嵌套 5 → 0，拆出 `_penalty_findings`/`_audit_findings`/`_pledge_findings`）
- engine/monitor/bank_inputs.py +236/−207（207 → 236 行；`refresh_inputs` 112 → 47 行，拆出 `_refresh_row`/`_write_roe_fields`/`_write_inputs`；`_write_json`/`_num` 移到共用位置）
- engine/monitor/batch.py +113/−82（346 → 377 行；`build_earnings_snapshot` 123 → 75 行，拆出 `_write_new_statements`/`_switch_pointer`/`_updated_build_stats`）
- engine/monitor/scanner.py +68/−58（229 → 239 行；`run_scan` 91 → 54 行，拆出 `_exclusion_entries`/`_scan_record`/`_notify_hits`）
- engine/monitor/earnings.py +74/−50（257 → 281 行；`run_due_earnings` 85 → 61 行，拆出 `_apply_season`/`_next_seasons`）
- engine/monitor/changes.py +3/−8、conclusions.py +5/−10、ledger.py +6/−10、earnings_source.py +3/−4、notify.py +1/−1、__init__.py +1/−1、pools.py +1/−1、models.py 0、policy.py 0（删 `_now`、改时钟来源；notify 删未使用的 `Sequence`）
- engine/data/jsonio.py +23/−0（新增：`write_json`，清单 JSON 的唯一写入实现）
- engine/data/numeric.py +14/−0（新增 `optional_float`，并入原 bank_inputs 的 `_num` 语义）
- engine/data/daily_update.py +6/−11、hstech.py +4/−10、index_series.py +5/−10、quotes.py +7/−12、trading_days.py +2/−7（删 `_now`/`TZ`/`ZoneInfo`，改走 engine/clock.now）
- engine/ask/service.py +4/−12（删 `_now`/`TZ`/`ZoneInfo`，统一 engine/clock.now）
- engine/pools/collect.py +5/−5、tools/update.py +1/−1、tools/run_monitoring.py +5/−5、tests/test_monitoring.py +13/−13、tests/test_monitoring_rework.py +8/−8、tests/test_pools_rebuild.py +2/−2（只改 import）
净增减：engine 22,001 → 22,370（+369）
自检：最大文件 590 行（engine/monitor/sources.py；engine 全域最大仍是 engine/ask/service.py 2,140 行，归 T4）；最大函数 79 行（engine/monitor/conclusions.py:refresh_conclusions；engine 全域最大仍是 engine/ask/service.py:_bank_card 132 行，归 T4）；quality.py 重复窗口 0（engine/monitor 范围；engine 全域 3 个全在 engine/ask/service.py，归 T4）；本任务测试 74 个通过
没做/存疑：
- 两个数据相关失败（既有，与本次改动无关）：`tests/test_index_line.py::test_three_csi_indices_have_official_pe_series_only` 与 `tests/test_approval_and_hstech.py::test_csi_pe_series_unchanged`。工作区每日自动更新（未提交）已把 `data/series/` 追加到 2026-11-23，断言仍指向 11-20 冻结序列；在 HEAD 数据的临时副本（git worktree，不含未提交数据）上换上本次 engine 跑这两个文件 **18 passed**，而把本次 engine 换成 HEAD engine 在同一副本上也是 18 passed，说明失败只来自未提交数据。全套 424 个中 422 通过。工作区 `data/` 按任务卡未回滚、未提交。
- 时钟口径的一处「行为变化」（任务卡第 3 条要求的统一）：14 份 `_now()` 原来直接 `datetime.now(TZ)`、不认 `INVESTMENT_SYSTEM_TODAY`；现在全部走 `engine/clock.now`，测试/复现时日期覆盖会生效。`engine/monitor/earnings.py` 里 2 处 `date.today()`（`applied_seasons` 与 `change_entry` 的默认值）也是同一口径问题，一并改成同一时钟；正常调用都显式传日期，路径不变。
- 新增 `engine/data/jsonio.py` 不在任务卡「只动」清单的文件之内，但任务卡第 3 条明确要求「`_write_json` 只留一份放 engine/data」；若验收方要求放到别处或并入既有文件，请指出，改动很小。`engine/monitor/snapshots.py`、`engine/monitor/pledge.py` 在改名后的包内。
- 按 §6 删的死代码：`evaluate_member` 里未使用的 `red_lines` 与 `penalty_rule`（后者原本会触发 `red_line("penalty")` 校验）、`classify_event` 里未使用的 `clean`、sources.py 未使用的 `SINA_DETAIL`/`CONTROLLER_URL`、notify.py 未使用的 `Sequence`。判定逻辑与输出未变。
- `tools/run_monitoring.py` 仍有第 15 份 `_now`（不在 engine 内，任务卡写「engine 里全部 `_now()` 删掉」，且 T5 会删掉 tools/）；若要一并改，请点头。
- `docs/维护说明.md:113` 仍写 `engine/monitoring/classify.py`；任务卡只允许动 engine/，文档按计划归 T7。
- 命令：`./update --check` 无问题（problems: []）。`./update --scan --dry-run` 这个命令不存在（任务卡写「若有」），未跑；也未跑任何联网演练（`tools/run_monitoring.py scan --dry-run` 会真实联网，按任务卡第 4 条交验收方）。
- 行数 +369 全部来自拆函数与新增模块的 def/文档/空行，没有新增功能；engine/monitor 由 16 文件 3,438 行变为 18 文件 3,804 行，仍高于 §1 参考上限 1,800（不删功能压不下去，原因同 T2a/T2b）。
