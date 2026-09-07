# 掘金量化 - 通达信板块自动交易系统

基于掘金量化（`gm`）SDK 的策略：自动扫描通达信 `.blk` 板块文件，将板块内股票作为标的池，
按均线/突破等信号自动买入，并按止盈止损/回撤止盈管理持仓。

## 工作流程

- 初始化时扫描当前目录下所有 `.blk` 文件，每个文件名映射为一个掘金标的池（universe）。
- 实时/仿真模式（`MODE_LIVE`）下，`scan_timer` 每 `SCAN_INTERVAL_SECONDS` 秒重扫板块变化，
  更新标的池与行情订阅；同时用已缓存行情对**新增板块股票即时评估买入**（`process_new_entries`）。
- `on_bar` 中维护行情历史，管理已有持仓的止盈/止损/出场，并判断新入场信号。
- 买入后把“来源板块 + 参数快照”写入 `state.json`，后续卖出按该板块参数管理。

## 环境要求

- Python 3.12
- 掘金量化 SDK：`gm`（3.0.x）
- **`protobuf==3.20.3`**：gm 3.0.x 自带的 pb 代码需要 `_internal_create_key` API，
  默认环境里的 protobuf 可能过老或过高导致 `from gm.api import *` 失败，请固定到此版本。

## 安装

```bash
pip install gm protobuf==3.20.3
```

## 配置（config.py）

- `MODE`：运行模式，`LIVE`（实盘/仿真）或 `BACKTEST`（回测）。可用环境变量 `BLOCK_TRADE_MODE` 覆盖。
- `FREQUENCY`：订阅行情周期，默认 `60s`（1 分钟）。
- `BLOCK_DIR`：`.blk` 文件所在目录，默认脚本所在目录。
- 单板块参数在 `BLOCK_CONFIGS`、其他标的池参数在 `OTHER_POOL_CONFIGS` 中覆盖默认值。

## 运行

掘金 token **从环境变量读取**，不写在代码里（仓库历史中也已清除）：

Windows:
```bat
set GM_TOKEN=你的掘金token
python main.py
```

Linux / Mac:
```bash
export GM_TOKEN=你的掘金token
python main.py
```

也可复制 `.env.example` 为 `.env` 填写（` .env` 已被 `.gitignore` 忽略，不会提交）。

## 重要风险提示

- 默认 `MODE_LIVE` 为**实盘/仿真**模式，启动后会真实连接掘金并按信号下单，存在资金风险。
- 正式使用前，请先将 `MODE` 改为 `BACKTEST`（或设 `BLOCK_TRADE_MODE=BACKTEST`）用历史行情验证策略逻辑。
- token 属于敏感凭证，请勿写入代码或提交到仓库；本项目的 `main.py` 已改为从环境变量 `GM_TOKEN` 读取。

## 状态与缓存文件

- `state.json`：持仓来源板块与参数快照、每日计数、待确认买入。运行期自动生成，已被 `.gitignore` 忽略。
- `gmcache/`：掘金本地缓存，已被 `.gitignore` 忽略。
- `*.blk`：通达信板块文件（如 `CXGN.blk`、`SSXG.blk`、`ZTHC.blk`），属于策略输入，需随仓库保留。
