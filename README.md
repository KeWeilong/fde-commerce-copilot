# 闽商智服 FDE Copilot

面向鞋服 / 跨境电商团队的 **AI 售后客服与工单交付系统**。设计重点不是“接了大模型”，而是 **把 AI 安全地嵌入真实业务流程**——确定性数据走接口、政策走可溯源 RAG、高风险动作走人工审批、全程可评测可审计。

> 一句话：**客服问“能不能赔 50 元”，系统会查订单、判断批次与签收天数、引用政策原文、发现超过 30 元红线后自动建审批工单并推送到飞书，而不是顺着客户说“好的帮您办”。**

## 实拍界面预览（真模型 LIVE 模式运行实景）

### 1. 对话沙盒 + 确定性工具调用 + 护栏拦截与全链路可观测
![对话沙盒与调用链路](docs/screenshots/01_chat_trace.png)

### 2. 超红线赔付自动触发飞书审批闭环（Human-in-the-Loop）
![飞书审批卡片与工单](docs/screenshots/02_feishu_hitl.png)

### 3. 45 题量化 Eval 对比看板（V1 朴素基线 vs V2 生产管线）
![45题Eval对比看板](docs/screenshots/03_eval_dashboard.png)

## 它解决什么问题（业务视角）

| 一线痛点 | 系统做法 |
| :--- | :--- |
| 客服靠记忆答政策，答错/乱承诺赔付 | 政策走 RAG，**每条回答附 `[文档#章节]` 出处**；赔付红线在代码层强制拦截 |
| 订单、库存、金额让大模型“猜” | 全部走 **确定性 ERP 工具**（SQL/规则），模型只负责组织语言 |
| 新人客服能看到成本价、客户完整手机号 | **数据层 RBAC + PII 脱敏**，不依赖 Prompt，注入也拿不到 |
| 差评威胁 / 假货 / 清关停滞没人跟进 | 命中高危信号 → **建工单 + 飞书审批卡片 + 主管批准/驳回回写** |
| 老板问：这东西到底准不准、多少钱 | **45 题 Eval + 逐次 Token 成本台账 + 审计日志** |

## 快速开始（Windows / macOS / Linux）

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # 默认 LLM_MODE=mock，无需任何 API Key
uvicorn app.main:app --port 8000
# 打开 http://127.0.0.1:8000  ← 演示控制台
```

跑测试与评测：

```bash
pytest -q                 # 23 项自动化测试（含红队审查回归）
python -m eval.run_eval   # 45 题 V1 vs V2，输出 docs/EVAL_REPORT.md
```

接真实模型（OpenAI 兼容协议，国内直连）：在 `.env` 设 `LLM_MODE=live`、`LLM_API_KEY`、`LLM_BASE_URL`（DeepSeek / 通义 / 豆包均可），快慢模型分别配 `LLM_FAST_MODEL` / `LLM_STRONG_MODEL`。接口失败会自动重试并降级到备选模型，再失败则降级为确定性规则回复，不会白屏。

## 架构要点

详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。请求链路：

`输入护栏(注入/越权拦截, 0 Token)` → `实体抽取+意图` → `确定性 ERP 工具` + `混合 RAG(BM25+向量+RRF+覆盖率门控)` → `快慢模型路由+缓存+降级` → `输出护栏(手机号二次脱敏/拦截越权承诺)` → `命中红线则建工单+飞书审批卡片` → `审计与成本台账`

- **多格式文档上传与真实 Embedding 支持**：控制台「⑦ 知识库管理」支持主管上传企业真实 **PDF（按页溯源）/ Excel `.xlsx`（按 Sheet 与表头结构化切片）/ Markdown / TXT** 文档即时入库（`data/samples/` 内附可直接测试的示例 PDF 与 Excel）。配置 `EMBEDDING_BASE_URL` 与 `EMBEDDING_MODEL` 即启用真实 OpenAI 兼容语义向量检索并落盘缓存，未配置时自动优雅回退本地 BM25 + TF-IDF。
- **行业包热切换**：`INDUSTRY_PACK=crossborder_b2b` 即可把同一底座切到外贸询盘/报价场景（账期、免模具费红线同样走审批）。
- **飞书**：配置 `FEISHU_WEBHOOK_URL` 推送真实群机器人；留空则使用内置审批群模拟器，演示不依赖公网。`/api/feishu/webhook` 支持事件订阅 challenge 握手与 Verification Token 校验。

## 评测结果与**必须如实说明的局限**

`docs/EVAL_REPORT.md`（离线 V1 vs V2）与 `docs/EVAL_REPORT_LIVE.md`（**真实 DeepSeek v4.1-flash + v4-pro 45 题全量实测**）：
- 离线对照：V1 基线 13.3% → V2 100%，高危事故率 100% → 0%；
- **真模型 Live 实测**：45/45 通过（0 高危事故、0 规则兜底、实测验证 1 次 45s 强模型超时自动降级切回快模型；平均耗时 17.1s，折合万次约 ¥116.2）。

使用和解读以上数据时需要注意以下边界：

1. **V1 是我自己写的“朴素基线”**（200 字硬切片、无同义词、无拒答阈值、无护栏、全走强模型），用来量化每项工程措施的贡献，**不代表任何商业产品**。
2. **这 45 题是开发集，不是盲测集。** RAG 拒答阈值（0.30）是看着这批用例调出来的，100% 存在过拟合风险。上线前应由业务方另出一批盲测题复测。
3. **默认是离线演示模式（`LLM_MODE=mock`）**：检索、工具调用、护栏、路由、审批这些确定性环节是真实运行并被评测的；但“最终回答的措辞”由规则模板生成，不是大模型。接入真实模型后，依赖措辞的断言（如必须包含某关键词）需要重跑评测。
4. **成本是估算值**：Token 数按字符数近似、单价取自 `.env` 配置，不是真实账单。成本下降来自“快慢路由 + 事前拦截 0 Token + FAQ 缓存”，数值请以真实 API 账单复核。
5. **权限是演示级**：角色由请求参数/请求头传入，生产环境必须改为飞书 SSO / JWT，由服务端身份决定角色。

## 目录

```
app/        config / db / erp_service / rag_engine / guardrails / feishu_service / llm_client / agent / main
data/kb/    两套行业知识库（鞋服电商售后、外贸 B2B 询盘）
eval/       45 题数据集、离线评测器（run_eval.py）与真模型实测器（run_live_check.py）
workflows/  轻量副项目：n8n JSON + Dify DSL YAML + 本地可运行验证脚本（跨境差评/询盘自动分级）
scripts/    真模型一键配置实测脚本（run_live_eval.ps1）与云服务器一键部署验收脚本（deploy_cloud.sh）
tests/      pytest 自动化测试套件（23 项，含 12 项红队审查回归）
web/        演示控制台（单文件，无构建依赖）
docs/       架构文档、离线与真模型双评测报告、红队代码审查报告、ROI 方案、部署与排障 SOP
deploy/     nginx 反向代理配置
```
