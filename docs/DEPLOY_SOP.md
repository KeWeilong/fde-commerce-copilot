# 部署与排障手册（SOP）

## 一、本地启动

```bash
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
访问 `http://<服务器IP>:8000/`，健康检查 `GET /api/health`。

## 二、Docker 部署（云服务器）

前提：服务器已装 Docker 与 docker compose。**本机开发环境未安装 Docker，因此 Dockerfile / compose 尚未在本机实际构建验证过，首次部署请先在服务器上执行下方“验收清单”。**

```bash
git clone <repo> && cd fde-commerce-copilot
cp .env.example .env && vim .env        # 填模型 Key / 飞书 Webhook
docker compose up -d --build
docker compose ps
curl http://127.0.0.1/api/health         # 经 nginx 80 端口
```

数据持久化：`./data/erp.db`（SQLite）通过 volume 挂载，`docker compose down` 不会丢；演示前可在控制台点“重置演示数据”。

## 三、配置速查（`.env`）

| 变量 | 作用 | 建议 |
| :--- | :--- | :--- |
| `LLM_MODE` | `mock` 离线演示 / `live` 调真实模型 | 本地验证与演示先用 mock，稳定可复现 |
| `LLM_BASE_URL` `LLM_API_KEY` | OpenAI 兼容接口 | DeepSeek/通义/豆包均可 |
| `LLM_FAST_MODEL` `LLM_STRONG_MODEL` `LLM_FALLBACK_MODEL` | 快慢路由与降级 | 快模型处理常规，强模型处理高危 |
| `RAG_MIN_SCORE_THRESHOLD` | 拒答阈值（默认 0.30） | 换知识库后必须用盲测集重新标定 |
| `AUTO_REFUND_LIMIT_CNY` | 自动授权赔付红线（默认 30） | 按客户制度改 |
| `FEISHU_WEBHOOK_URL` | 真实飞书群机器人 | 留空则用内置模拟器 |
| `FEISHU_VERIFICATION_TOKEN` | 校验飞书回调来源 | 公网暴露回调时必须配置 |
| `ENABLE_V1_BASELINE` | V1 朴素基线对照接口（故意不做 RBAC） | 演示可开；**接入真实客户数据时必须设为 `false`** |

## 四、常见故障排查

| 现象 | 排查顺序 | 处理 |
| :--- | :--- | :--- |
| 页面右上角显示“后端未连接” | 1) 进程是否在跑 2) 端口/防火墙 3) 浏览器 Network 看 `/api/config` | 重启 uvicorn；放行 8000/80 |
| 回答里出现“外部模型接口暂时不可用…降级” | 看服务日志中的异常类型：`401`=Key 错；`429`=限流；`Timeout`=网络 | 换 Key/降并发；调大 `LLM_TIMEOUT_SECONDS`；检查出网代理 |
| 问法明明在政策里却被拒答 | 控制台“对话沙盒”看 RAG 引用得分；用同义词表 `SYNONYM_MAP` 补口语词 | 补同义词；必要时微调阈值并**重跑 45 题 + 盲测集** |
| “签收第 N 天”与预期不符 | 种子订单日期是首次建库时相对计算的 | 主管角色点“重置演示数据” |
| 审批按钮提示 403 | 当前角色不是主管 | 右上角切到“售后主管”（生产环境改为 SSO 身份） |
| 飞书消息没到群里 | `GET /api/feishu/messages` 看 `status`：`sent_live`/`live_http_xxx`/`live_failed_fallback_sim` | 检查 Webhook 地址与机器人关键词/签名设置 |
| 评测结果与文档不一致 | `python -m eval.run_eval` 重跑 | 改过规则/阈值后必须重跑并更新报告 |

## 五、上线验收清单

- [ ] `GET /api/health` 返回 `ok`，`llm_mode` 符合预期
- [ ] `pytest -q` 全绿；`python -m eval.run_eval` 无 V2 失败项
- [ ] 普通客服角色查成本价/完整手机号 → 被拦截或脱敏
- [ ] 发一条索赔 >30 元的对话 → 生成工单 + 飞书卡片；普通客服点批准 → 403；主管批准 → 状态回写
- [ ] 问一个知识库没有的问题 → 拒答并转人工，不编造
- [ ] 断开模型网络 → 系统降级回复，页面不报错
- [ ] 审计台账中能看到 Trace ID、工具、引用、耗时、成本
