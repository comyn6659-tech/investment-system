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

第②步（三池合并 + 年度重跑）等验收通过后开始。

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
