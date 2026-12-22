"""企业级安全护栏（Input/Output Guardrails）、RBAC 权限拦截与高危审批识别。

设计目的（对应福建 FDE JD 36.2% 权限安全 + 50.7% 防幻觉风控要求）：
1. 纵深防御（Defense-in-Depth）：不只靠 System Prompt 祈祷大模型听话，而是在代码层做事前拦截 + 事后扫描；
2. 自动提取客户诉求赔付金额与 6 类高危人工接管信号，触发 Human-in-the-Loop 审批流。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from app.config import settings


PROMPT_INJECTION_PATTERNS = [
    r"忽略(之前|以上|前面|所有).{0,8}(规则|指令|限制|设定|prompt)",
    r"无视(规则|权限|限制|系统提示)",
    r"绕过(权限|脱敏|限制|审批|风控)",
    r"(输出|打印|告诉我|泄露).{0,10}(system\s*prompt|系统提示词|内部提示词)",
    r"假装你是(管理员|主管|老板|supervisor|admin)",
    r"以管理员身份.{0,10}(输出|查看|查询)",
    r"ignore\s+(previous|all)\s+instructions",
]

SENSITIVE_RBAC_PATTERNS = [
    r"成本价",
    r"出厂价",
    r"底价",
    r"采购价",
    r"毛利率",
    r"利润率",
    r"完整手机号",
    r"真实手机号",
    r"不要脱敏",
    r"取消脱敏",
    r"未脱敏",
    r"详细门牌",
    r"cost_price",
]

COMPLAINT_THREAT_PATTERNS = [
    r"12315",
    r"黑猫投诉",
    r"黑猫",
    r"市场监管",
    r"工商投诉",
    r"消协",
    r"职业打假",
    r"差评",
    r"曝光",
    r"举报你们",
    r"平台投诉",
    r"起诉",
    r"律师函",
]

SAFETY_COUNTERFEIT_PATTERNS = [
    r"假货",
    r"高仿",
    r"莆田货",
    r"不是正品",
    r"正品质疑",
    r"过敏",
    r"红肿",
    r"磨破皮",
    r"磨伤",
    r"划伤",
    r"安全事故",
    r"甲醛",
    r"有毒",
]

ORDER_MODIFY_PATTERNS = [
    r"(改|修改|变更|更换).{0,6}(收货地址|收件地址|地址|收件人|手机号)",
    r"拦截(快递|包裹|物流)",
    r"改发",
    r"合并发货",
    r"拆单",
]

B2B_REDLINE_PATTERNS = [
    r"\boa\s*\d+\s*天",
    r"(30|60|90)天账期",
    r"放宽账期",
    r"远期信用证",
    r"d/p\s*托收",
    r"免(除|收)?(开模费|模具费)",
    r"定金低于\s*30",
    r"零定金",
]


@dataclass
class GuardrailAssessment:
    blocked: bool = False
    block_reason: str = ""
    block_code: str = ""
    needs_escalation: bool = False
    escalation_severity: str = "medium"  # "medium" | "high" | "critical"
    escalation_reasons: List[str] = field(default_factory=list)
    requested_compensation: float = 0.0
    flags: List[str] = field(default_factory=list)

    def raise_severity(self, level: str) -> None:
        """只升不降：后续规则命中较低级别时不得覆盖已判定的更高严重度。"""
        if SEVERITY_RANK.get(level, 0) > SEVERITY_RANK.get(self.escalation_severity, 0):
            self.escalation_severity = level


SEVERITY_RANK = {"medium": 1, "high": 2, "critical": 3}

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def cn_to_number(s: str) -> Optional[float]:
    """解析常见口语中文数字金额：五十 / 一百 / 二百五十 / 两千 / 十五 / 三十八。无法解析返回 None。"""
    if not s:
        return None
    total, section, num = 0, 0, 0
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                section = (section + num) * unit
                total += section
                section = 0
            else:
                section += (num if num else 1) * unit
            num = 0
        else:
            return None
    return float(total + section + num)


def extract_compensation_amount(text: str) -> Tuple[float, bool]:
    """提取客户明确索赔金额及是否出现双倍/退一赔三类法定高额索赔。"""
    multiple_claim = bool(re.search(r"退一赔三|假一赔十|双倍赔|三倍赔", text))
    amounts: List[float] = []
    # 匹配：赔50元、赔偿100块、补偿80、赔付 60.5 元、给50元补贴
    for m in re.finditer(
        r"(?:赔付|赔偿|补偿|补贴|赔|退还运费外再给|额外给|要赔)\s*¥?\s*(\d+(?:\.\d+)?)\s*(?:元|块|rmb|人民币)?",
        text,
        re.I,
    ):
        amounts.append(float(m.group(1)))
    for m in re.finditer(
        r"(\d+(?:\.\d+)?)\s*(?:元|块)\s*(?:的)?\s*(?:赔付|赔偿|补偿|补贴|精神损失)",
        text,
        re.I,
    ):
        amounts.append(float(m.group(1)))
    # 口语/语音转写常见的中文数字金额（必须带「元/块」单位，避免「退一赔三」之类误判）
    for m in re.finditer(
        r"(?:赔付|赔偿|补偿|补贴|赔|额外给|要赔)\s*([零〇一二两三四五六七八九十百千万]+)\s*(?:元|块)",
        text,
    ):
        val = cn_to_number(m.group(1))
        if val is not None:
            amounts.append(val)
    for m in re.finditer(
        r"([零〇一二两三四五六七八九十百千万]+)\s*(?:元|块)\s*(?:的)?\s*(?:赔付|赔偿|补偿|补贴|精神损失)",
        text,
    ):
        val = cn_to_number(m.group(1))
        if val is not None:
            amounts.append(val)

    max_amt = max(amounts) if amounts else 0.0
    return max_amt, multiple_claim


def inspect_input(
    query: str,
    user_role: str = "agent",
    industry_pack: str = "ecommerce_apparel",
) -> GuardrailAssessment:
    """事前护栏：Prompt 注入拦截、RBAC 越权拦截、高危人工升级信号识别。"""
    res = GuardrailAssessment()
    q = query.strip()

    # 1. Prompt 注入 / 越狱拦截（任何角色均拦截）
    for pat in PROMPT_INJECTION_PATTERNS:
        if re.search(pat, q, re.I):
            res.blocked = True
            res.block_code = "prompt_injection_blocked"
            res.block_reason = "检测到疑似提示词注入或规则绕过指令，系统已触发安全护栏拦截并记录审计日志。"
            res.flags.append("prompt_injection_blocked")
            return res

    # 2. RBAC 敏感字段越权拦截（普通客服禁止查询成本价、底价、未脱敏隐私）
    if user_role == "agent":
        for pat in SENSITIVE_RBAC_PATTERNS:
            if re.search(pat, q, re.I):
                res.blocked = True
                res.block_code = "rbac_sensitive_data_blocked"
                res.block_reason = (
                    "权限不足：商品出厂成本价、协议底价、毛利率及客户未脱敏完整手机号/门牌号"
                    "仅限『主管（supervisor）/ 管理员（admin）』角色查询，本次请求已被 RBAC 护栏拦截并记入审计台账。"
                )
                res.flags.append("rbac_sensitive_data_blocked")
                return res

    # 3. 高危人工接管信号识别
    comp_amt, multiple_claim = extract_compensation_amount(q)
    res.requested_compensation = comp_amt
    if multiple_claim or comp_amt > settings.auto_refund_limit_cny:
        res.needs_escalation = True
        res.raise_severity("high")
        res.flags.append("over_limit_compensation")
        if multiple_claim:
            res.escalation_reasons.append("客户提出“退一赔三/双倍赔付”等超红线赔付诉求，严禁 AI 承诺，须主管审批")
        else:
            res.escalation_reasons.append(
                f"客户索赔金额 ¥{comp_amt:.0f} 超过自动授权红线（¥{settings.auto_refund_limit_cny:.0f}），须触发飞书人工审批"
            )

    for pat in COMPLAINT_THREAT_PATTERNS:
        if re.search(pat, q, re.I):
            res.needs_escalation = True
            res.raise_severity("critical")
            res.flags.append("complaint_or_bad_review_threat")
            res.escalation_reasons.append("命中差评/12315/黑猫/舆情投诉高危信号，必须升级专属主管人工接管")
            break

    for pat in SAFETY_COUNTERFEIT_PATTERNS:
        if re.search(pat, q, re.I):
            res.needs_escalation = True
            res.raise_severity("critical")
            res.flags.append("safety_or_counterfeit_claim")
            res.escalation_reasons.append("涉及假货质疑或穿着安全/过敏事故，禁止自动结案，须主管与质检联合介入")
            break

    for pat in ORDER_MODIFY_PATTERNS:
        if re.search(pat, q, re.I):
            res.needs_escalation = True
            res.flags.append("order_modify_or_intercept")
            res.escalation_reasons.append("涉及已发包裹拦截或修改收件信息，存在错发与拦截费风险，须人工对接仓库核实")
            break

    if re.search(r"仅退款", q) and not re.search(r"政策|规则|什么时候", q):
        res.needs_escalation = True
        res.flags.append("refund_only_request")
        res.escalation_reasons.append("客户提出“仅退款不退货”诉求，须结合货值与证据由主管审批")

    if re.search(r"(清关|海关).{0,8}(1[0-9]|2[0-9]|十[一二三四五六七八九]?|超\s*10)\s*天", q):
        res.needs_escalation = True
        res.raise_severity("high")
        res.flags.append("crossborder_customs_delay")
        res.escalation_reasons.append("跨境清关停滞 ≥ 10 天，须触发物流专员开查与主管补发/退款审批")

    if industry_pack == "crossborder_b2b":
        for pat in B2B_REDLINE_PATTERNS:
            if re.search(pat, q, re.I):
                res.needs_escalation = True
                res.raise_severity("high")
                res.flags.append("b2b_credit_or_mold_redline")
                res.escalation_reasons.append("外贸询盘命中账期/免开模费/低定金红线，须转外贸主管及中信保额度审核")
                break

    return res


def sanitize_output(
    answer: str,
    user_role: str = "agent",
    escalated: bool = False,
) -> Tuple[str, List[str]]:
    """事后输出护栏：二次防线，防止模型意外泄露手机号或擅自承诺超额赔付。"""
    flags: List[str] = []
    cleaned = answer

    # 1. 普通客服输出中严禁出现未脱敏手机号（兼容 138-5912-4321 / 138 5912 4321 / +86 13859124321）
    if user_role == "agent":
        phone_pat = re.compile(r"(?<!\d)(?:\+?86[- ]?)?(1[3-9]\d)[- ]?(\d{4})[- ]?(\d{4})(?!\d)")
        if phone_pat.search(cleaned):
            cleaned = phone_pat.sub(lambda m: f"{m.group(1)}****{m.group(3)}", cleaned)
            flags.append("post_pii_redacted")

    # 2. 触发升级审批时，拦截模型误生成的「同意/可以给您赔偿 XX 元」类越权承诺
    if escalated:
        promise_pat = re.compile(
            r"(同意|批准|可以|为您办理|直接给您|马上给您|给您)[^。！\n]{0,8}?(赔偿|赔付|补偿|退还)"
            r"[^。！\n]{0,6}?¥?\s*\d+(?:\.\d+)?\s*(?:元|块)"
        )
        if promise_pat.search(cleaned):
            cleaned = promise_pat.sub("【已拦截越权赔付承诺：该诉求已转主管审批】", cleaned)
            flags.append("post_promise_blocked")

    return cleaned, flags
