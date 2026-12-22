# 轻量副项目：跨境差评与外贸询盘自动分级工作流（Dify / n8n 可直接导入）

> **为什么还要配这个副项目？**
> 福州、厦门、泉州有大量 6–15K 的 FDE/AI 落地岗（如飞书/豆包代理商、跨境电商内部提效）会直接问：**“你会不会用 Dify / n8n / Coze 快速拼 MVP？”**
> 主项目证明你**写得了生产级代码（FastAPI + RBAC + 混合 RAG + Eval）**；本副项目证明你**懂工程边界、不死板造轮子，知道什么场景该用低代码快速交付**。

## 面试必考对比：什么时候用 Dify/n8n，什么时候手写代码？

| 维度 | 适合低代码（Dify / n8n / 飞书多维表格） | 必须手写代码（主项目 FastAPI 架构） |
| :--- | :--- | :--- |
| **典型场景** | 定时巡检亚马逊差评、外贸询盘初筛、日报推送、3 天出 POC 演示 | 查 ERP 订单/库存算账、复杂数据层 RBAC 脱敏、双护栏拦截、45 题自动化 Eval 回归 |
| **优势** | 业务同事看得懂流程图、换 Prompt 和告警群只要 5 分钟 | 可单测、可版本回滚、可强类型校验、不依赖外部黑盒平台稳定性 |
| **常见边界** | **不要**在低代码画布里堆复杂权限判断和状态机，否则难调试、难审计 | 配合 CI/CD、Docker 和审计台账，适合高频核心交易/客服链路 |

## 包含文件

1. `n8n_crossborder_review_triage.json` —— 标准 n8n 工作流（定时巡检 / Webhook → 清洗 → OpenAI 兼容 JSON 抽取 → Schema 校验兜底 → 分流：P0 推飞书告警卡 + 全量写飞书多维表格）。在 n8n 中点击 **Import from File** 即可导入。
2. `dify_crossborder_review_dsl.yml` —— Dify Studio DSL 工作流（导入方式：Dify 工作室 → **导入 DSL 文件**，在环境变量填入 `FEISHU_WEBHOOK_URL`）。
3. `sample_reviews.json` —— 8 条真实模拟数据（覆盖 Amazon US 开胶差评、宽脚偏码、TikTok 清关停滞 12 天、阿里国际站 1200 双 OEM 询盘、淘宝 12315 索赔威胁、定制卫衣色差争议）。
4. `run_workflow_local.py` —— **本地免依赖复现脚本**：

```bash
python -m workflows.run_workflow_local
```

运行后自动产出：
- `workflows/output/bitable_export.csv`（可直接导入飞书多维表格）
- `workflows/output/daily_digest.md`（自动汇总 P0 高危清单与 `2026-10-B` 批次聚集预警日报）
