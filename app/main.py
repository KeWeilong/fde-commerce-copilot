"""闽商智服 FDE Copilot FastAPI 主入口。

提供完整 REST API：
- 智能体对话（支持切换角色 agent/supervisor、行业包、V1/V2 对比）
- 模拟 ERP 订单/库存查询（展示数据层 RBAC 脱敏）
- 审批工单 Human-in-the-Loop 批准/驳回闭环
- 飞书事件回调 Webhook + 飞书群卡片模拟器
- 审计追踪、成本统计与 45 题在线 Eval 评测
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import FDECopilotAgent
from app.config import INDUSTRY_PACKS, PROJECT_ROOT, settings
from app.db import Database
from app.doc_parser import SUPPORTED_EXTENSIONS, extract_sections_from_bytes

app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description="面向福建鞋服/跨境电商场景的企业级 FDE AI 客服与工单交付系统",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

db = Database()
agent = FDECopilotAgent(db)

WEB_DIR = PROJECT_ROOT / "web"
EVAL_JSON_PATH = PROJECT_ROOT / "eval" / "last_run.json"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


# ==================== Request Models ====================


class ChatRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000, description="客服/业务人员输入的对话内容")
    user_role: str = Field("agent", pattern="^(agent|supervisor|admin)$", description="操作角色：agent / supervisor / admin")
    user_id: str = Field("kf_001", description="工号或飞书用户ID")
    industry_pack: str = Field("ecommerce_apparel", description="行业配置包ID")
    pipeline_version: str = Field("v2", pattern="^(v1|v2)$", description="对比基线 v1 或生产管线 v2")


class TicketDecisionRequest(BaseModel):
    decision: str = Field(..., pattern="^(approved|rejected)$", description="approved 或 rejected")
    approver: str = Field("张主管（售后负责人）", min_length=1)
    approval_note: str = Field("", max_length=500)


# ==================== Frontend Entry ====================


@app.get("/", response_class=HTMLResponse)
def index() -> Any:
    index_file = WEB_DIR / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return HTMLResponse(
        "<h2>闽商智服 FDE Copilot API 正在运行</h2>"
        "<p>接口文档：<a href='/docs'>/docs</a> ｜ 健康检查：<a href='/api/health'>/api/health</a></p>"
    )


# ==================== Health & Config ====================


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "app_name": settings.app_name,
        "llm_mode": settings.llm_mode,
        "live_api_configured": bool(settings.llm_api_key.strip()),
        "fast_model": settings.llm_fast_model,
        "strong_model": settings.llm_strong_model,
        "industry_packs": list(INDUSTRY_PACKS.keys()),
    }


@app.get("/api/config")
def get_config() -> Dict[str, Any]:
    return {
        "app_name": settings.app_name,
        "llm_mode": settings.llm_mode,
        "fast_model": settings.llm_fast_model,
        "strong_model": settings.llm_strong_model,
        "auto_refund_limit_cny": settings.auto_refund_limit_cny,
        "rag_min_score_threshold": settings.rag_min_score_threshold,
        "feishu_live_webhook": bool(settings.feishu_webhook_url.strip()),
        "industry_packs": INDUSTRY_PACKS,
    }


# ==================== Core Agent Chat ====================


@app.post("/api/chat")
def chat(req: ChatRequest) -> Dict[str, Any]:
    if req.pipeline_version == "v1" and not settings.enable_v1_baseline:
        # V1 朴素基线故意不做 RBAC（用于演示对照），生产环境必须关闭，否则即是绕过权限的后门
        raise HTTPException(status_code=403, detail="V1 对照基线已在当前环境禁用（ENABLE_V1_BASELINE=false）")
    resp = agent.handle_query(
        req.query,
        user_role=req.user_role,
        user_id=req.user_id,
        industry_pack=req.industry_pack,
        pipeline_version=req.pipeline_version,
    )
    return resp.to_dict()


# ==================== Simulated ERP & KB ====================


@app.get("/api/erp/orders")
def list_orders(role: str = Query("agent", pattern="^(agent|supervisor|admin)$")) -> Dict[str, Any]:
    return {"role": role, "items": agent.erp.list_orders(role=role)}


@app.get("/api/erp/products")
def list_products(role: str = Query("agent", pattern="^(agent|supervisor|admin)$")) -> Dict[str, Any]:
    return {"role": role, "items": agent.erp.list_products(role=role)}


@app.get("/api/kb/docs")
def list_kb_docs(industry_pack: str = "ecommerce_apparel") -> Dict[str, Any]:
    if industry_pack not in INDUSTRY_PACKS:
        raise HTTPException(status_code=400, detail=f"未知行业包：{industry_pack}")
    rag = agent.get_rag(industry_pack, "v2")
    return {
        "industry_pack": industry_pack,
        "vector_engine": rag.vector_engine,
        "supported_extensions": sorted(SUPPORTED_EXTENSIONS),
        "documents": rag.list_documents(),
        "total_chunks": len(rag.chunks),
        "load_errors": rag.load_errors,
    }


@app.post("/api/kb/upload")
async def upload_kb_doc(
    file: UploadFile = File(...),
    industry_pack: str = Form("ecommerce_apparel"),
    x_user_role: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """上传企业真实 PDF / Excel (.xlsx) / Markdown / TXT 文档并即时重建混合 RAG 索引。"""
    require_privileged(x_user_role)
    if industry_pack not in INDUSTRY_PACKS:
        raise HTTPException(status_code=400, detail=f"未知行业包：{industry_pack}")
    orig_name = Path(file.filename or "").name
    if not orig_name or Path(orig_name).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件类型，请上传 {', '.join(sorted(SUPPORTED_EXTENSIONS))} 文件",
        )
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 10MB 上限")

    try:
        sections = extract_sections_from_bytes(orig_name, raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"文档解析失败：{exc}") from exc
    if not sections:
        raise HTTPException(status_code=400, detail="未能从文件中提取到有效文本内容（扫描图片版 PDF 需先 OCR）")

    kb_dir = Path(settings.kb_root) / INDUSTRY_PACKS[industry_pack]["kb_subdir"]
    kb_dir.mkdir(parents=True, exist_ok=True)
    # 安全文件名清洗，防止路径穿越
    safe_name = f"uploaded_{orig_name}" if not orig_name.startswith("uploaded_") else orig_name
    target = kb_dir / safe_name
    target.write_bytes(raw)

    rag_v2 = agent.get_rag(industry_pack, "v2")
    total_chunks = rag_v2.reload(industry_pack, "v2")
    if (industry_pack, "v1") in agent._rag_engines:
        agent._rag_engines[(industry_pack, "v1")].reload(industry_pack, "v1")

    return {
        "ok": True,
        "doc_name": safe_name,
        "parsed_sections": len(sections),
        "preview": sections[0][1][:200],
        "total_chunks": total_chunks,
        "vector_engine": rag_v2.vector_engine,
    }


@app.delete("/api/kb/docs/{doc_name}")
def delete_uploaded_kb_doc(
    doc_name: str,
    industry_pack: str = Query("ecommerce_apparel"),
    x_user_role: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """删除通过控制台上传的扩展知识库文档（内置基准文档受保护不可误删）。"""
    require_privileged(x_user_role)
    safe = Path(doc_name).name
    if not safe.startswith("uploaded_"):
        raise HTTPException(status_code=403, detail="内置核心政策文档受保护，仅支持删除 uploaded_ 前缀的上传文档")
    if industry_pack not in INDUSTRY_PACKS:
        raise HTTPException(status_code=400, detail="未知行业包")
    target = Path(settings.kb_root) / INDUSTRY_PACKS[industry_pack]["kb_subdir"] / safe
    if not target.exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    target.unlink()
    total_chunks = agent.get_rag(industry_pack, "v2").reload(industry_pack, "v2")
    return {"ok": True, "deleted": safe, "total_chunks": total_chunks}


# ==================== Human-in-the-Loop Tickets ====================


@app.get("/api/tickets")
def get_tickets(status: Optional[str] = None, limit: int = Query(50, ge=1, le=500)) -> Dict[str, Any]:
    return {"items": db.list_tickets(status=status, limit=limit)}


def require_privileged(x_user_role: Optional[str]) -> None:
    """演示级角色校验（生产环境应替换为飞书 SSO / JWT，角色由服务端身份决定，而非客户端自报）。"""
    if (x_user_role or "").lower() not in ("supervisor", "admin"):
        raise HTTPException(status_code=403, detail="权限不足：仅售后主管/管理员可执行审批或管理操作")


@app.post("/api/tickets/{ticket_id}/decision")
def decide_ticket(
    ticket_id: str,
    req: TicketDecisionRequest,
    x_user_role: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    require_privileged(x_user_role)
    existing = db.get_ticket(ticket_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"工单 {ticket_id} 不存在")
    if existing["status"] != "pending_approval":
        raise HTTPException(
            status_code=409,
            detail=f"工单 {ticket_id} 当前状态为 {existing['status']}，不可重复审批",
        )
    updated = db.update_ticket_status(
        ticket_id=ticket_id,
        status=req.decision,
        approver=req.approver,
        approval_note=req.approval_note or ("已批准执行" if req.decision == "approved" else "已驳回，转人工回访"),
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"工单 {ticket_id} 不存在")
    return {"ok": True, "ticket": updated}


# ==================== Feishu Simulator & Live Webhook ====================


@app.get("/api/feishu/messages")
def list_feishu_messages(limit: int = Query(30, ge=1, le=500)) -> Dict[str, Any]:
    return {"items": db.list_feishu_messages(limit=limit)}


@app.post("/api/feishu/webhook")
def feishu_event_callback(payload: Dict[str, Any]) -> Dict[str, Any]:
    """兼容飞书开放平台事件订阅 URL 校验（challenge）与群消息文本问答回调。"""
    # 0. 若配置了 Verification Token，则校验来源（防止任意人伪造飞书回调）
    expected_token = settings.feishu_verification_token.strip()
    if expected_token:
        header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
        got = payload.get("token") or header.get("token")
        if got != expected_token:
            raise HTTPException(status_code=401, detail="飞书 Verification Token 校验失败")

    # 1. 飞书首次绑定 Webhook 时的 URL Challenge 握手
    if "challenge" in payload:
        return {"challenge": payload["challenge"]}

    # 2. 解析飞书 im.message.receive_v1 事件文本（对任意畸形结构都不崩溃）
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    msg = event.get("message") if isinstance(event.get("message"), dict) else {}
    raw_content = msg.get("content", "")
    user_text = ""
    if isinstance(raw_content, str) and raw_content.strip():
        try:
            parsed = json.loads(raw_content)
            user_text = str(parsed.get("text", "")) if isinstance(parsed, dict) else str(parsed)
        except json.JSONDecodeError:
            user_text = raw_content
    elif payload.get("text"):
        user_text = str(payload["text"])
    user_text = user_text[:2000]

    if not user_text.strip():
        return {"ok": True, "ignored": True, "reason": "empty_message"}

    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    sender_ids = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
    sender_id = str(sender_ids.get("open_id") or payload.get("user_id") or "feishu_user")[:64]
    pack = payload.get("industry_pack")
    resp = agent.handle_query(
        user_text,
        # 安全：角色绝不信任回调报文自报（任何人都能伪造 payload.user_role=supervisor 越权取数），
        # 一律按普通客服处理；生产环境应按 open_id 查组织架构表得出真实角色
        user_role="agent",
        user_id=sender_id,
        industry_pack=pack if pack in INDUSTRY_PACKS else settings.industry_pack,
    )
    return {
        "ok": True,
        "trace_id": resp.trace_id,
        "reply_text": resp.answer,
        "escalated": resp.escalated,
        "ticket_id": resp.ticket["ticket_id"] if resp.ticket else None,
    }


# ==================== Audit, Cost Metrics & Eval ====================


@app.post("/api/admin/reset-demo")
def reset_demo(x_user_role: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """重置演示数据：种子订单的签收日期相对首次建库时间固定，隔天演示前重置可让“签收第 N 天”完全复现。"""
    require_privileged(x_user_role)
    db.reset_demo()
    return {"ok": True, "message": "演示数据已重置（订单/工单/审计/飞书消息）"}


@app.get("/api/audit/logs")
def get_audit_logs(limit: int = Query(50, ge=1, le=500)) -> Dict[str, Any]:
    return {"items": db.list_audit_logs(limit=limit)}


@app.get("/api/metrics")
def get_metrics() -> Dict[str, Any]:
    return db.get_metrics_summary()


@app.get("/api/eval/report")
def get_eval_report() -> Dict[str, Any]:
    if not EVAL_JSON_PATH.exists():
        return {"available": False, "message": "尚未运行评测，请点击『一键运行 45 题 Eval 对比』"}
    data = json.loads(EVAL_JSON_PATH.read_text(encoding="utf-8"))
    data["available"] = True
    return data


@app.post("/api/eval/run")
def run_eval_now() -> Dict[str, Any]:
    from eval.run_eval import execute_benchmark

    summary = execute_benchmark()
    summary["available"] = True
    return summary
