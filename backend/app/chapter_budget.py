# -*- coding: utf-8 -*-
"""按目标字数推算单次生成的 token 额度（A3，2026-11-28）。

## 为什么不能再用写死的数字

FIX-9 把章节生成的 ``max_tokens`` 写死成 16000（推理耗尽时翻倍到 24000 硬顶）。这个数字
与「目标字数」完全无关，于是对会思考的模型结构上就不够：

- OpenAI 官方（reasoning guide）明说：推理 token 同样占额度，**可能在产生任何可见输出之前
  就把上限耗尽**，你付了输入与推理的钱却什么都拿不到；建议**至少预留 25,000 token**。
- 线上实证（2026-11-27，天枢 / MiniMax-M3.1-Flash，真实章节提示词）：模型思考 **80641 字**
  把 24000 撞穿，正文 0 字 → 502「模型返回空内容（流式）」。
- 同一提示词加 ``reasoning_effort="minimal"`` 后思考降到 95 字、正文反而更长（见 A2）。

## 口径

``max_tokens`` 是**天花板，不是目标字数**：字数靠「提示词给目标 + 生成后测量 + 不足续写」
达成（``_ensure_min_words``），额度只负责别把模型掐死。因此：

    额度 = 正文所需 token + 推理预留，再夹到 [官方建议下限, 可配上限]

正文所需按 ``_estimate_tokens`` 同一口径（1.7 字/token）再留 200 token 给标题与标点。
"""

from __future__ import annotations

#: 与 ``routers.ai_factory._estimate_tokens`` 同口径（1.7 字/token），单点定义防两处漂移。
CHARS_PER_TOKEN = 1.7

#: 正文之外的余量：章节标题、标点、我给模型的格式性提示词。
_TEXT_SLACK_TOKENS = 200

#: 推理预留。OpenAI 建议「推理 + 输出至少 25,000」；正文已单算，这里给推理留 2 万。
REASONING_RESERVE_TOKENS = 20000

#: 额度下限＝官方建议线。低于它对推理模型就是结构上不够（线上 502 的成因）。
MIN_BUDGET_TOKENS = 25000

#: 额度上限默认值（可被 Settings.chapter_budget_ceiling 覆盖）。上限只为防失控烧钱，
#: 不是目标——真花多少钱取决于模型实际生成多少。
DEFAULT_CEILING_TOKENS = 64000


def text_tokens_for_words(words: int) -> int:
    """目标字数 → 正文所需 token（不含推理）。"""
    if words <= 0:
        return 0
    return int(words / CHARS_PER_TOKEN) + _TEXT_SLACK_TOKENS


def budget_for_words(
    words: int | None,
    *,
    ceiling: int = DEFAULT_CEILING_TOKENS,
    reserve: int = REASONING_RESERVE_TOKENS,
    floor: int = MIN_BUDGET_TOKENS,
) -> int:
    """按目标字数给一次生成的额度。

    未设目标（None / 0）时按 ``floor`` 给——**绝不返回 0 或 None**：不带 max_tokens 的请求
    会退化成厂商默认值（常见 4096），整章被截断，比报错更难查。
    """
    words = int(words or 0)
    need = text_tokens_for_words(words) + max(0, reserve)
    return max(int(floor), min(need, int(ceiling)))


def budget_for_segment(target_words: int | None, segments: int) -> int:
    """逐段生成：把目标字数均摊到 N 段，返回**每段**的额度。

    ``segments`` 非法（<=0）时按 1 段处理。每段保留下限——单段字数小不代表推理量小，
    推理预留与整章同量级，这正是「按段落拆开反而更稳」的原因。
    """
    total = int(target_words or 0)
    segs = max(1, int(segments or 1))
    if total <= 0:
        return budget_for_words(0)
    per = max(1, total // segs)
    return budget_for_words(per)
