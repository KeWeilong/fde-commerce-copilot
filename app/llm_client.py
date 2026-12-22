"""多模型路由、重试降级与实时 Token/人民币成本计量引擎。

设计要点（直击福建 FDE 岗 50.7% 成本/ROI 考点）：
- 统一采用 OpenAI 兼容协议（/chat/completions），可热切换 DeepSeek / 通义千问 / 豆包 / Gemini / Claude；
- 快慢模型路由（Fast vs Strong）：简单 FAQ/查单走低价快模型，复杂客诉/多工具协同走强推理模型；
- 内置指数退避重试 + 自动降级备选模型 + 标准化 FAQ 缓存；
- 当未配置 API Key 或 LLM_MODE=mock 时，走严格基于工具返回值与 RAG 片段的确定性合成器，保证 0 成本可完整演示和评测。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import settings


class EmptyCompletionError(RuntimeError):
    """模型返回空内容（视为失败，触发备选模型或确定性兜底）。"""


def estimate_tokens(text: str) -> int:
    """近似估算中英混合 Token 数（中文约 1.2–1.5 字/token，保守按 0.85 token/char 计）。"""
    if not text:
        return 0
    return max(1, int(len(text) * 0.85))


def calculate_cost_cny(route_tier: str, input_tokens: int, output_tokens: int) -> float:
    if route_tier == "strong":
        in_p = settings.strong_input_price_per_m
        out_p = settings.strong_output_price_per_m
    else:
        in_p = settings.fast_input_price_per_m
        out_p = settings.fast_output_price_per_m
    return round((input_tokens * in_p + output_tokens * out_p) / 1_000_000.0, 6)


@dataclass
class LLMResult:
    content: str
    model_used: str
    route_tier: str
    input_tokens: int
    output_tokens: int
    est_cost_cny: float
    cache_hit: bool = False
    fallback_triggered: bool = False


class LLMRouterClient:
    # FAQ 缓存上限（超出后淘汰最早写入的条目），防止长期运行内存无限增长
    MAX_CACHE_ENTRIES = 512

    def __init__(self, force_offline: bool = False) -> None:
        self._cache: Dict[str, Tuple[str, str, int, int]] = {}
        # 强制离线：离线评测等场景即使 .env 为 live 也绝不调用真实模型（防止误烧费用与长时间阻塞）
        self.force_offline = force_offline

    def _cache_put(self, key: str, value: Tuple[str, str, int, int]) -> None:
        if key not in self._cache and len(self._cache) >= self.MAX_CACHE_ENTRIES:
            self._cache.pop(next(iter(self._cache)), None)
        self._cache[key] = value

    def clear_cache(self) -> None:
        self._cache.clear()

    def select_model(self, route_tier: str) -> str:
        if route_tier == "strong":
            return settings.llm_strong_model
        return settings.llm_fast_model

    def _cache_key(self, industry_pack: str, user_role: str, query: str, route_tier: str) -> str:
        norm = f"{industry_pack}|{user_role}|{route_tier}|{query.strip().lower()}"
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        route_tier: str,
        mock_fallback_text: str,
        industry_pack: str = "ecommerce_apparel",
        user_role: str = "agent",
        cacheable_query: Optional[str] = None,
        enable_cache: bool = True,
    ) -> LLMResult:
        model_name = self.select_model(route_tier)

        # 1. 高频标准 FAQ 缓存命中（0 Token、0 成本）
        if enable_cache and cacheable_query:
            ckey = self._cache_key(industry_pack, user_role, cacheable_query, route_tier)
            if ckey in self._cache:
                cached_text, cached_model, _, _ = self._cache[ckey]
                return LLMResult(
                    content=cached_text,
                    model_used=f"{cached_model} (cache)",
                    route_tier=route_tier,
                    input_tokens=0,
                    output_tokens=0,
                    est_cost_cny=0.0,
                    cache_hit=True,
                )

        # 2. 离线演示模式（未配置 API Key 或显式 mock）
        live_ready = (
            not self.force_offline
            and settings.llm_mode.lower() == "live"
            and bool(settings.llm_api_key.strip())
        )
        if not live_ready:
            in_tok = estimate_tokens(system_prompt + user_prompt)
            out_tok = estimate_tokens(mock_fallback_text)
            cost = calculate_cost_cny(route_tier, in_tok, out_tok)
            used_label = f"{model_name} (offline-sim)"
            if enable_cache and cacheable_query:
                ckey = self._cache_key(industry_pack, user_role, cacheable_query, route_tier)
                self._cache_put(ckey, (mock_fallback_text, used_label, in_tok, out_tok))
            return LLMResult(
                content=mock_fallback_text,
                model_used=used_label,
                route_tier=route_tier,
                input_tokens=in_tok,
                output_tokens=out_tok,
                est_cost_cny=cost,
                cache_hit=False,
            )

        # 3. 真实 OpenAI 兼容接口调用（带重试与自动降级）
        models_to_try: List[str] = [model_name]
        if settings.llm_fallback_model and settings.llm_fallback_model != model_name:
            models_to_try.append(settings.llm_fallback_model)

        last_err: Optional[Exception] = None
        for idx, candidate in enumerate(models_to_try):
            fallback_flag = idx > 0
            for attempt in range(settings.llm_max_retries + 1):
                try:
                    content, in_tok, out_tok = self._call_openai_compat(
                        candidate, system_prompt, user_prompt
                    )
                    if not (content or "").strip():
                        raise EmptyCompletionError(f"model {candidate} returned empty content")
                    cost = calculate_cost_cny(route_tier, in_tok, out_tok)
                    if enable_cache and cacheable_query:
                        ckey = self._cache_key(industry_pack, user_role, cacheable_query, route_tier)
                        self._cache_put(ckey, (content, candidate, in_tok, out_tok))
                    return LLMResult(
                        content=content,
                        model_used=candidate,
                        route_tier=route_tier,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        est_cost_cny=cost,
                        cache_hit=False,
                        fallback_triggered=fallback_flag,
                    )
                except httpx.HTTPStatusError as exc:
                    last_err = exc
                    # 400/402/403/404 属明确客户端/余额错误直接快速降级；本地多账号网关的 401 允许重试以触发账号轮换
                    is_local_gw = "127.0.0.1" in settings.llm_base_url or "localhost" in settings.llm_base_url
                    retryable = (429, 500, 502, 503, 504) + ((401,) if is_local_gw else ())
                    if exc.response.status_code not in retryable:
                        break
                    if attempt < settings.llm_max_retries:
                        time.sleep(0.5 * (2**attempt))
                except (httpx.TimeoutException, EmptyCompletionError) as exc:
                    # 超时/空回复：同一模型再试大概率仍然失败，直接切换备选模型，
                    # 避免「超时秒数 × (重试次数+1) × 模型数」导致单次请求卡住数分钟
                    last_err = exc
                    break
                except Exception as exc:
                    last_err = exc
                    if attempt < settings.llm_max_retries:
                        time.sleep(0.5 * (2**attempt))

        # 4. 所有外部 API 失败时优雅降级至本地确定性合成（不让客服界面白屏报错）
        in_tok = estimate_tokens(system_prompt + user_prompt)
        out_tok = estimate_tokens(mock_fallback_text)
        return LLMResult(
            content=f"{mock_fallback_text}\n\n> *(注：外部模型接口暂时不可用 `{type(last_err).__name__}`，系统已自动降级为确定性规则引擎兜底响应)*",
            model_used=f"{model_name} (degraded-fallback)",
            route_tier=route_tier,
            input_tokens=in_tok,
            output_tokens=out_tok,
            est_cost_cny=0.0,
            cache_hit=False,
            fallback_triggered=True,
        )

    def _call_openai_compat(
        self, model: str, system_prompt: str, user_prompt: str
    ) -> Tuple[str, int, int]:
        url = settings.llm_base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {settings.llm_api_key.strip()}",
            "Content-Type": "application/json",
        }
        payload: Dict[str, Any] = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        with httpx.Client(timeout=settings.llm_timeout_seconds) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        choice = (data["choices"][0]["message"].get("content") or "").strip()
        if not choice:
            # 推理模型触发长度上限或仅返回 reasoning 时 content 可能为空，绝不能把空白当作答案发给客服
            raise EmptyCompletionError(f"model {model} returned empty content")
        usage = data.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or estimate_tokens(system_prompt + user_prompt))
        out_tok = int(usage.get("completion_tokens") or estimate_tokens(choice))
        return choice, in_tok, out_tok
