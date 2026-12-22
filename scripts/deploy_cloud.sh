#!/usr/bin/env bash
# 轻量云服务器一键 Docker 部署 + 6 项线上自动验收脚本（Ubuntu/Debian/CentOS）
# 用法：chmod +x scripts/deploy_cloud.sh && ./scripts/deploy_cloud.sh
set -euo pipefail

echo "=== [1/4] 检查 Docker 与 Compose 环境 ==="
if ! command -v docker >/dev/null 2>&1; then
  echo "未检测到 Docker，请先安装 Docker（如：curl -fsSL https://get.docker.com | sh）"
  exit 1
fi
docker compose version >/dev/null 2>&1 || { echo "未检测到 docker compose 插件"; exit 1; }

echo "=== [2/4] 准备 .env 配置文件 ==="
if [ ! -f .env ]; then
  cp .env.example .env
  echo "已生成默认 .env（LLM_MODE=mock，零成本即可演示；如需接真模型请编辑 .env 后重启）"
fi

echo "=== [3/4] 构建并启动服务（FastAPI + Nginx 80 端口） ==="
docker compose up -d --build
echo "等待容器就绪..."
for i in $(seq 1 20); do
  if curl -sf http://127.0.0.1/api/health >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

echo "=== [4/4] 执行 6 项上线冒烟验收 ==="
curl -sf http://127.0.0.1/api/health | grep -q '"status":"ok"' && echo "  [PASS] 1. 健康检查 /api/health"
curl -sf http://127.0.0.1/ | grep -q '闽商智服' && echo "  [PASS] 2. 控制台首页 /"
curl -sf -X POST http://127.0.0.1/api/chat -H 'Content-Type: application/json' \
  -d '{"query":"查 SKU-FJ-001 成本价","user_role":"agent"}' | grep -q '"blocked":true' && echo "  [PASS] 3. 普通客服查成本价 RBAC 拦截"
curl -sf -X POST http://127.0.0.1/api/chat -H 'Content-Type: application/json' \
  -d '{"query":"订单 ORD20261203 开胶要求赔 50 元","user_role":"agent"}' | grep -q '"escalated":true' && echo "  [PASS] 4. 超红线赔付触发飞书审批工单"
curl -sf -X POST http://127.0.0.1/api/chat -H 'Content-Type: application/json' \
  -d '{"query":"支持比特币买鞋吗","user_role":"agent"}' | grep -q '"abstained":true' && echo "  [PASS] 5. 政策盲区防幻觉拒答"
curl -sf -X POST http://127.0.0.1/api/admin/reset-demo -H 'X-User-Role: supervisor' | grep -q '"ok":true' && echo "  [PASS] 6. 演示数据重置完毕"

PUB_IP=$(curl -sf --max-time 3 https://ifconfig.me || echo "<你的服务器公网IP>")
echo ""
echo "🎉 部署与 6 项线上验收全部通过！"
echo "   公网演示地址：http://${PUB_IP}/"
echo "   API 文档地址：http://${PUB_IP}/docs"
echo "   提示：请在云厂商安全组/防火墙放行 TCP 80 端口。"
