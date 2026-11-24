# 个股正式结论账本（决策②后）

文件：`equity-conclusions.jsonl`（JSON Lines，一行一条记录，按追加顺序）。

## 规则

- 只有 `candidate` / `wait` / `avoid` 写入；`undetermined` 不写，**除非是改判记录**。
- 改判：某标的账本中最新一条是正式结论，而新一次评估为无法判断时，追加一条
  `record_type=reversal`、`conclusion=undetermined` 的记录，带原因码、中文原因、
  政策版本、快照 ID、分析日与 `reversal_of`（被改判的正式记录 id）；旧记录不改。
  从未有过正式结论的标的仍不写入无法判断。
- 同一标的、同一分析日、同一快照的同类记录：内容一致 → 跳过；内容不同 → 报冲突，拒绝覆盖。
- 每个 CLI / 对话入口的评估都会尝试写入；重复运行不会重复写。
- 结构校验（只读，见 `docs/规则说明.md` §2.6）：`.venv/bin/python` 里调用
  `ConclusionLedger("data/ledger/equity-conclusions.jsonl").check()`；结果为空表示通过。

## 字段

| 字段 | 含义 |
|---|---|
| `analysis_date` | 分析日 |
| `code` / `instrument_id` | 标的 |
| `policy_version` / `policy_digest` | 已批准政策标识与内容哈希 |
| `snapshot_id` | 所用快照 |
| `price` / `price_date` | 现价与价格日期 |
| `values` | 悲观 / 基准 / 乐观三档每股价值 |
| `grade` / `margin_of_safety` | 确定性等级与安全边际 |
| `conclusion` | candidate / wait / avoid；改判记录为 undetermined |
| `binding_condition` | 起约束条件（安全边际或悲观价值） |
| `record_type` | 正式结论省略；改判记录为 `reversal` |
| `reason_codes` / `reason` | 改判记录的原因码与中文原因 |
| `reversal_of` | 改判记录指向的旧正式记录 `record_id` |
| `record_id` | 内容哈希（不含 `recorded_at`） |
| `recorded_at` | 追加时刻（不参与哈希） |

2026-11-12 首次运行写入 7 条（海天、双汇、美的、茅台、宁德、恒瑞、中国移动）。
2026-11-13 第十批池成员估值写入 88 条（分析日 2026-11-13、批量快照 `qps-f140a9790e4015ea`），账本 95 条。
2026-11-13 第十一批对话入口实测追加 1 条（茅台，实时行情 1,435.26 元，分析日 2026-11-13）。
2026-11-13 第十一批收尾为君正集团（601216）、扬农化工（600486）各追加 1 条改判记录
（明显周期、`MODEL_FAMILY_NOT_IMPLEMENTED` + `CYCLICAL_INDUSTRY_LIST_MATCH`），
账本共 **110 条**：99 条原有记录不变 + 2026-11-14 银行 v2.1 首次写入 11 条（银行池 11 家，3 候选买点 / 8 等待）；旧记录内容不变，`--check-conclusions` 0 问题。

---

# 影子结论账本（只追加，不进入正式结论）

文件：`shadow-equity-conclusions.jsonl`（JSON Lines，一行一条影子记录）。

## 规则

- 只按 `data/policies/` 里 `status=draft_unapproved` 的个股政策（当前为
  `equity-policy-v1.2-draft.json`）重算池内非银行公司；草案未批准，影子结论不是投资建议。
- 只追加：结论或等级与该公司上一条影子记录不同才写新记录，旧记录不改。
- 与正式结论账本分开；页面与 `./ask` 都不读它，影子结果不显示给股东。
- 每日更新在正式结论刷新后跑一次；`./update --shadow` 可用仓库现有数据手动跑一次，
  并用同一批输入现算 v1.1 与草案的对照报告；`./update --shadow-report` 只读对照、不写账本。

## 字段

| 字段 | 含义 |
|---|---|
| `analysis_date` / `code` / `instrument_id` | 分析日与标的 |
| `policy_id` / `policy_file` / `policy_file_sha256` | 草案标识、文件位置与文件哈希 |
| `policy_digest` | 草案内容哈希 |
| `conclusion` / `grade` | 草案口径的结论与确定性等级 |
| `candidate_entry_price` / `base_value` / `price` / `price_date` | 买点线、基准价值、现价与价格日期 |
| `reason_codes` | 主要原因码 |
| `record_id` / `recorded_at` | 内容哈希与追加时刻 |

---

# 好公司池账本（只追加）

文件：`quality-pool.jsonl`（JSON Lines，一行一条记录）。

## 规则

- 只追加：已有记录不得修改或删除；`record_id` 是记录内容（不含 `recorded_at`）的哈希，
  `pool_hash` 是入池名单（按代码排序后逗号连接）的哈希；任一被改写都会被 `--check` 检出。
- 同一 `as_of` + 同一 `policy_id` + 同一 `snapshot_id` 只允许一条：
  内容一致 → 跳过；内容不同 → 冲突并退出。
- 入池名单是规则试运行结果，不代表买入建议；规则仍为未批准草案。

## 字段

