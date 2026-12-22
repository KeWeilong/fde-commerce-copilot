"""飞书交互式审批卡片推送服务（支持真实飞书群机器人 Webhook + 本地模拟器双模式）。

设计目的：
- 当 `.env` 配置了 `FEISHU_WEBHOOK_URL` 时，真实发送飞书 Interactive Card JSON；
- 未配置 Webhook 时，自动切换为内置『飞书审批群模拟器』并持久化至 SQLite，方便本地与面试现场直接演示“工单推送 -> 主管点击批准/驳回 -> 状态回写 ERP”闭环。
"""

from __future__ import annotations

from typing import Any, Dict

import httpx

from app.config import settings
from app.db import Database


class FeishuService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def build_approval_card(self, ticket: Dict[str, Any]) -> Dict[str, Any]:
        sev = ticket.get("severity", "high")
        template = "red" if sev == "critical" else ("orange" if sev == "high" else "blue")
        sev_label = {"critical": "P0 紧急舆情/安全", "high": "P1 高危红线审批", "medium": "P2 人工复核"}.get(
            sev, "人工审批"
        )
        title = f"【{sev_label}】工单 {ticket['ticket_id']} 待主管审批"

        comp_str = (
            f"¥{ticket['requested_compensation']:.2f}"
            if ticket.get("requested_compensation", 0) > 0
            else "无明确现金索赔"
        )
        order_str = ticket.get("order_no") or "未绑定订单"
        cust_str = ticket.get("customer_name") or "未识别客户"

        return {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": template,
                    "title": {"tag": "plain_text", "content": title},
                },
                "elements": [
                    {
                        "tag": "div",
                        "fields": [
                            {"is_short": True, "text": {"tag": "lark_md", "content": f"**工单号**\n{ticket['ticket_id']}"}},
                            {"is_short": True, "text": {"tag": "lark_md", "content": f"**关联订单**\n{order_str}"}},
                            {"is_short": True, "text": {"tag": "lark_md", "content": f"**客户**\n{cust_str}"}},
                            {"is_short": True, "text": {"tag": "lark_md", "content": f"**索赔诉求**\n{comp_str}"}},
                        ],
                    },
                    {"tag": "hr"},
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": f"**触发红线原因**\n{ticket['reason']}",
                        },
                    },
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": f"**AI 建议安抚草稿（未承诺超额赔付）**\n{ticket['ai_draft_reply'][:320]}",
                        },
                    },
                    {
                        "tag": "note",
                        "elements": [
                            {
                                "tag": "plain_text",
                                "content": f"Trace ID: {ticket['trace_id']} | 请在管理台或飞书回传『批准/驳回』指令",
                            }
                        ],
                    },
                ],
            },
        }

    def push_approval_card(self, ticket: Dict[str, Any]) -> Dict[str, Any]:
        payload = self.build_approval_card(ticket)
        title = payload["card"]["header"]["title"]["content"]
        webhook = (settings.feishu_webhook_url or "").strip()

        if webhook:
            status = "sent_live"
            try:
                with httpx.Client(timeout=8.0) as client:
                    resp = client.post(webhook, json=payload)
                    if resp.status_code >= 400:
                        status = f"live_http_{resp.status_code}"
                    else:
                        # 飞书自定义机器人在关键词/签名/IP 白名单校验失败时仍返回 HTTP 200，
                        # 真实结果在响应体 code（新版）或 StatusCode（旧版）字段，非 0 即失败
                        try:
                            body = resp.json()
                        except ValueError:
                            body = {}
                        code = body.get("code", body.get("StatusCode", 0)) if isinstance(body, dict) else 0
                        if code not in (0, None):
                            msg = str(body.get("msg") or body.get("StatusMessage") or "")[:60]
                            status = f"live_rejected_code_{code}: {msg}"
            except Exception as exc:
                status = f"live_failed_fallback_sim: {type(exc).__name__}"
            return self.db.save_feishu_message(
                ticket_id=ticket["ticket_id"],
                delivery_mode="live_webhook",
                target=webhook[:48] + "...",
                card_title=title,
                card_payload=payload,
                status=status,
            )

        return self.db.save_feishu_message(
            ticket_id=ticket["ticket_id"],
            delivery_mode="simulator",
            target="飞书售后主管审批群（本地模拟器）",
            card_title=title,
            card_payload=payload,
            status="delivered_to_simulator",
        )
