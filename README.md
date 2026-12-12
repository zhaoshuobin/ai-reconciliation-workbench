# AI Reconciliation & HITL Workbench
**企业级非结构化单据与订单核销审批台**

一套面向真实 B2B 商贸与财务对账场景的 AI 全栈工程实践项目：将微信口语下单、PDF 采购单、截图单据转化为严格受控的结构化订单，由 **纯 Python `Decimal` 确定性引擎**完成算账与风控校验，异常单据通过 **LangGraph SQLite 持久化断点**挂起交由人工复核（Human-in-the-Loop），并支持审批结果反哺商品别名库形成数据飞轮，同时提供 **标准 MCP Server** 供外部 Agent 直接调用。

---

## 界面预览

### 1. 核销审批台（异常拦截 + Top-3 错别字推荐 + HITL 别名飞轮 + 审计时间线）
![核销审批台](docs/screenshots/workbench_hitl.png)

### 2. 商品与客户台账（SKU 别名库 + 客户授信额度）
![商品与客户台账](docs/screenshots/catalog_ledger.png)

### 3. Eval 评测实验室（50 条脏数据 100% 命中 + 4×4 混淆矩阵）
![Eval 评测实验室](docs/screenshots/eval_lab.png)

---

## 核心工程亮点

- **Zero-Float Financial Policy（资金零浮点红线）**：全链路金额、单价、小计、总价、授信额度与价格偏离度均使用 Python `decimal.Decimal` + SQLAlchemy `Numeric`（连 LLM JSON 解析也使用 `json.loads(..., parse_float=Decimal)`），**绝不将算术交给 LLM**。
- **Schema-First 数据契约**：基于 Pydantic v2 统一约束 API、抽取器、工作流节点与评测集结构。
- **LangGraph HITL 持久化断点恢复**：基于 `StateGraph` + `SqliteSaver` + `interrupt()` / `Command(resume=...)`，正常单自动放行，异常单挂起落盘至 `langgraph_checkpoints.db`，**服务重启后仍可按 `thread_id` 无损恢复审批**。
- **HITL 数据飞轮（别名自学习）**：错别字/生僻简称拦截时自动推荐 **Top-3 相似标准商品**；财务审批放行时可一键勾选反哺商品别名库，下次同款下单直接自动放行。
- **多模态单据上传 & 双引擎抽取**：支持 PDF（`pypdf` 离线开箱即用）与图片单据（OpenAI 兼容 Vision API）；支持零延迟规则引擎（`rule`）与 OpenAI / DeepSeek Structured Output API（`api`）自由切换。
- **50 条脏数据自动化 Eval 实验室**：内置 4 类异常场景（`NORMAL` / `MATH_ERROR` / `PRICE_DEVIATION` / `MISSING_OR_TYPO`）评测集与可视化 **4×4 混淆矩阵对比看板**。
- **生产级安全、并发与财务审计合规**：统一 `OrderService` 服务层（REST API / 文件上传 / MCP Server 三端复用），写操作统一采用 **Reserve-First（先原子占坑 `PENDING` 防重再调 LLM / 视觉模型，失败自动释放坑位）**；内置只追加（Append-Only）**`AuditLog` 审计时间线**与财务合规**软作废（`VOIDED`）**、RBAC 角色权限隔离（`REVIEWER` / `OPERATOR`）、UTF-8 BOM 财务 CSV 对账单导出。
- **标准 MCP Server（Model Context Protocol）**：基于官方 `FastMCP`，一键接入 Claude Desktop、Cursor 或任意 MCP 客户端。

---

## 系统架构

```mermaid
flowchart LR
    A["微信文本 / PDF / 截图"] --> B["抽取层 (Rule / OpenAI-DeepSeek API)"]
    B --> C["Python Decimal 核销引擎"]
    C -->|"NORMAL"| D["auto_approve → APPROVED"]
    C -->|"MATH_ERROR / PRICE_DEVIATION / TYPO"| E["LangGraph interrupt() → SqliteSaver"]
    E -->|"财务审批 Command(resume)"| F["APPROVED / REJECTED"]
    F -->|"勾选反哺别名"| G["ProductSKU 别名库 (HITL 飞轮)"]
    H["外部 AI Agent (MCP Client)"] -->|"stdio MCP Tools"| C
```

