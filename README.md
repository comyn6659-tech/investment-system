# investment-system

一个**规则化**的 A 股价值投资分析引擎：先按已批准的规则筛出三类股票池（好公司池 / 稳定收息池 / 银行池），再按已批准的估值规则判断现价离买点有多远。

> **免责声明**：本项目是个人研究工具，所有输出**不构成投资建议**。规则、参数和数据都可能有错或过时，据此投资的盈亏由使用者自负。

## 特点

- **规则化，不调用大模型**：所有结论由「已批准的固定规则 + 已提交的固定数据」重算，同样的输入得到同样的结果，每个数字都能复核；规则未批准时不写正式账本（个股 v2.0 与银行 v3.0 已于 2026-12-01 批准）。
- **先分类，再下结论**：个股与银行卡片第一行按已批准的三池名单标注类型。
- **银行单独估值**：银行池 11 家按银行专用估值 v3.0（修订 1，只看市净率历史分位）给结论。
- **只做前向验证**：不用历史回测调参数；结论账本只追加、不修改；`./update --review` 按固定指标出复盘报告，2027-05-31 首次人工复盘。
- **持续监测**：红线事件周度扫描、财报季自动更新、最近变动汇总。
- **范围克制**：不做指数与 ETF；券商、保险、强周期与困境公司不给个股结论。
- **本机页面**：`./web` 只监听 127.0.0.1，与终端用同一套引擎、同一套账本规则。

## 环境要求

- macOS 或 Linux（每日自动更新只支持 macOS 的 launchd；Linux 可以手动运行 `./update` 或自己配 cron）
- Python 3.12（最低 3.11）
- 运行只用 Python 标准库，不需要安装第三方包；跑测试需要 pytest
- 刷新数据需要联网（东方财富、新浪财经、中证指数官网等公开信息）；加 `--no-update` 可以只用已提交的数据离线查询

## 安装

```bash
git clone https://github.com/comyn6659-tech/investment-system.git
cd investment-system

# 虚拟环境必须建在项目根目录、名字必须是 .venv（三个入口脚本会用 .venv/bin/python）
python3.12 -m venv .venv
.venv/bin/python -m pip install pytest==9.2.0    # 可选：跑测试用
```

`requirements-data.txt` 记录的是取数工具链的锁定版本；上面三个命令都只用标准库，不需要安装它。

## 快速开始

以下命令都在项目根目录执行：

```bash
./ask "招商银行怎么样"                      # 输出一张分析卡片
./ask --detail "茅台怎么样"                 # 展开计算细节（另有 --json / --no-update / --recompute）
./ask --no-update "格力在不在好公司池"       # 不联网，只用已提交的数据
./web                                      # 打开本机网页（只监听 127.0.0.1，关闭终端即停止）
./update                                   # 刷新前向数据并自动入账（另有 --check / --scan / --annual / --review / --dry-run）
```

每日 18:30 自动更新（仅 macOS，需手动安装一次）：

```bash
scripts/install-daily-update.sh --dry-run   # 先看看会装什么
scripts/install-daily-update.sh             # 安装
scripts/uninstall-daily-update.sh           # 卸载
```

每日更新成功后，`data/` 的改动会自动做一次本地 git 提交（「每日数据 YYYY-MM-DD」），不会推送到远程。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/使用说明.md](docs/使用说明.md) | 三个命令、支持的问法、卡片怎么读、四种结论 |
| [docs/规则说明.md](docs/规则说明.md) | 当前规则（个股 v2.0、三池、银行 v3.0、监测与财报季、周期清单 v2）、决策记录、已知局限 |
| [docs/维护说明.md](docs/维护说明.md) | 每日更新与入账、`./update` 各命令、年度重跑、半年更新、复盘（`--review`）、出错处理 |

给 Claude Code 等 AI 助手的对话规则只有根目录一份：[CLAUDE.md](CLAUDE.md)。变更明细见 git 提交历史。

## 目录结构

```text
engine/        运行时代码（只用标准库；内部不调用大模型）
data/          已提交的固定数据：快照、政策、账本、注册表、宏观数据与复盘报告（data/reviews/）
tests/         离线测试与固定样例（tests/golden/）
docs/          使用、规则、维护三份文档
scripts/       每日更新安装/卸载
ask / web / update   三个入口脚本
```

## 测试

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider
```

全部测试离线运行，只读仓库内已提交的快照；测试不会写入真实账本。

## 许可证

[MIT](LICENSE)
