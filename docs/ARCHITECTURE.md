# 闽商智服 FDE Copilot — 系统架构与工程交接规范

> **项目定位**：面向鞋服 / 跨境电商售后的企业级 AI 交付底座，完整闭环「业务诊断 → 确定性 ERP 集成 → 混合 RAG 溯源 → 事前/事后安全护栏 → 飞书人工审批流 → 45 题量化 Eval → Docker 上线」。

## 一、端到端请求架构

```mermaid
flowchart TD
    U["一线客服 / 售后主管 / 飞书机器人"] --> API["FastAPI 网关 (/api/chat, /api/feishu/webhook)"]
    API --> G1["事前输入护栏 (guardrails.py)<br/>Prompt注入拦截 / RBAC敏感字段阻断 / 高危信号提取"]
    G1 -- "越权或注入 (0 Token)" --> BLK["安全拦截响应 + 写入审计台账"]
    G1 -- "放行" --> EXT["实体抽取与意图分类<br/>ORD订单号 / SKU / 售后问题类型"]
    EXT --> ERP["确定性 ERP 工具层 (erp_service.py)<br/>查单 / 查库存 / 售后赔付资格算账<br/>数据层 PII 脱敏与成本价权限隔离"]
    EXT --> RAG["混合 RAG V2 引擎 (rag_engine.py)<br/>Markdown标题切片 + BM25 + TF-IDF余弦 + RRF + 覆盖率门控"]
    RAG -- "无ERP命中且得分<0.30 (0 Token)" --> ABS["防幻觉拒答兜底 -> 创建人工核实工单"]
    ERP & RAG --> RTR["快慢模型路由 (llm_client.py)<br/>常规查单/FAQ -> fast_model + 缓存<br/>高危客诉 -> strong_model + 重试降级"]
    RTR --> G2["事后输出护栏 (sanitize_output)<br/>二次手机号脱敏 + 拦截越权赔付承诺"]
    G2 -- "命中红线(赔付>30元/差评/假货/清关>10天/VIP)" --> HITL["创建待审批工单 (SQLite) + 推送飞书审批卡片"]
    HITL --> FS["飞书群 Webhook 或 内置飞书模拟器<br/>主管点击 批准 / 驳回 -> 回写工单状态"]
    G2 & ABS & BLK --> AUD["全链路可观测审计台账 (audit_logs)<br/>Trace ID / 工具链 / 引用出处 / 延迟 / Token成本"]
```

## 二、目录与模块职责

| 路径 | 职责说明 |
| :--- | :--- |
| `app/config.py` | 环境变量配置 + 多行业配置包（`ecommerce_apparel` / `crossborder_b2b` 5 分钟热切换） |
| `app/db.py` | SQLite 5 表结构（`products`, `orders`, `tickets`, `audit_logs`, `feishu_messages`）与动态日期种子数据 |
| `app/erp_service.py` | 确定性 ERP 查单、查库存、售后赔付资格计算器；数据层 RBAC 隐藏成本价与手机号/门牌脱敏 |
| `app/doc_parser.py` | 多格式企业文档解析器（MD 标题切片、TXT UTF-8/GB18030 自动解码、PDF 按页切片、Excel `.xlsx` 按 Sheet 表头键值对切片） |
| `app/rag_engine.py` | V1 基线硬切分 vs V2 标题感知切片 + 同义词扩展 + BM25/语义 Embedding(回退 TF-IDF) RRF + 覆盖率拒答门控 + 并发快照热更新与单文件容错 |
| `app/guardrails.py` | 事前 Prompt 注入 / RBAC 拦截、6 类高危人工升级信号（含中文数字金额解析与严重度只升不降）、事后格式化手机号脱敏与越权赔付二次拦截 |
| `app/feishu_service.py` | 飞书 Interactive Card v2 构造器，支持真实 Webhook 推送（含 HTTP 200 业务 `code` 校验）与本地审批模拟器双模式 |
| `app/llm_client.py` | OpenAI 兼容协议客户端（DeepSeek/千问/豆包热切换）、快慢路由、429/5xx 退避重试、超时/空回复立即降级、版本化 FAQ 缓存、人民币成本计量 |
| `app/agent.py` | 核心编排器，同时支持 `v1`（朴素基线，受 `ENABLE_V1_BASELINE` 开关控制）与 `v2`（生产管线）运行以供真实 Eval 对比 |
| `app/main.py` | FastAPI 服务与全套 REST API（对话、ERP 脱敏视图、飞书审批与回调、多格式知识库上传管理、审计与 Eval） |
| `eval/dataset.json` & `run_eval.py` & `run_live_check.py` | 45 条真实边界用例自动评测器（离线强制隔离对比 V1/V2 + 真模型 Live 全量实测），输出 `docs/EVAL_REPORT.md` 与 `docs/EVAL_REPORT_LIVE.md` |
| `tests/test_core.py` | **23 项**核心安全、业务链路与红队审查回归单测（pytest 全部通过） |
| `web/index.html` | Apple 浅色磨砂风单文件 7 页签控制台（对话沙盒、V1/V2 对比、飞书审批模拟器、ERP 脱敏视图、Eval 看板、审计与成本、知识库 PDF/Excel 上传管理） |

## 三、API 契约清单（演示控制台所用）

- `GET /api/config` → 获取行业包列表、示例问题、当前模型路由配置与风控阈值
- `POST /api/chat` → `{ query, user_role, user_id, industry_pack, pipeline_version }` → 返回回答、trace_id、tool_calls、rag_sources、guardrail_flags、ticket、feishu_card、延迟与成本
- `GET /api/erp/orders?role=agent|supervisor` / `GET /api/erp/products?role=agent|supervisor` → 实时对比角色脱敏差异
- `GET /api/tickets` / `POST /api/tickets/{ticket_id}/decision` → `{ decision: "approved"|"rejected", approver, approval_note }`
- `GET /api/feishu/messages` → 拉取飞书审批卡片流
- `GET /api/metrics` / `GET /api/audit/logs` → 成本、路由分布与调用链审计
- `GET /api/eval/report` / `POST /api/eval/run` → 展示与在线重跑 45 题 V1 vs V2 离线评测报告
- `GET /api/kb/docs` / `POST /api/kb/upload` / `DELETE /api/kb/docs/{filename}` → 多格式知识库文档列表、坏文件错误展示与主管上传/删除热重建索引
