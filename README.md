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

本项目拆成两半：**本仓库只做估值计算与展示，不负责天天采集历史数据**。
以下数据源均为**部署者自备**，不在本仓库内：

- **行情/净值/汇率/因子**：由外部采样程序（VPS / ARM）每日落库后读取。
  本地程序默认不兜底抓取。没有采样通道 ⇒ 主看板对应字段为空，这是**预期行为**，不是故障。
- **私有凭据** `arbcore/config/account_private.py`：**不随仓库发布**（已 gitignore）。
  涉及申赎状态同步等步骤，缺凭据时相关步骤会跳过（INFO 日志，非致命）。
- **富途 / IB Gateway**：可选。未安装 `futu-api` 或未启动网关时，
  相关实时行情源不可用，其余源不受影响。

首次启动后主看板为空是正常现象：先接上你自己的数据采集，库里有数后自然显示。

## 数据库连接

主库路径统一由 `arbcore.database.db_manager._resolve_db_path()` 解析：
优先级 `--db` > 环境变量 `ARB_MASTER_DB` > 自动向上查找 `_shared/arb_master.db`。
请勿在 `src/` 内放置数据库文件。

## 结构自愈

历史版本曾出现「代码新增了列、但建表语句没同步」导致新库缺列报错。
`init_db()` 已内置幂等补列，每次 `DatabaseManager()` 启动都会自愈；
若遇到 `no such column` / `no such table` 类错误，先跑一次初始化脚本。