---

## 快速开始（本地运行）

### 1. 安装依赖并初始化台账与评测集
```bash
cd backend
python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe scripts\seed_data.py

# macOS / Linux
# source .venv/bin/activate
# pip install -r requirements.txt
# python scripts/seed_data.py
```

### 2. 启动审批台服务
```bash
# Windows PowerShell
.\.venv\Scripts\uvicorn.exe app.main:app --reload --host 127.0.0.1 --port 8000

# macOS / Linux
# uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```
打开浏览器访问：
- **可视化审批台**：http://127.0.0.1:8000/
- **Swagger API 文档**：http://127.0.0.1:8000/docs

### 3. （可选）启用大模型 API 抽取与图片视觉识别
复制 `.env.example` 为 `.env` 并填入你的 API Key（如 DeepSeek 或 OpenAI）：
```bash
cp .env.example .env
```

---

## Docker 一键启动

```bash
docker compose up --build
```
启动后直接访问 http://127.0.0.1:8000/。

---

## MCP Server 接入（Claude Desktop / Cursor）

本项目提供标准 stdio MCP Server（[backend/app/mcp_server.py](backend/app/mcp_server.py)），暴露以下 6 个工具：
- `list_product_skus`：查询标准商品台账与别名
- `list_customers`：查询客户台账与授信额度
- `reconcile_wechat_order`：提交微信订单执行 Decimal 核销与幂等入库
- `list_pending_reviews`：查询待人工审批（`INTERRUPTED`）订单
- `submit_human_decision`：执行人工审批并从 LangGraph 断点恢复
- `get_workbench_stats`：获取审批台统计与已核销总金额

在 Claude Desktop / Cursor 的 MCP 配置中添加：
```json
{
  "mcpServers": {
    "ai-reconciliation-workbench": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/path/to/ai-reconciliation-workbench/backend"
    }
  }
}
```

---

## 运行自动化测试与 50 条 Eval 评测

```bash
cd backend
pytest -v
python scripts/run_eval.py
```

---

## 项目目录结构

```text
ai-reconciliation-workbench/
├── AGENTS.md                   # 工程红线规范（Zero-Float / Schema-First / 幂等）
├── Dockerfile                  # 容器化镜像构建
├── docker-compose.yml          # 一键容器编排
├── .env.example                # 环境变量配置模板
├── .github/workflows/ci.yml    # GitHub Actions 自动化测试与 Eval CI
├── backend/
│   ├── app/
│   │   ├── database.py         # SQLAlchemy 2.0 SQLite 会话管理
│   │   ├── models.py           # ProductSKU / Customer / ReconciliationOrder
│   │   ├── schemas.py          # Pydantic v2 全链路数据契约
│   │   ├── reconciler.py       # 纯 Decimal 确定性核销与 Top-3 候选推荐
│   │   ├── extractor.py        # 规则抽取 & OpenAI/DeepSeek Structured Output
│   │   ├── document_parser.py  # PDF (pypdf) & 图片 (Vision API) 解析
│   │   ├── workflow.py         # LangGraph HITL 状态机与 SqliteSaver 持久化
│   │   ├── service.py          # 统一 OrderService（Reserve-First 占坑防重 / 软作废 / 审计日志）
│   │   ├── export_utils.py     # UTF-8 BOM 财务 CSV 对账单导出
│   │   ├── mcp_server.py       # 官方 FastMCP Server（6 个标准 MCP Tools）
│   │   └── main.py             # FastAPI 接口与 RBAC / 并发幂等控制
│   ├── scripts/
│   │   ├── seed_data.py        # 幂等台账初始化 & 50 条脏数据合成脚本
│   │   └── run_eval.py         # 50 条脏数据自动化 Eval 与 4×4 混淆矩阵
│   └── tests/                  # 覆盖全部核心能力的自动化测试套件
├── frontend/                   # 零构建企业级审批台（审批台 / 台账 / Eval 实验室）
└── evals/
    └── dirty_orders.json       # 50 条带标准标签的合成微信脏订单评测集
```
