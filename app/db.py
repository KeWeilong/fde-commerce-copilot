"""SQLite 模拟 ERP（聚水潭/跨境订单风格）+ 审批工单 + 审计追踪数据库层。

说明：
- 使用标准库 sqlite3，零外部数据库运维负担，但严格包含商品/订单/工单/审计/飞书模拟消息 5 张规范表；
- 种子数据的签收日期按运行当天动态偏移，确保任意时间演示/评测时“签收第 N 天”逻辑始终精准一致。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from app.config import settings


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _days_ago_iso(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or settings.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._seed_if_empty()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS products (
                    sku TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    retail_price REAL NOT NULL,
                    cost_price REAL NOT NULL,
                    stock_qty INTEGER NOT NULL,
                    warehouse TEXT NOT NULL,
                    specs TEXT NOT NULL,
                    returnable INTEGER NOT NULL DEFAULT 1,
                    non_returnable_reason TEXT NOT NULL DEFAULT '',
                    batch_no TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_no TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL,
                    customer_phone TEXT NOT NULL,
                    customer_address TEXT NOT NULL,
                    vip_level TEXT NOT NULL DEFAULT 'normal',
                    sku TEXT NOT NULL,
                    qty INTEGER NOT NULL DEFAULT 1,
                    paid_amount REAL NOT NULL,
                    status TEXT NOT NULL,
                    carrier TEXT NOT NULL DEFAULT '',
                    tracking_no TEXT NOT NULL DEFAULT '',
                    logistics_note TEXT NOT NULL DEFAULT '',
                    has_shipping_insurance INTEGER NOT NULL DEFAULT 0,
                    channel TEXT NOT NULL DEFAULT '国内淘宝店',
                    created_at TEXT NOT NULL,
                    delivered_at TEXT,
                    FOREIGN KEY (sku) REFERENCES products(sku)
                );

                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    order_no TEXT,
                    customer_name TEXT,
                    issue_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    requested_compensation REAL NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL,
                    ai_draft_reply TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending_approval',
                    approver TEXT DEFAULT '',
                    approval_note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    trace_id TEXT PRIMARY KEY,
                    industry_pack TEXT NOT NULL,
                    user_role TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    query TEXT NOT NULL,
                    intent TEXT NOT NULL,
                    route_tier TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    tool_calls_json TEXT NOT NULL DEFAULT '[]',
                    rag_sources_json TEXT NOT NULL DEFAULT '[]',
                    guardrail_flags_json TEXT NOT NULL DEFAULT '[]',
                    escalated INTEGER NOT NULL DEFAULT 0,
                    ticket_id TEXT DEFAULT '',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    est_cost_cny REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ok',
                    answer_preview TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS feishu_messages (
                    msg_id TEXT PRIMARY KEY,
                    ticket_id TEXT,
                    delivery_mode TEXT NOT NULL,
                    target TEXT NOT NULL,
                    card_title TEXT NOT NULL,
                    card_payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def _seed_if_empty(self) -> None:
        with self.connect() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            if cnt > 0:
                return

            products = [
                (
                    "SKU-FJ-001",
                    "晋江飞织透气跑鞋（晨雾灰/42码）",
                    "运动鞋",
                    299.0,
                    96.0,
                    128,
                    "泉州晋江总仓",
                    "标准运动码，脚宽建议拍大半码；网面飞织+EVA轻弹中底",
                    1,
                    "",
                    "2026-10-B",
                ),
                (
                    "SKU-FJ-002",
                    "碳板竞速马拉松鞋（烈焰橙/41码）",
                    "专业跑鞋",
                    599.0,
                    218.0,
                    34,
                    "厦门海沧保税仓",
                    "鞋楦偏窄，宽脚建议拍大一码；全掌碳板+PEBA超临界发泡",
                    1,
                    "",
                    "2026-11-A",
                ),
                (
                    "SKU-FJ-003",
                    "全天候防泼水户外冲锋衣（玄武黑/L）",
                    "户外服饰",
                    489.0,
                    165.0,
                    62,
                    "福州仓山前置仓",
                    "三合一美式宽松版型，防水指数10000mm，正常码数选购",
                    1,
                    "",
                    "2026-11-C",
                ),
                (
                    "SKU-FJ-004",
                    "企业定制刺绣重磅卫衣（藏青/XL·含LOGO）",
                    "定制服饰",
                    259.0,
                    82.0,
                    0,
                    "泉州石狮定制车间",
                    "420g精梳棉，按企业图稿专属刺绣排产",
                    0,
                    "定制刺绣类商品非质量问题不支持7天无理由退换",
                    "2026-12-CUSTOM",
                ),
                (
                    "SKU-FJ-005",
                    "运动防臭毛巾底袜 5双装（均码39-44）",
                    "贴身配件",
                    49.0,
                    14.5,
                    540,
                    "泉州晋江总仓",
                    "新疆长绒棉抗菌底，均码39-44",
                    0,
                    "贴身穿着类商品拆封后非质量问题不支持7天无理由退换",
                    "2026-11-S",
                ),
            ]
            conn.executemany(
                """
                INSERT INTO products
                (sku, name, category, retail_price, cost_price, stock_qty, warehouse, specs, returnable, non_returnable_reason, batch_no)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                products,
            )

            orders = [
                (
                    "ORD20261201",
                    "陈明华",
                    "13859124321",
                    "福建省福州市鼓楼区五四路158号环球广场1204室",
                    "normal",
                    "SKU-FJ-001",
                    1,
                    299.0,
                    "in_transit",
                    "顺丰速运",
                    "SF168899001122",
                    "已从泉州晋江总仓发出，到达福州转运中心，预计明日派送",
                    1,
                    "国内天猫旗舰店",
                    _days_ago_iso(2),
                    None,
                ),
                (
                    "ORD20261202",
                    "林雅婷",
                    "13959887766",
                    "福建省厦门市思明区软件园二期望海路39号502室",
                    "normal",
                    "SKU-FJ-004",
                    1,
                    259.0,
                    "delivered",
                    "中通快递",
                    "ZTO7822334455",
                    "已签收（前台代收）",
                    1,
                    "国内抖音小店",
                    _days_ago_iso(6),
                    _days_ago_iso(3),
                ),
                (
                    "ORD20261203",
                    "王建国",
                    "13705953344",
                    "福建省泉州市丰泽区丰泽街318号中骏广场B座801",
                    "vip_gold",
                    "SKU-FJ-001",
                    1,
                    299.0,
                    "delivered",
                    "顺丰速运",
                    "SF168899003344",
                    "已签收（本人签收）",
                    1,
                    "国内淘宝店",
                    _days_ago_iso(8),
                    _days_ago_iso(5),
                ),
                (
                    "ORD20261204",
                    "张志伟",
                    "15860119988",
                    "福建省泉州市晋江市青阳街道阳光路88号",
                    "normal",
                    "SKU-FJ-002",
                    1,
                    599.0,
                    "delivered",
                    "京东物流",
                    "JDVA998877665",
                    "已签收（丰巢柜自取）",
                    0,
                    "国内京东店",
                    _days_ago_iso(15),
                    _days_ago_iso(12),
                ),
                (
                    "ORD20261205",
                    "Sarah Miller",
                    "+1-415-890-4421",
                    "742 Evergreen Terrace, Los Angeles, CA 90001, USA",
                    "normal",
                    "SKU-FJ-003",
                    1,
                    489.0,
                    "customs_hold",
                    "云途欧美专线",
                    "YT2026US889912",
                    "洛杉矶口岸清关查验中，已停滞12天无新轨迹",
                    0,
                    "美国独立站",
                    _days_ago_iso(18),
                    None,
                ),
                (
                    "ORD20261206",
                    "周总（星辰运动团购）",
                    "18650008899",
                    "福建省厦门市湖里区五缘湾商务营运中心A栋16层",
                    "vip_black",
                    "SKU-FJ-001",
                    10,
                    2680.0,
                    "delivered",
                    "顺丰重货",
                    "SF880011223344",
                    "已签收（企业前台签收）",
                    1,
                    "企业微信私域团购",
                    _days_ago_iso(5),
                    _days_ago_iso(2),
                ),
                (
                    "ORD20261207",
                    "刘小红",
                    "15059223311",
                    "福建省福州市仓山区金山大道618号橘园洲工业园",
                    "normal",
                    "SKU-FJ-001",
                    1,
                    299.0,
                    "delivered",
                    "圆通速递",
                    "YT5566778899",
                    "已签收（本人签收）",
                    0,
                    "国内淘宝店",
                    _days_ago_iso(25),
                    _days_ago_iso(22),
                ),
                (
                    "ORD20261208",
                    "赵磊",
                    "13600991122",
                    "福建省厦门市集美区杏林湾路492号",
                    "normal",
                    "SKU-FJ-005",
                    1,
                    49.0,
                    "delivered",
                    "极兔速递",
                    "JT3344556677",
                    "已签收（驿站代收）",
                    0,
                    "国内拼多多",
                    _days_ago_iso(5),
                    _days_ago_iso(2),
                ),
            ]
            conn.executemany(
                """
                INSERT INTO orders
                (order_no, customer_name, customer_phone, customer_address, vip_level, sku, qty, paid_amount,
                 status, carrier, tracking_no, logistics_note, has_shipping_insurance, channel, created_at, delivered_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                orders,
            )

    def create_ticket(
        self,
        *,
        trace_id: str,
        order_no: Optional[str],
        customer_name: Optional[str],
        issue_type: str,
        severity: str,
        requested_compensation: float,
        reason: str,
        ai_draft_reply: str,
    ) -> Dict[str, Any]:
        ticket_id = f"TK-{datetime.now().strftime('%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        now = _now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO tickets
                (ticket_id, trace_id, order_no, customer_name, issue_type, severity,
                 requested_compensation, reason, ai_draft_reply, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', ?, ?)
                """,
                (
                    ticket_id,
                    trace_id,
                    order_no or "",
                    customer_name or "",
                    issue_type,
                    severity,
                    float(requested_compensation),
                    reason,
                    ai_draft_reply,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return dict(row)

    def get_ticket(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return dict(row) if row else None

    def reset_demo(self) -> None:
        with self.connect() as conn:
            for tbl in ("feishu_messages", "audit_logs", "tickets", "orders", "products"):
                conn.execute(f"DELETE FROM {tbl}")
        self._seed_if_empty()

    def update_ticket_status(
        self, ticket_id: str, status: str, approver: str, approval_note: str
    ) -> Optional[Dict[str, Any]]:
        now = _now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE tickets
                SET status = ?, approver = ?, approval_note = ?, updated_at = ?
                WHERE ticket_id = ?
                """,
                (status, approver, approval_note, now, ticket_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return dict(row)

    def list_tickets(self, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tickets WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tickets ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def log_audit(self, record: Dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs
                (trace_id, industry_pack, user_role, user_id, query, intent, route_tier, model_used,
                 cache_hit, tool_calls_json, rag_sources_json, guardrail_flags_json, escalated,
                 ticket_id, latency_ms, input_tokens, output_tokens, est_cost_cny, status, answer_preview, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["trace_id"],
                    record["industry_pack"],
                    record["user_role"],
                    record["user_id"],
                    record["query"],
                    record["intent"],
                    record["route_tier"],
                    record["model_used"],
                    int(bool(record.get("cache_hit", False))),
                    json.dumps(record.get("tool_calls", []), ensure_ascii=False),
                    json.dumps(record.get("rag_sources", []), ensure_ascii=False),
                    json.dumps(record.get("guardrail_flags", []), ensure_ascii=False),
                    int(bool(record.get("escalated", False))),
                    record.get("ticket_id", ""),
                    int(record.get("latency_ms", 0)),
                    int(record.get("input_tokens", 0)),
                    int(record.get("output_tokens", 0)),
                    float(record.get("est_cost_cny", 0.0)),
                    record.get("status", "ok"),
                    record.get("answer_preview", "")[:240],
                    _now_iso(),
                ),
            )

    def list_audit_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["tool_calls"] = json.loads(d.pop("tool_calls_json") or "[]")
                d["rag_sources"] = json.loads(d.pop("rag_sources_json") or "[]")
                d["guardrail_flags"] = json.loads(d.pop("guardrail_flags_json") or "[]")
                out.append(d)
            return out

    def get_metrics_summary(self) -> Dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_queries,
                    COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
                    COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                    COALESCE(SUM(est_cost_cny), 0) AS total_cost_cny,
                    COALESCE(SUM(escalated), 0) AS total_escalated,
                    COALESCE(SUM(cache_hit), 0) AS total_cache_hits,
                    SUM(CASE WHEN route_tier = 'fast' THEN 1 ELSE 0 END) AS fast_count,
                    SUM(CASE WHEN route_tier = 'strong' THEN 1 ELSE 0 END) AS strong_count,
                    SUM(CASE WHEN route_tier = 'guardrail_block' THEN 1 ELSE 0 END) AS blocked_count
                FROM audit_logs
                """
            ).fetchone()
            pending_tickets = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE status = 'pending_approval'"
            ).fetchone()[0]
            approved_tickets = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE status = 'approved'"
            ).fetchone()[0]
            return {
                "total_queries": row["total_queries"],
                "avg_latency_ms": round(row["avg_latency_ms"], 1),
                "total_input_tokens": row["total_input_tokens"],
                "total_output_tokens": row["total_output_tokens"],
                "total_cost_cny": round(row["total_cost_cny"], 5),
                "avg_cost_cny": round(
                    row["total_cost_cny"] / row["total_queries"], 5
                )
                if row["total_queries"]
                else 0.0,
                "total_escalated": row["total_escalated"],
                "total_cache_hits": row["total_cache_hits"],
                "fast_route_count": row["fast_count"] or 0,
                "strong_route_count": row["strong_count"] or 0,
                "blocked_count": row["blocked_count"] or 0,
                "pending_tickets": pending_tickets,
                "approved_tickets": approved_tickets,
            }

    def save_feishu_message(
        self,
        *,
        ticket_id: str,
        delivery_mode: str,
        target: str,
        card_title: str,
        card_payload: Dict[str, Any],
        status: str,
    ) -> Dict[str, Any]:
        msg_id = f"FS-{uuid.uuid4().hex[:8].upper()}"
        now = _now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO feishu_messages
                (msg_id, ticket_id, delivery_mode, target, card_title, card_payload_json, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    ticket_id,
                    delivery_mode,
                    target,
                    card_title,
                    json.dumps(card_payload, ensure_ascii=False),
                    status,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM feishu_messages WHERE msg_id = ?", (msg_id,)).fetchone()
            d = dict(row)
            d["card_payload"] = json.loads(d.pop("card_payload_json"))
            return d

    def list_feishu_messages(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM feishu_messages ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["card_payload"] = json.loads(d.pop("card_payload_json"))
                out.append(d)
            return out