| 字段 | 含义 |
|---|---|
| `as_of` | 快照截止日 |
| `policy_id` / `policy_digest` | 规则版本与内容哈希 |
| `snapshot_id` | 所用固定快照 |
| `counts` | 入池/未入池/待定/范围外数量 |
| `pool_codes` / `pool_hash` | 入池名单与名单哈希 |
| `record_id` | 记录内容哈希（不含 `recorded_at`） |
| `recorded_at` | 追加时刻（不参与哈希） |

命令：`./update --check`（含三池账本与名单校验）。

2026-11-12 第四批首次写入 1 条（`quality-pool-v1-draft`，入池 144）；
第五批追加 1 条（`quality-pool-v1.1-draft`，入池 120）；
第六批追加 1 条（`quality-pool-v1.2-draft`，入池 138）；
2026-11-13 决策③批准后追加 1 条（`quality-pool-v1.2`，入池 138，`pool_hash=qph-fc548bf288b854fe`），旧记录不变。

---

# 恒生科技官方月度估值账本（只追加，不参与计算）

文件：`hstech-monthly-valuation.jsonl`（JSON Lines，一行一条“月份”）。

## 规则

- 只追加；同一 `date` 只允许一条，内容一致跳过，不同则冲突。
- 记录官方指数单张（月度 PDF）的市盈率与股息率；官方不提供 PB，写 `null` 并注明原因。
- 官方月度历史不足 5 年，因此本账本只做月度前向记录；指数线只给当前市盈率，不给分位、位置或回测。

## 字段

| 字段 | 含义 |
|---|---|
| `date` / `frequency` | 官方单张数据截止日与频率（monthly） |
| `pe` / `dividend_yield_pct` | 官方市盈率与股息率 |
| `pb` / `pb_note` | 官方 PB（不提供）与原因 |
| `source_id` / `source_url` | 恒生指数有限公司官方来源 |
| `record_id` / `recorded_at` | 内容哈希与追加时刻 |

命令：`./update --check`。

---

# 前向更新运行日志（只追加）

文件：`update-log.jsonl`（JSON Lines，一行一次 `update` 运行）。

- 记录每一步（官方市盈率序列、行情快照、恒生科技月度估值；完整更新还有监测三步）的状态；
- 单步失败不阻断其他步骤，失败原因如实写入；
- 不是投资账本，不参与任何计算。

---

# 变动记录（只追加）

文件：`changes.jsonl`（JSON Lines，一行一条记录）。

- 记录出池、结论变化、财报更新、扫描失败；只追加，至少保留 1 年；
- 页面「数据状态 → 最近变动」与 `./ask "最近有什么变动"` 返回同一列表；
- 不是投资账本，不参与任何计算。

---

# 红线扫描记录（只追加）

文件：`monitoring-scans.jsonl`（JSON Lines，一行一次每周扫描）。

- 按 ISO 周去重；逐家写质押、审计意见与公告证据，汇总写覆盖家数、命中与未完成；
- 取数失败记「本周未完成」，不默认通过、也不剔除；
- 不是投资账本，不参与任何计算。

---

# 稳定收息型账本（只追加）

文件：`income-pool.jsonl`（JSON Lines，一行一条记录）。

## 规则

- 与好公司池账本相同：只追加；`record_id` 为记录内容（不含 `recorded_at`）哈希，
  `pool_hash` 为入池名单哈希；同一 `as_of` + `policy_id` + `snapshot_id` 只允许一条。
- 入池名单是规则试运行结果，不代表买入建议；规则仍为未批准草案。

## 字段

与好公司池账本相同（`as_of`、`policy_id`、`policy_digest`、`snapshot_id`、`counts`、
`pool_codes`、`pool_hash`、`record_id`、`recorded_at`）。

命令：`./update --check`（含三池账本与名单校验）。

2026-11-13 首次写入 1 条（`income-pool-v1-draft`，快照 `qps-d8fb7e3718675b93`，
入池 142，`pool_hash=iph-3a3ca849f50a9f58`）；同日决策③批准后追加 1 条
（`income-pool-v1`，入池 142，`pool_hash` 相同），旧记录不变。

---

# 银行池账本（只追加）

文件：`bank-pool.jsonl`（JSON Lines，一行一条记录）。

## 规则

- 与好公司池、稳定收息型账本相同：只追加；`record_id` 为记录内容（不含 `recorded_at`）哈希，
  `pool_hash` 为入池名单哈希；同一 `as_of` + `policy_id` + `snapshot_id` 只允许一条。
- 入池名单是规则试运行结果，不代表买入建议；规则仍为未批准草案。

命令：`./update --check`（含三池账本与名单校验）。

2026-11-13 首次写入 1 条（`bank-pool-v1-draft`，快照 `qps-dc9c12160476db8b`，
入池 11，`pool_hash=bph-13b62d2bcfb016c0`）；同日决策③批准后追加 1 条
（`bank-pool-v1`，入池 11，`pool_hash` 相同），旧记录不变。

2026-11-13 池成员批量估值首次写入 88 条（好公司池 + 收息池非银行成员，分析日 2026-11-13，
批量快照 `qps-f140a9790e4015ea`）；已有 7 条不变，账本共 95 条，`--check` 0 问题。
