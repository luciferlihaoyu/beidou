# -*- coding: utf-8 -*-
"""A3：token 额度按目标字数推算（取代写死的 16000/24000）。"""

import pytest

from app import chapter_budget as cb
from app.config import Settings


def test_floor_is_the_official_recommendation_line():
    """2000 字章节：正文只需 ~1400 token，但额度必须给到官方建议线，否则推理一冲就空。"""
    assert cb.budget_for_words(2000) == 25000
    assert cb.text_tokens_for_words(2000) == int(2000 / 1.7) + 200


def test_unset_target_still_gets_a_usable_budget():
    """未设字数目标时也必须给额度：不带 max_tokens 会退化成厂商默认（常见 4096）而截断。"""
    assert cb.budget_for_words(None) == 25000
    assert cb.budget_for_words(0) == 25000


def test_grows_with_target_words():
    """字数越大额度越大，且严格按「正文 + 推理预留」算。"""
    assert cb.budget_for_words(10000) == cb.text_tokens_for_words(10000) + cb.REASONING_RESERVE_TOKENS
    assert cb.budget_for_words(10000) > cb.budget_for_words(2000)


def test_ceiling_caps_runaway_budget():
    """上限只是防失控烧钱：超大字数撞上限，不会无节制放大。"""
    assert cb.budget_for_words(300000) == cb.DEFAULT_CEILING_TOKENS
    assert cb.budget_for_words(300000, ceiling=32000) == 32000


def test_never_returns_zero_or_below_floor():
    """不变量：任何输入都有 ≥ 下限的额度（0 会被当成「不带预算」）。"""
    for words in (None, 0, 1, 50, 2000, 10**9):
        assert cb.budget_for_words(words) >= cb.MIN_BUDGET_TOKENS


def test_segment_budget_splits_words_but_keeps_reasoning_reserve():
    """逐段生成：字数均摊到每段，但推理预留不摊薄（每段都可能思考很久）。"""
    per = cb.budget_for_segment(2000, 4)          # 每段 500 字
    assert per == 25000, "小段落也要有推理余量，否则逐段反而更容易空"
    big = cb.budget_for_segment(100000, 4)        # 每段 25000 字
    assert big == cb.text_tokens_for_words(25000) + cb.REASONING_RESERVE_TOKENS


def test_segment_count_guard():
    """段数非法（0/负数）按 1 段算，不抛异常、不除零。"""
    assert cb.budget_for_segment(2000, 0) == cb.budget_for_words(2000)
    assert cb.budget_for_segment(2000, -3) == cb.budget_for_words(2000)


def test_settings_expose_both_knobs():
    """两个旋钮要真的在 Settings 上，否则环境变量改了不生效。"""
    s = Settings()
    assert s.chapter_budget_ceiling == 64000
    assert s.chapter_reasoning_reserve == 20000
