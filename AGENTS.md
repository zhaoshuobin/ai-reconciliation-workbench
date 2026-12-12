# AGENTS.md — AI Reconciliation & HITL Workbench 工程规范

本项目是一个「企业级非结构化单据与订单核销审批台（AI Reconciliation & HITL Workbench）」。所有参与开发的人类工程师与 AI Coding Agent 必须严格遵守以下红线与架构约定。

## 1. 资金与数值精度红线（Zero-Float Financial Policy）
- **严禁使用 `float` 表示任何金额、单价、信用额度、折扣或总价**。
- 所有金额与价格计算在 Python 层必须使用标准库 `decimal.Decimal`（推荐 `ROUND_HALF_UP` 保留两位小数），数据库层必须使用 `SQLAlchemy Numeric(12, 2)` / `Numeric(14, 2)`。
- **严禁将算术计算交给 LLM**：LLM 仅负责非结构化文本的信息抽取（Extraction）与语义对齐；所有 `数量 × 单价 = 小计`、`总价校验`、`价格偏离度计算`、`授信额度校验` 均必须由确定性的 Python `Decimal` 代码执行。

## 2. Schema-First 开发规范
- 所有跨层边界（API 请求/响应、LLM 结构化输出、工作流状态节点、评测数据集）必须先在 `backend/app/schemas.py` 中使用 **Pydantic v2** 定义严格的数据契约，再编写业务逻辑。
- 对外暴露的金额字段统一使用 `Decimal`（序列化时保持精确字符串或定点表示，避免精度丢失）。

## 3. 幂等性与可恢复性（Idempotency & Resumability）
- 所有订单写入与核销状态变更接口必须携带唯一的 `idempotency_key`（数据库层建立唯一索引），确保重试或重复提交不会造成重复入库或重复扣款。
- 核销主表保留 `thread_id` 字段，用于后续接入 LangGraph 实现 Human-in-the-Loop（HITL）断点挂起与恢复。

## 4. 代码风格与目录约定
- 保持代码简洁、模块化、可读性强，优先显式类型标注（兼容 Python 3.10 / 3.11+）。
- 目录职责：
  - `backend/`：FastAPI 服务、SQLAlchemy 2.0 模型、Pydantic v2 Schema、数据种子脚本与测试。
  - `frontend/`：审批台前端应用（Milestone 1 阶段仅占位）。
  - `evals/`：合成脏数据评测集与自动化 Eval 脚本。
- 每次改动后必须运行 `pytest` 保证核心数据契约、脚本幂等性与 API 行为全部通过。
