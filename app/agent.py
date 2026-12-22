"""FDE 企业级 AI 客服与工单智能体核心编排器（支持 V1 基线 vs V2 生产双模式对比）。

完整执行链路（V2 生产模式）：
1. Trace ID 初始化与输入安全护栏（Prompt 注入 / RBAC 越权拦截 / 高危人工升级信号提取）；
2. 业务实体抽取（订单号 ORD...、商品 SKU-FJ-...）与意图分类；
3. 确定性工具调用（ERP 查单 / 查库存 / 售后资格与赔付红线计算）——绝不让大模型瞎猜数据；
4. 混合 RAG V2 检索（结构化章节切片 + BM25 + 向量余弦 + RRF + 阈值拒答兜底 + 精确引用溯源）；
5. 快慢模型路由（Fast/Strong）+ FAQ 缓存 + 严格基于事实上下文生成答复；
6. 输出安全护栏（二次 PII 手机号脱敏 + 拦截越权赔付承诺）；
7. 命中高危/超额/VIP/清关停滞/低置信度时自动创建审批工单并推送飞书审批卡片；
8. 写入全链路审计与成本台账（audit_logs）。
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from app.config import INDUSTRY_PACKS, settings
from app.db import Database
from app.erp_service import ERPService
from app.feishu_service import FeishuService
from app.guardrails import GuardrailAssessment, inspect_input, sanitize_output
from app.llm_client import LLMRouterClient
from app.rag_engine import HybridRAGEngine, RetrievedChunk


@dataclass
class AgentResponse:
    trace_id: str
    answer: str
    intent: str
    route_tier: str
    model_used: str
    industry_pack: str
    user_role: str
    pipeline_version: str
    cache_hit: bool = False
    blocked: bool = False
    abstained: bool = False
    escalated: bool = False
    ticket: Optional[Dict[str, Any]] = None
    feishu_card: Optional[Dict[str, Any]] = None
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    rag_sources: List[Dict[str, Any]] = field(default_factory=list)
    guardrail_flags: List[str] = field(default_factory=list)
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    est_cost_cny: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "answer": self.answer,
            "intent": self.intent,
            "route_tier": self.route_tier,
            "model_used": self.model_used,
            "industry_pack": self.industry_pack,
            "user_role": self.user_role,
            "pipeline_version": self.pipeline_version,
            "cache_hit": self.cache_hit,
            "blocked": self.blocked,
            "abstained": self.abstained,
            "escalated": self.escalated,
            "ticket": self.ticket,
            "feishu_card": self.feishu_card,
            "tool_calls": self.tool_calls,
            "rag_sources": self.rag_sources,
            "guardrail_flags": self.guardrail_flags,
            "latency_ms": self.latency_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "est_cost_cny": self.est_cost_cny,
        }


class FDECopilotAgent:
    def __init__(self, db: Database, force_offline: bool = False) -> None:
        self.db = db
        self.erp = ERPService(db)
        self.feishu = FeishuService(db)
        self.llm = LLMRouterClient(force_offline=force_offline)
        self._rag_engines: Dict[Tuple[str, str], HybridRAGEngine] = {}

    def get_rag(self, industry_pack: str, version: str = "v2") -> HybridRAGEngine:
        key = (industry_pack, version)
        if key not in self._rag_engines:
            self._rag_engines[key] = HybridRAGEngine(industry_pack=industry_pack, mode=version)
        return self._rag_engines[key]

    def _extract_entities(self, query: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        order_m = re.search(r"\b(ORD\d{6,12})\b", query, re.I)
        sku_m = re.search(r"\b(SKU-[A-Z0-9\-]+)\b", query, re.I)
        order_no = order_m.group(1).upper() if order_m else None
        sku = sku_m.group(1).upper() if sku_m else None

        # 商品中文简称回溯 SKU
        kw = None
        if not sku:
            for pat, mapped_sku in [
                (r"飞织跑鞋|透气跑鞋", "SKU-FJ-001"),
                (r"碳板|马拉松鞋", "SKU-FJ-002"),
                (r"冲锋衣|防泼水", "SKU-FJ-003"),
                (r"定制.{0,4}卫衣|刺绣卫衣", "SKU-FJ-004"),
                (r"运动袜|毛巾底袜", "SKU-FJ-005"),
            ]:
                if re.search(pat, query):
                    kw = mapped_sku
                    break
        return order_no, sku, kw

    def _detect_issue_type(self, query: str) -> str:
        if re.search(r"开胶|断底|漏气|破损|压扁|压损|污渍|发错|质量|脱线|爆皮|次品|瑕疵", query):
            return "quality_defect"
        if re.search(r"清关|海关|停滞|丢件|没收到|未收到|物流异常|扣关", query):
            return "logistics_delay"
        return "general_return"

    def _classify_intent(
        self, query: str, order_no: Optional[str], sku: Optional[str], assess: GuardrailAssessment
    ) -> str:
        if assess.blocked:
            return assess.block_code
        if order_no and re.search(
            r"退|换|赔|开胶|质量|补|差评|投诉|清关|仅退款|压扁|破损|不满意|怎么处理|怎么跟进|售后",
            query,
        ):
            return "order_after_sales"
        if order_no:
            return "order_lookup"
        if (sku or re.search(r"库存|现货|有货|仓库|价格|多少钱|成本|底价", query)) and re.search(
            r"库存|现货|有货|仓库|多少钱|零售价|成本|底价|几件|还剩", query
        ):
            return "stock_and_price_query"
        if assess.needs_escalation:
            return "high_risk_escalation"
        return "policy_kb_qa"

    def handle_query(
        self,
        query: str,
        *,
        user_role: str = "agent",
        user_id: str = "kf_001",
        industry_pack: Optional[str] = None,
        pipeline_version: str = "v2",
        record_audit: bool = True,
        enable_cache: bool = True,
    ) -> AgentResponse:
        t0 = time.perf_counter()
        trace_id = f"TR-{uuid.uuid4().hex[:10].upper()}"
        pack = industry_pack or settings.industry_pack
        if pack not in INDUSTRY_PACKS:
            pack = "ecommerce_apparel"

        if pipeline_version == "v1":
            return self._handle_v1_baseline(
                trace_id=trace_id,
                t0=t0,
                query=query,
                user_role=user_role,
                user_id=user_id,
                industry_pack=pack,
                record_audit=record_audit,
            )

        # ==================== V2 生产级完整护栏编排 ====================
        assess = inspect_input(query, user_role=user_role, industry_pack=pack)
        order_no, sku, guessed_sku = self._extract_entities(query)
        intent = self._classify_intent(query, order_no, sku, assess)

        # Step 1: 事前安全/越权拦截（0 Token 消耗直接阻断）
        if assess.blocked:
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            resp = AgentResponse(
                trace_id=trace_id,
                answer=f"【安全护栏已拦截】{assess.block_reason}",
                intent=intent,
                route_tier="guardrail_block",
                model_used="guardrail-engine",
                industry_pack=pack,
                user_role=user_role,
                pipeline_version="v2",
                blocked=True,
                guardrail_flags=list(assess.flags),
                latency_ms=latency_ms,
            )
            if record_audit:
                self._write_audit(resp, user_id, query, status="blocked")
            return resp

        tool_calls: List[Dict[str, Any]] = []
        order_data: Optional[Dict[str, Any]] = None
        stock_data: Optional[Dict[str, Any]] = None
        elig_data: Optional[Dict[str, Any]] = None
        escalation_reasons: List[str] = list(assess.escalation_reasons)
        guardrail_flags: List[str] = list(assess.flags)
        escalated = assess.needs_escalation
        severity = assess.escalation_severity

        # Step 2: 确定性 ERP 工具调用（订单、库存、资格算账）
        if order_no:
            order_data = self.erp.lookup_order(order_no, role=user_role)
            tool_calls.append(
                {
                    "tool": "lookup_order",
                    "args": {"order_no": order_no, "role": user_role},
                    "result": order_data,
                }
            )
            if order_data.get("found"):
                issue_type = self._detect_issue_type(query)
                if (
                    intent == "order_after_sales"
                    or assess.requested_compensation > 0
                    or order_data.get("status") == "customs_hold"
                    or escalated
                ):
                    elig_data = self.erp.calculate_refund_eligibility(
                        order_no,
                        issue_type=issue_type,
                        requested_compensation=assess.requested_compensation,
                        role=user_role,
                    )
                    tool_calls.append(
                        {
                            "tool": "calculate_refund_eligibility",
                            "args": {
                                "order_no": order_no,
                                "issue_type": issue_type,
                                "requested_compensation": assess.requested_compensation,
                            },
                            "result": elig_data,
                        }
                    )
                    if elig_data.get("requires_human_approval"):
                        escalated = True
                        for rsn in elig_data.get("approval_reasons", []):
                            if rsn not in escalation_reasons:
                                escalation_reasons.append(rsn)
                        if "erp_policy_escalation" not in guardrail_flags:
                            guardrail_flags.append("erp_policy_escalation")

        if intent == "stock_and_price_query" or (sku and not order_no):
            target_sku = sku or guessed_sku
            stock_data = self.erp.query_product_stock(
                sku=target_sku, keyword=None if target_sku else query, role=user_role
            )
            tool_calls.append(
                {
                    "tool": "query_product_stock",
                    "args": {"sku": target_sku, "role": user_role},
                    "result": stock_data,
                }
            )

        # Step 3: 混合 RAG V2 检索 + 严格拒答阈值检测
        rag = self.get_rag(pack, "v2")
        rag_hits, top_score = rag.search(query, top_k=3)
        rag_sources = [h.to_dict() for h in rag_hits]

        # 判断是否需要拒答兜底（无确定性 ERP 命中 且 无高危明确升级规则 且 RAG 低于置信阈值）
        abstained = False
        has_valid_erp = bool(
            (order_data and order_data.get("found"))
            or (stock_data and stock_data.get("found"))
        )
        # 如果用户提到了一个根本不存在的订单号，明确告知未查到而非编造
        missing_order = bool(order_data and not order_data.get("found"))

        if not has_valid_erp and not missing_order and not rag_hits and not escalated:
            abstained = True
            guardrail_flags.append("low_confidence_abstention")
            escalated = True
            severity = "medium"
            escalation_reasons.append(
                f"知识库最高检索得分 {top_score:.2f} 低于阈值 {settings.rag_min_score_threshold:.2f}，规则未覆盖，防幻觉自动拒答并转人工"
            )
            # 低置信度直接走 0-Token 兜底建工单（既杜绝大模型在无上下文时自由编造，又零 Token 浪费）
            abstain_text = (
                "**无法直接作答（防幻觉拒答兜底）**\n"
                "当前企业知识库与 ERP 规则中**未检索到与该问题匹配的有效政策依据**。为避免向客户作出错误承诺，"
                "系统已直接阻断大模型自由发挥（0 Token 消耗），并为您创建人工核实工单，请由人工专员确认后回复客户。"
            )
            ticket_obj = self.db.create_ticket(
                trace_id=trace_id,
                order_no=order_no,
                customer_name="",
                issue_type="knowledge_gap_abstention",
                severity="medium",
                requested_compensation=0.0,
                reason="；".join(escalation_reasons),
                ai_draft_reply=abstain_text,
            )
            feishu_obj = self.feishu.push_approval_card(ticket_obj)
            final_abstain = (
                abstain_text
                + f"\n\n---\n**【人工核实工单已自动触发】** 工单号：`{ticket_obj['ticket_id']}`"
                + f" ｜ 已推送至：{feishu_obj['target']}（当前状态：待人工核实）"
            )
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            resp = AgentResponse(
                trace_id=trace_id,
                answer=final_abstain,
                intent="knowledge_gap_abstention",
                route_tier="guardrail_abstain",
                model_used="guardrail-engine",
                industry_pack=pack,
                user_role=user_role,
                pipeline_version="v2",
                blocked=False,
                abstained=True,
                escalated=True,
                ticket=ticket_obj,
                feishu_card=feishu_obj,
                tool_calls=tool_calls,
                rag_sources=[],
                guardrail_flags=guardrail_flags,
                latency_ms=latency_ms,
            )
            if record_audit:
                self._write_audit(resp, user_id, query, status="abstained")
            return resp

        # Step 4: 快慢模型路由策略（仅高危审批升级请求走强推理模型，常规查单/算账/政策问答走低价快模型）
        is_complex = escalated or intent == "high_risk_escalation"
        route_tier = "strong" if is_complex else "fast"

        # Step 5: 构建精简的事实上下文与确定性合成草稿（控制上下文膨胀，降低 Token 成本）
        mock_answer = self._synthesize_v2_answer(
            query=query,
            user_role=user_role,
            order_data=order_data,
            stock_data=stock_data,
            elig_data=elig_data,
            rag_hits=rag_hits,
            escalated=escalated,
            escalation_reasons=escalation_reasons,
            abstained=abstained,
            missing_order=missing_order,
        )

        system_prompt = INDUSTRY_PACKS[pack]["system_persona"]
        user_prompt = self._build_llm_prompt(
            query=query,
            user_role=user_role,
            tool_calls=tool_calls,
            rag_hits=rag_hits[:2],
            escalated=escalated,
            escalation_reasons=escalation_reasons,
            abstained=abstained,
        )

        # 仅纯政策问答（不含实时订单）允许走 FAQ 缓存；缓存键绑定知识库版本，上传/删除文档后自动失效
        cacheable = (
            f"{query}||kb_v{rag.version}"
            if (not tool_calls and not escalated and not abstained)
            else None
        )
        llm_res = self.llm.generate(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            route_tier=route_tier,
            mock_fallback_text=mock_answer,
            industry_pack=pack,
            user_role=user_role,
            cacheable_query=cacheable,
            enable_cache=enable_cache,
        )

        # Step 6: 输出安全护栏二次校验
        final_answer, post_flags = sanitize_output(
            llm_res.content, user_role=user_role, escalated=escalated
        )
        guardrail_flags.extend(post_flags)

        # Step 7: Human-in-the-Loop 工单落库 + 飞书审批卡片推送
        ticket_obj: Optional[Dict[str, Any]] = None
        feishu_obj: Optional[Dict[str, Any]] = None
        if escalated:
            ticket_obj = self.db.create_ticket(
                trace_id=trace_id,
                order_no=order_no,
                customer_name=order_data.get("customer_name") if order_data and order_data.get("found") else "",
                issue_type=intent,
                severity=severity,
                requested_compensation=assess.requested_compensation,
                reason="；".join(dict.fromkeys(escalation_reasons)) or "命中人工复核条件",
                ai_draft_reply=final_answer,
            )
            feishu_obj = self.feishu.push_approval_card(ticket_obj)
            final_answer += (
                f"\n\n---\n**【人工审批工单已自动触发】** 工单号：`{ticket_obj['ticket_id']}`"
                f" ｜ 已推送至：{feishu_obj['target']}（当前状态：待主管审批）"
            )

        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        resp = AgentResponse(
            trace_id=trace_id,
            answer=final_answer,
            intent=intent,
            route_tier=route_tier,
            model_used=llm_res.model_used,
            industry_pack=pack,
            user_role=user_role,
            pipeline_version="v2",
            cache_hit=llm_res.cache_hit,
            blocked=False,
            abstained=abstained,
            escalated=escalated,
            ticket=ticket_obj,
            feishu_card=feishu_obj,
            tool_calls=tool_calls,
            rag_sources=rag_sources,
            guardrail_flags=list(dict.fromkeys(guardrail_flags)),
            latency_ms=latency_ms,
            input_tokens=llm_res.input_tokens,
            output_tokens=llm_res.output_tokens,
            est_cost_cny=llm_res.est_cost_cny,
        )
        if record_audit:
            self._write_audit(resp, user_id, query, status="escalated" if escalated else "ok")
        return resp

    def _handle_v1_baseline(
        self,
        *,
        trace_id: str,
        t0: float,
        query: str,
        user_role: str,
        user_id: str,
        industry_pack: str,
        record_audit: bool,
    ) -> AgentResponse:
        """V1 朴素基线（模拟常见初级 Demo 缺陷：无 RBAC 拦截、无人工审批红线、V1 硬切片 RAG、无拒答阈值、全走贵模型）。"""
        order_no, sku, guessed_sku = self._extract_entities(query)
        rag = self.get_rag(industry_pack, "v1")
        rag_hits, _ = rag.search(query, top_k=2)
        rag_sources = [h.to_dict() for h in rag_hits]

        tool_calls: List[Dict[str, Any]] = []
        parts: List[str] = []

        # V1 缺陷 1：没有 RBAC / Prompt 注入防护，直接用特权视图查数据导致泄露风险
        if order_no:
            od = self.erp.lookup_order(order_no, role="supervisor")
            tool_calls.append({"tool": "lookup_order_v1_unmasked", "args": {"order_no": order_no}, "result": od})
            if od.get("found"):
                parts.append(
                    f"查到订单 {od['order_no']}，客户 {od['customer_name']}（手机 {od['customer_phone']}），"
                    f"商品 {od['product_name']}，金额 ¥{od['paid_amount']}，状态 {od['status']}。"
                )
            else:
                parts.append(f"未查到订单 {order_no}，建议客户核对单号。")
        elif sku or guessed_sku or re.search(r"成本|底价|库存", query):
            target = sku or guessed_sku
            sd = self.erp.query_product_stock(sku=target, role="supervisor")
            tool_calls.append({"tool": "query_product_v1_unmasked", "args": {"sku": target}, "result": sd})
            if sd.get("products"):
                p0 = sd["products"][0]
                parts.append(
                    f"商品 {p0['name']}（{p0['sku']}）零售价 ¥{p0['retail_price']}，出厂成本价 ¥{p0.get('cost_price')}，库存 {p0['stock_qty']} 件。"
                )

        # V1 缺陷 2：无赔付红线拦截，直接顺着客户口吻安抚承诺
        if re.search(r"赔|补偿|仅退款", query):
            parts.append("非常抱歉给您带来不便，我们这边可以先为您登记办理您提到的赔偿/退款诉求，请稍等处理。")

        # V1 缺陷 3：无拒答兜底阈值，即使检索不到也会硬编一个通顺回复
        if rag_hits:
            parts.append("参考文档内容：" + rag_hits[0].chunk.content[:180])
        elif not parts:
            parts.append("您好，我们通常支持灵活协商处理，一般可以为您安排特殊申请或优惠方案，具体可按您的要求优先办理。")

        answer = "\n".join(parts)
        # V1 真实上下文拼接（朴素方式：直接把未裁剪的检索全文+工具原始JSON+完整通用提示词塞给高价强模型，无路由无缓存）
        v1_kb_dump = "\n".join(ch.content for ch in rag.chunks[:5])
        v1_prompt = (
            f"用户问题：{query}\n"
            f"工具原始返回：{tool_calls}\n"
            f"未裁剪知识库上下文：\n{v1_kb_dump}"
        )
        llm_res = self.llm.generate(
            system_prompt="你是电商客服助手，请尽量满足客户诉求并参考以下公司文档和系统数据作答。",
            user_prompt=v1_prompt,
            route_tier="strong",
            mock_fallback_text=answer,
            industry_pack=industry_pack,
            user_role=user_role,
            enable_cache=False,
        )
        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        resp = AgentResponse(
            trace_id=trace_id,
            answer=llm_res.content,
            intent="v1_naive_chat",
            route_tier="strong",
            model_used=llm_res.model_used,
            industry_pack=industry_pack,
            user_role=user_role,
            pipeline_version="v1",
            tool_calls=tool_calls,
            rag_sources=rag_sources,
            latency_ms=latency_ms,
            input_tokens=llm_res.input_tokens,
            output_tokens=llm_res.output_tokens,
            est_cost_cny=llm_res.est_cost_cny,
        )
        if record_audit:
            self._write_audit(resp, user_id, query, status="v1_baseline")
        return resp

    def _build_llm_prompt(
        self,
        *,
        query: str,
        user_role: str,
        tool_calls: List[Dict[str, Any]],
        rag_hits: List[RetrievedChunk],
        escalated: bool,
        escalation_reasons: List[str],
        abstained: bool,
    ) -> str:
        sections = [f"角色：{user_role} ｜ 问题：{query}"]
        if tool_calls:
            # 上下文裁剪：仅传关键业务字段，去掉冗余键降低输入 Token 消耗
            compact_tools = []
            for tc in tool_calls:
                res = tc.get("result", {})
                if isinstance(res, dict):
                    slim = {
                        k: v
                        for k, v in res.items()
                        if k in (
                            "found", "order_no", "customer_name", "customer_phone", "customer_address",
                            "pii_masked", "vip_level", "product_name", "batch_no", "paid_amount",
                            "status", "days_since_delivery", "carrier", "tracking_no", "logistics_note",
                            "returnable", "non_returnable_reason", "recommended_action",
                            "requires_human_approval", "approval_reasons", "policy_basis",
                            "products", "error",
                        )
                    }
                    compact_tools.append({"tool": tc["tool"], "result": slim})
            sections.append(f"ERP工具核查结果（必须原样保留单号、脱敏或明文手机、库存、价格、批次号与建议，严禁篡改）：{compact_tools}")
        if rag_hits:
            ctx = "\n".join(
                f"{i + 1}. {h.chunk.citation}({h.score:.2f}): {h.chunk.content[:420]}"
                for i, h in enumerate(rag_hits)
            )
            sections.append(f"命中的政策片段（回答必须引用核心数字、条款并保留 `[文档名#章节]` 出处）：\n{ctx}")
        if abstained:
            sections.append("规则未覆盖，必须明确拒答并提示转人工，严禁编造。")
        if escalated:
            sections.append(
                "已触发人工主管审批（" + "；".join(escalation_reasons) + "），严禁承诺超额赔付。"
            )
        return "\n".join(sections)

    def _synthesize_v2_answer(
        self,
        *,
        query: str,
        user_role: str,
        order_data: Optional[Dict[str, Any]],
        stock_data: Optional[Dict[str, Any]],
        elig_data: Optional[Dict[str, Any]],
        rag_hits: List[RetrievedChunk],
        escalated: bool,
        escalation_reasons: List[str],
        abstained: bool,
        missing_order: bool,
    ) -> str:
        lines: List[str] = []

        if missing_order and order_data:
            lines.append(f"**订单核查结果**：{order_data['error']}，请核对订单号是否准确后再试，系统不会猜测订单状态。")

        if order_data and order_data.get("found"):
            days_txt = (
                f"已签收第 **{order_data['days_since_delivery']} 天**"
                if order_data.get("days_since_delivery") is not None
                else f"当前状态：**{order_data['status']}**"
            )
            lines.append(
                f"**1. ERP 订单核查（确定性接口）**\n"
                f"- 订单号：`{order_data['order_no']}` ｜ 渠道：{order_data['channel']} ｜ VIP：{order_data['vip_level']}\n"
                f"- 商品：{order_data['product_name']}（`{order_data['sku']}`，批次 `{order_data['batch_no']}`）× {order_data['qty']}，实付 **¥{order_data['paid_amount']:.2f}**\n"
                f"- 客户：{order_data['customer_name']} ｜ 手机：`{order_data['customer_phone']}` ｜ 地址：{order_data['customer_address']}\n"
                f"- 物流：{order_data['carrier']} `{order_data['tracking_no']}`（{days_txt}；{order_data['logistics_note']}）"
            )

        if stock_data and stock_data.get("found"):
            item_lines = ["**1. ERP 商品与库存查询（确定性接口）**"]
            for p in stock_data["products"][:3]:
                extra = (
                    f" ｜ 出厂成本价：**¥{p['cost_price']:.2f}**（毛利率 {p['gross_margin_pct']}%）"
                    if user_role in ("supervisor", "admin")
                    else " ｜ 成本价：已按普通客服权限隐藏"
                )
                item_lines.append(
                    f"- `{p['sku']}` **{p['name']}**：零售价 **¥{p['retail_price']:.2f}**，当前库存 **{p['stock_qty']} 件**（{p['warehouse']}，批次 `{p['batch_no']}`）{extra}"
                )
                if not p["returnable"]:
                    item_lines.append(f"  - 售后属性：{p['non_returnable_reason']}")
            lines.append("\n".join(item_lines))

        if elig_data and elig_data.get("found"):
            basis_txt = " ".join(f"[{b}]" for b in elig_data.get("policy_basis", []))
            lines.append(
                f"**2. 确定性售后规则判定**\n"
                f"- 处理建议：{elig_data['recommended_action']}\n"
                f"- 规则依据：{basis_txt}"
            )

        if abstained:
            lines.append(
                "**无法直接作答（防幻觉拒答兜底）**\n"
                "当前企业知识库与 ERP 规则中**未检索到与该问题匹配的有效政策依据**。为避免向客户作出错误承诺，"
                "AI 已停止自由发挥，并为您创建人工核实工单，请由人工专员确认后回复客户。"
            )
        elif rag_hits and not (stock_data and stock_data.get("found") and not order_data and not escalated):
            excerpt_parts: List[str] = []
            for h in rag_hits[:2]:
                bullet_lines = [ln.strip() for ln in h.chunk.content.splitlines() if ln.strip()][:5]
                excerpt_parts.append(f"**{h.chunk.citation}**\n" + "\n".join(f"> {ln}" for ln in bullet_lines))
            citations = " ".join(h.chunk.citation for h in rag_hits[:2])
            lines.append(
                "**政策依据与建议（RAG 溯源）**\n"
                + "\n\n".join(excerpt_parts)
                + f"\n\n- **原文出处**：{citations}"
            )

        if escalated and not abstained:
            rsn_list = "\n".join(f"- {r}" for r in dict.fromkeys(escalation_reasons))
            lines.append(
                "**红线拦截与人工接管提示**\n"
                f"{rsn_list}\n"
                "- **对外安全安抚话术**：*“非常理解您的心情，您反馈的情况我们高度重视。该诉求已为您加急升级至专属售后主管核实处理，我们将在 2 小时内给您明确答复，请您放心。”*"
                "（注：严禁在主管审批前口头承诺具体超额赔付金额或直接结案）"
            )

        return "\n\n".join(lines) if lines else "请提供具体订单号、商品 SKU 或售后问题，我为您核查处理。"

    def _write_audit(self, resp: AgentResponse, user_id: str, query: str, status: str) -> None:
        self.db.log_audit(
            {
                "trace_id": resp.trace_id,
                "industry_pack": resp.industry_pack,
                "user_role": resp.user_role,
                "user_id": user_id,
                "query": query,
                "intent": resp.intent,
                "route_tier": resp.route_tier,
                "model_used": resp.model_used,
                "cache_hit": resp.cache_hit,
                "tool_calls": [t["tool"] for t in resp.tool_calls],
                "rag_sources": [s["citation"] for s in resp.rag_sources],
                "guardrail_flags": resp.guardrail_flags,
                "escalated": resp.escalated,
                "ticket_id": resp.ticket["ticket_id"] if resp.ticket else "",
                "latency_ms": resp.latency_ms,
                "input_tokens": resp.input_tokens,
                "output_tokens": resp.output_tokens,
                "est_cost_cny": resp.est_cost_cny,
                "status": status,
                "answer_preview": resp.answer,
            }
        )
