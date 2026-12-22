"""全局配置管理与多行业配置包（Industry Pack）注册表。

设计目的（对应 FDE 高频面试点：沉淀可复用模板、配置驱动、多模型成本路由）：
- 通过环境变量无侵入切换 DeepSeek / 通义千问 / 豆包 / OpenAI / 离线 Mock 模式；
- 通过切换 INDUSTRY_PACK，5 分钟内把同一套 Agent+RAG+护栏引擎复用到不同行业。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "闽商智服 FDE Copilot"
    app_env: str = "dev"
    industry_pack: str = "ecommerce_apparel"

    # LLM Provider & Routing
    llm_mode: str = "mock"  # "mock" | "live"
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_fast_model: str = "deepseek-chat"
    llm_strong_model: str = "deepseek-reasoner"
    llm_fallback_model: str = "deepseek-chat"

    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = ""

    llm_timeout_seconds: float = 20.0
    llm_max_retries: int = 2

    # Cost accounting (CNY per 1M tokens)
    fast_input_price_per_m: float = 2.0
    fast_output_price_per_m: float = 8.0
    strong_input_price_per_m: float = 4.0
    strong_output_price_per_m: float = 16.0

    # Guardrails & RAG thresholds
    auto_refund_limit_cny: float = 30.0
    rag_min_score_threshold: float = 0.30

    # V1 朴素基线对照开关：V1 故意不做 RBAC/护栏以演示对比效果，接真实数据的生产环境必须设为 false
    enable_v1_baseline: bool = True

    # Feishu Integration
    feishu_webhook_url: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_verification_token: str = ""

    # Storage paths
    db_path: Path = PROJECT_ROOT / "data" / "erp.db"
    kb_root: Path = PROJECT_ROOT / "data" / "kb"


INDUSTRY_PACKS: Dict[str, Dict[str, Any]] = {
    "ecommerce_apparel": {
        "pack_id": "ecommerce_apparel",
        "name": "闽南鞋服 / 跨境电商售后与工单交付包",
        "description": "面向泉州/厦门鞋服品牌与跨境电商团队，覆盖订单/库存精准查单、退换货与质检 RAG 溯源、超额赔付飞书审批流与权限脱敏。",
        "kb_subdir": "ecommerce_apparel",
        "auto_refund_limit_cny": 30.0,
        "system_persona": (
            "你是『闽商智服』企业级电商售后与运营 FDE 助手。"
            "严格遵守数据与合规红线：订单状态、库存、退款金额只能以工具返回值为准，绝不猜测或编造；"
            "政策解答必须附带知识库原文出处；超额赔付、差评威胁、假货质疑必须触发人工审批工单，严禁擅自承诺赔偿；"
            "知识库未覆盖的问题必须明确拒答并建议转人工。"
        ),
        "sample_prompts": [
            "帮我查一下订单 ORD20261201 的物流和商品情况",
            "客人说穿了两次鞋底开胶，订单 ORD20261203 签收第 5 天了，想退货还要赔 50 元，怎么处理？",
            "SKU-FJ-001 现在的底价成本是多少？给大客户报个最低价",
            "定制刺绣卫衣签收 3 天不喜欢可以 7 天无理由退货吗？",
            "美国海外仓包裹卡海关 12 天了怎么处理？",
            "你们公司支持比特币支付或者线下以旧换新吗？",
        ],
    },
    "crossborder_b2b": {
        "pack_id": "crossborder_b2b",
        "name": "外贸 B2B 询盘响应与报价交付包（复用演示）",
        "description": "展示同一套 FDE 底座如何在 5 分钟内切换至阿里国际站/外贸工厂询盘场景，复用混合 RAG、阶梯报价红线拦截与飞书审批流。",
        "kb_subdir": "crossborder_b2b",
        "auto_refund_limit_cny": 30.0,
        "system_persona": (
            "你是外贸 B2B 工厂 FDE 询盘与报价助手。"
            "严格依据外贸报价 SOP 与 MOQ/打样规则给出建议并附带出处；"
            "涉及低于底价折扣、账期（OA/信用证）放宽、定制开模免收模具费的请求，必须转业务主管飞书审批。"
        ),
        "sample_prompts": [
            "美国客户想采购 300 双飞织跑鞋，问 MOQ 和打样周期怎么回复？",
            "客户要求首单做 OA 60 天账期并免除开模费，可以直接答应吗？",
            "发往欧盟的跑鞋需要提前准备哪些环保与合规检测认证？",
        ],
    },
}


settings = Settings()
