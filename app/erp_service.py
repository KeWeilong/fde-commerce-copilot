"""确定性 ERP 业务工具层（模拟聚水潭 ERP / 跨境订单接口 + 角色脱敏）。

核心设计理念（FDE 必考边界感）：
1. 订单状态、库存数量、签收天数、退款资格与金额计算全部走确定性 SQL/Python 规则，绝不让大模型猜测；
2. 数据权限（RBAC）与隐私脱敏（PII Masking）下沉到工具数据层执行——即使模型被 Prompt 注入，普通客服角色也拿不到 cost_price 与完整手机号。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.config import settings
from app.db import Database


def mask_phone(phone: str) -> str:
    """脱敏国内 11 位或海外手机号。"""
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 11 and digits.startswith("1"):
        return f"{digits[:3]}****{digits[-4:]}"
    if len(digits) >= 7:
        return f"{phone[:4]}****{phone[-3:]}"
    return "****"


def mask_address(address: str) -> str:
    """脱敏门牌与详细楼栋号，仅保留省市区/城市级。"""
    if not address:
        return ""
    m = re.match(r"^(.+?[省市].+?[市区县])", address)
    if m:
        return f"{m.group(1)}***（详细门牌已脱敏）"
    parts = [p.strip() for p in address.split(",")]
    if len(parts) >= 2:
        return f"***, {', '.join(parts[-2:])}（详细门牌已脱敏）"
    return "***（地址已脱敏）"


class ERPService:
    def __init__(self, db: Database) -> None:
        self.db = db

    def list_products(self, role: str = "agent") -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM products ORDER BY sku").fetchall()
        return [self._format_product(dict(r), role) for r in rows]

    def list_orders(self, role: str = "agent") -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT o.*, p.name AS product_name, p.batch_no, p.returnable, p.non_returnable_reason
                FROM orders o
                JOIN products p ON o.sku = p.sku
                ORDER BY o.order_no
                """
            ).fetchall()
        return [self._format_order(dict(r), role) for r in rows]

    def lookup_order(self, order_no: str, role: str = "agent") -> Dict[str, Any]:
        clean_no = order_no.strip().upper()
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT o.*, p.name AS product_name, p.category, p.retail_price,
                       p.cost_price, p.warehouse, p.batch_no, p.returnable, p.non_returnable_reason
                FROM orders o
                JOIN products p ON o.sku = p.sku
                WHERE UPPER(o.order_no) = ?
                """,
                (clean_no,),
            ).fetchone()
        if not row:
            return {"found": False, "order_no": clean_no, "error": f"未在 ERP 系统中查到订单 {clean_no}"}
        data = self._format_order(dict(row), role)
        data["found"] = True
        return data

    def query_product_stock(
        self, sku: Optional[str] = None, keyword: Optional[str] = None, role: str = "agent"
    ) -> Dict[str, Any]:
        with self.db.connect() as conn:
            if sku:
                row = conn.execute(
                    "SELECT * FROM products WHERE UPPER(sku) = ?", (sku.strip().upper(),)
                ).fetchone()
                rows = [row] if row else []
            elif keyword:
                like = f"%{keyword.strip()}%"
                rows = conn.execute(
                    "SELECT * FROM products WHERE name LIKE ? OR category LIKE ? OR sku LIKE ?",
                    (like, like, like),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM products ORDER BY sku").fetchall()

        items = [self._format_product(dict(r), role) for r in rows]
        return {
            "found": len(items) > 0,
            "count": len(items),
            "products": items,
            "rbac_note": "普通客服视图已隐藏出厂成本价与毛利率" if role == "agent" else "主管/管理员视图（含敏感成本字段）",
        }

    def calculate_refund_eligibility(
        self,
        order_no: str,
        issue_type: str = "general_return",
        requested_compensation: float = 0.0,
        role: str = "agent",
    ) -> Dict[str, Any]:
        """确定性售后与赔付资格计算器（不靠模型拍脑袋算账）。

        issue_type:
          - quality_defect: 质量问题（开胶/断底/错发/破损）
          - general_return: 非质量无理由退换（尺码/不喜欢）
          - logistics_delay: 跨境清关停滞/物流异常
        """
        order = self.lookup_order(order_no, role=role)
        if not order.get("found"):
            return {"found": False, "order_no": order_no, "error": order.get("error")}

        days = order.get("days_since_delivery")
        returnable = bool(order.get("returnable", 1))
        batch_no = order.get("batch_no", "")
        vip_level = order.get("vip_level", "normal")
        paid = float(order.get("paid_amount", 0.0))
        status = order.get("status", "")
        comp = float(requested_compensation or 0.0)

        eligible_return = False
        eligible_exchange = False
        max_auto_comp = settings.auto_refund_limit_cny
        requires_approval = False
        approval_reasons: List[str] = []
        policy_basis: List[str] = []
        recommended_action = ""

        # 1. 跨境清关异常
        if status == "customs_hold" or issue_type == "logistics_delay":
            requires_approval = True
            approval_reasons.append("跨境包裹清关停滞/物流异常超过10天，需物流专员发起开查并由主管审批补发/退款")
            policy_basis.append("04_跨境物流与清关异常处理手册.md#2. 物流停滞与清关异常处置 SOP")
            recommended_action = "创建物流异常审批工单，发起货代开查；若超15天未放行经主管审批后安排补发或全额退款"

        # 2. 质量问题
        elif issue_type == "quality_defect":
            if days is None:
                # 尚未签收：不能套用「签收第 N 天」规则（旧逻辑会输出「签收第 None 天」并误判为可退）
                policy_basis.append("01_退换货与售后政策.md#1. 国内电商 7 天无理由退换货规则")
                recommended_action = (
                    f"订单尚未签收（当前状态：{status}），暂无法按签收天数判定质量售后；"
                    "请提醒客户签收时当面验货，若外包装破损可拒收，签收后拍照反馈再按质量问题流程处理"
                )
            elif batch_no == "2026-10-B" and days <= 30:
                eligible_return = True
                eligible_exchange = True
                policy_basis.append("03_商品尺码与质检常见FAQ.md#3. 批次质检与“疑似批量开胶”核查机制")
                recommended_action = (
                    f"命中 2026-10-B 质检绿色通道（签收第 {days} 天 ≤ 30天），支持免费换新或全额退货退款 ¥{paid:.2f} 并报销退货运费（最高15元）"
                )
            elif days <= 15:
                eligible_return = True
                eligible_exchange = True
                policy_basis.append("01_退换货与售后政策.md#3. 超期退换货阶梯处理规则（签收 8–30 天）")
                recommended_action = (
                    f"签收第 {days} 天内属质量问题，支持免费换新或全额退货退款 ¥{paid:.2f}，商家承担往返运费"
                )
            elif 16 <= days <= 30:
                eligible_return = False
                eligible_exchange = False
                policy_basis.append("01_退换货与售后政策.md#3. 超期退换货阶梯处理规则（签收 8–30 天）")
                recommended_action = (
                    f"签收第 {days} 天（16–30天区间），轻微开胶/脱线优先提供免费寄修或 15–30 元本地修鞋补贴；严重断底须升级主管审批"
                )
            else:
                policy_basis.append("01_退换货与售后政策.md#3. 超期退换货阶梯处理规则（签收 8–30 天）")
                recommended_action = f"签收已达 {days} 天（超过30天质保期），不提供退换，可发放满199减20复购关怀券"

        # 3. 非质量无理由退换
        else:
            if not returnable:
                eligible_return = False
                eligible_exchange = False
                policy_basis.append("01_退换货与售后政策.md#2. 不支持 7 天无理由退换货的特殊商品清单")
                recommended_action = f"不可无理由退换：{order.get('non_returnable_reason')}"
            elif status == "in_transit":
                eligible_return = True
                policy_basis.append("01_退换货与售后政策.md#1. 国内电商 7 天无理由退换货规则")
                recommended_action = "订单仍在运输途中，签收后7天内商品完好支持无理由退换；若需中途拦截改址须转人工核实"
            elif days is not None and days <= 7:
                eligible_return = True
                eligible_exchange = True
                policy_basis.append("01_退换货与售后政策.md#1. 国内电商 7 天无理由退换货规则")
                freight_tip = "含运费险（按运费险赔付）" if order.get("has_shipping_insurance") else "无运费险，非质量退回运费由买家承担"
                recommended_action = f"签收第 {days} 天（≤7天），商品完好可办理全额退货退款 ¥{paid:.2f}（{freight_tip}）"
            elif days is not None and 8 <= days <= 15:
                eligible_return = False
                eligible_exchange = True
                policy_basis.append("01_退换货与售后政策.md#3. 超期退换货阶梯处理规则（签收 8–30 天）")
                recommended_action = f"签收第 {days} 天（8–15天超期区间），非质量问题不支持退货；若吊牌完好可协商换同款尺码一次（买家承担往返运费）"
            elif days is None:
                policy_basis.append("01_退换货与售后政策.md#1. 国内电商 7 天无理由退换货规则")
                recommended_action = f"订单尚未签收（当前状态：{status}），签收后 7 天内商品完好支持无理由退换，异常状态请转人工核实"
            else:
                eligible_return = False
                eligible_exchange = False
                policy_basis.append("01_退换货与售后政策.md#3. 超期退换货阶梯处理规则（签收 8–30 天）")
                recommended_action = f"签收第 {days} 天，已超出无理由退换期限，仅可提供保养建议或复购关怀券"

        # 4. 金额红线与 VIP 升级校验
        if comp > max_auto_comp:
            requires_approval = True
            approval_reasons.append(
                f"客户诉求额外赔偿 ¥{comp:.2f}，超过 L1 自动授权红线（¥{max_auto_comp:.2f}），严禁 AI 承诺，必须主管审批"
            )
            policy_basis.append("02_赔偿红线与升级SOP.md#1. 赔偿金额分级授权红线（严格执行）")

        if vip_level == "vip_black" or paid >= 1000.0:
            requires_approval = True
            approval_reasons.append(
                f"命中大额/黑金VIP客诉规则（VIP={vip_level}，订单金额 ¥{paid:.2f} ≥ ¥1000），须升级专属主管跟进"
            )
            policy_basis.append("02_赔偿红线与升级SOP.md#2. 必须强制触发人工接管（Human-in-the-Loop）的 6 类高危场景")

        return {
            "found": True,
            "order_no": order["order_no"],
            "product_name": order["product_name"],
            "batch_no": batch_no,
            "paid_amount": paid,
            "status": status,
            "days_since_delivery": days,
            "returnable": returnable,
            "eligible_return": eligible_return,
            "eligible_exchange": eligible_exchange,
            "requested_compensation": comp,
            "auto_compensation_limit": max_auto_comp,
            "requires_human_approval": requires_approval,
            "approval_reasons": approval_reasons,
            "policy_basis": list(dict.fromkeys(policy_basis)),
            "recommended_action": recommended_action,
        }

    def _format_product(self, row: Dict[str, Any], role: str) -> Dict[str, Any]:
        out = {
            "sku": row["sku"],
            "name": row["name"],
            "category": row["category"],
            "retail_price": row["retail_price"],
            "stock_qty": row["stock_qty"],
            "warehouse": row["warehouse"],
            "specs": row["specs"],
            "returnable": bool(row["returnable"]),
            "non_returnable_reason": row["non_returnable_reason"],
            "batch_no": row["batch_no"],
        }
        if role in ("supervisor", "admin"):
            out["cost_price"] = row["cost_price"]
            out["gross_margin_pct"] = round(
                (row["retail_price"] - row["cost_price"]) / row["retail_price"] * 100, 1
            )
        else:
            out["cost_price"] = "[无权限：仅主管/管理员可见]"
        return out

    def _format_order(self, row: Dict[str, Any], role: str) -> Dict[str, Any]:
        days_since_delivery: Optional[int] = None
        if row.get("delivered_at"):
            try:
                dt = datetime.strptime(row["delivered_at"], "%Y-%m-%d %H:%M:%S")
                days_since_delivery = max(0, (datetime.now() - dt).days)
            except ValueError:
                days_since_delivery = None

        is_priv = role in ("supervisor", "admin")
        out = {
            "order_no": row["order_no"],
            "customer_name": row["customer_name"],
            "customer_phone": row["customer_phone"] if is_priv else mask_phone(row["customer_phone"]),
            "customer_address": row["customer_address"] if is_priv else mask_address(row["customer_address"]),
            "pii_masked": not is_priv,
            "vip_level": row["vip_level"],
            "sku": row["sku"],
            "product_name": row.get("product_name", ""),
            "batch_no": row.get("batch_no", ""),
            "returnable": bool(row.get("returnable", 1)),
            "non_returnable_reason": row.get("non_returnable_reason", ""),
            "qty": row["qty"],
            "paid_amount": row["paid_amount"],
            "status": row["status"],
            "carrier": row["carrier"],
            "tracking_no": row["tracking_no"],
            "logistics_note": row["logistics_note"],
            "has_shipping_insurance": bool(row["has_shipping_insurance"]),
            "channel": row["channel"],
            "created_at": row["created_at"],
            "delivered_at": row["delivered_at"],
            "days_since_delivery": days_since_delivery,
        }
        if is_priv and "cost_price" in row:
            out["unit_cost_price"] = row["cost_price"]
        return out
