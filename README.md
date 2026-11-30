# LOFarb

LOF/QDII 基金估值与折溢价看板（FastAPI 后端 + Vue 前端）。

## 快速开始

```bash
# 1. 安装依赖（Python 3.10+，建议虚拟环境）
pip install -r ArbDashboard/backend/requirements.txt

# 2. 初始化数据库结构（幂等，可重复执行）
python -m arbcore.database.init_db
#   指定路径：python -m arbcore.database.init_db --db /path/to/arb_master.db
#   也可设环境变量 ARB_MASTER_DB 指向你的库

# 3. 启动后端
cd ArbDashboard && uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

⚠️ **`init_db` 只建表/补列，不灌任何数据。** 它保证表结构与代码一致（缺列自愈），
但估值所需的行情、净值、汇率、因子数据是空的——需要你自己的采集通道填充。
详见下方「数据从哪来」。

## 数据从哪来（重要）

`daily_updater` 定时任务含**本地采集**能力：Woody 因子（API + 免登录网页爬虫）、
汇率（新浪/东财直连）、美股 ETF/指数、LOF NAV、国内期货等，按步骤抓取后落库。
保持默认配置运行时，看板数据会由这些步骤自行填充，无需额外采样服务。

少数私有/外部能力不在本仓库，对应字段留空属**预期行为**，不是故障：

- **原油持仓静态估值（hsv）**：自研持仓估值算法，依赖私有 ARM 通道，不开放。
- **私有凭据** `arbcore/config/account_private.py`：**不随仓库发布**（已 gitignore）。
  涉及申赎状态同步等步骤，缺凭据时会跳过（INFO 日志，非致命）。
- **富途 / IB Gateway**：可选。未安装 `futu-api` 或未启动网关时，
  相关实时行情源不可用，其余源不受影响。

### ⚠️ 切勿设置 `ARB_DASHBOARD_MODE=1`

`ARB_DASHBOARD_MODE=1` 是 **ARM 公网展示副本专用**模式：它会跳过 Woody 爬虫、
汇率直连等全部本地采集，改为只读外部 VPS 采样程序落好的数据。
**本地部署务必保持默认（=0 或不设）**——设成 1 等于自断采集通道，且等待一台你没有访问权限的 VPS 喂数据，
主看板会长期无数据。启动时若在该模式下运行于 Windows，日志会打出醒目告警提示。

## 数据库连接

主库路径统一由 `arbcore.database.db_manager._resolve_db_path()` 解析：
优先级 `--db` > 环境变量 `ARB_MASTER_DB` > 自动向上查找 `_shared/arb_master.db`。
请勿在 `src/` 内放置数据库文件。

## 结构自愈

历史版本曾出现「代码新增了列、但建表语句没同步」导致新库缺列报错。
`init_db()` 已内置幂等补列，每次 `DatabaseManager()` 启动都会自愈；
若遇到 `no such column` / `no such table` 类错误，先跑一次初始化脚本。

## 首次部署排障（看板没数据 / 报 `no such column`？）

按顺序做：

1. **拉最新代码**（`git pull` 或重新下载 zip）。旧版本建库时漏了几列（如 `writer`、`usd_cny_spot`、`symbol_master`），最新版已在启动时自动补齐。
2. **确认没有设置 `ARB_DASHBOARD_MODE=1`**——见上节，这是看板长期无数据最常见的原因。该变量是**本机环境变量**，不在代码里，重新下载不会影响它，只能由部署者自己删掉或设为 0。
3. 装齐依赖：`pip install -r ArbDashboard/backend/requirements.txt`。
4. 启动后端。`DatabaseManager()` 启动即自愈库结构，`init_db` 不必单独跑（想手动跑也行，幂等）。
5. 首次看板为空属正常：011 定时任务会本地采集填库，等几分钟后刷新即可；若一直为空，检查日志有无 `no such column` / `Traceback`。

> 一句话定性：早期报错是「新代码 + 旧库结构 + 开了不该开的模式」叠加。代码层已修好，模式那步只能部署者自己关。
