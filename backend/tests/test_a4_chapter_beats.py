# -*- coding: utf-8 -*-
"""A4：细纲拆拍 + 逐拍写作（把「写作」段从一次性整章改成按剧情节拍逐段生成）。

为什么按**剧情节拍**拆而不是按「对话/环境/描写」拆：模型是顺序产出的，按表达类型分会真的
写出「（此处环境描写）」式的机械分割，且每块重传上下文会让对话与描写互相矛盾。一拍是一个
能独立成立的小场面，自带对话与描写，字数配额也好均摊。
"""

import pytest

from app import chapter_beats as cb


# ── 字数配额 ───────────────────────────────────────────────────────────

def test_allocate_words_splits_evenly():
    assert cb.allocate_words(2000, 4) == [500, 500, 500, 500]


def test_allocate_words_puts_remainder_on_last_beat():
    """除不尽时余数进最后一拍，绝不丢字（总和必须精确等于目标）。"""
    quotas = cb.allocate_words(2001, 4)
    assert quotas == [500, 500, 500, 501]
    assert sum(quotas) == 2001


def test_allocate_words_guards_bad_input():
    assert cb.allocate_words(0, 4) == []
    assert cb.allocate_words(2000, 0) == []


# ── 细纲解析 ───────────────────────────────────────────────────────────

_BEATS_JSON = """```json
[
  {"序号": 1, "场景": "候车厅对峙", "地点": "旧车站候车厅", "人物": "林砚、站务员",
   "冲突": "末班车取消", "情绪": "焦躁转失望", "钩子": "广播念出一个不该存在的站名", "字数": 500},
  {"序号": 2, "场景": "月台", "地点": "二号月台", "人物": "林砚", "冲突": "发现站牌是旧的",
   "情绪": "疑惧", "钩子": "远处轨道上亮起一盏灯", "字数": 500}
]
```"""


def test_parse_beats_strips_fence_and_normalizes():
    beats = cb.parse_beats(_BEATS_JSON)
    assert len(beats) == 2
    first = beats[0]
    assert first["index"] == 1 and first["scene"] == "候车厅对峙"
    assert first["place"] == "旧车站候车厅" and first["people"] == "林砚、站务员"
    assert first["conflict"] == "末班车取消" and first["hook"].startswith("广播")


def test_parse_beats_accepts_english_keys_and_missing_fields():
    """模型不保证用中文键、也不保证字段齐全——缺的补空串，别抛异常。"""
    beats = cb.parse_beats('[{"scene": "开场", "conflict": "追兵"}, {"scene": "逃脱"}]')
    assert [b["scene"] for b in beats] == ["开场", "逃脱"]
    assert beats[1]["place"] == "" and beats[1]["mood"] == ""


def test_parse_beats_rejects_single_beat():
    """只有一拍就不是「拆」，交给整章生成；解析层直接拒绝，调用方据此回退。"""
    with pytest.raises(ValueError):
        cb.parse_beats('[{"场景": "唯一的拍"}]')


def test_parse_beats_caps_too_many_beats():
    """拍太多会让每拍过短（注水感），上限截断而不是报错。"""
    many = "[" + ",".join(f'{{"场景": "拍{i}"}}' for i in range(12)) + "]"
    beats = cb.parse_beats(many)
    assert len(beats) == cb.MAX_BEATS
    assert beats[0]["scene"] == "拍0"


# ── 每拍提示词 ─────────────────────────────────────────────────────────

def _beat(**kw):
    base = {"index": 2, "scene": "月台", "place": "二号月台", "people": "林砚", "conflict": "站牌是旧的",
            "mood": "疑惧", "hook": "轨道上亮起一盏灯"}
    base.update(kw)
    return base


def test_beat_prompt_keeps_single_stage_prefix_and_carries_quota():
    prompt = cb.beat_prompt(_beat(), total=4, words=500)
    assert prompt.startswith("【段：写作】"), "整条链路靠这个前缀识别段名，且只能出现一次"
    assert prompt.count("【段：") == 1
    assert "第 2/4 拍" in prompt
    # 上限从 1.5 收到 1.2：真机实测 1.5 倍上限时模型仍写到 2 倍，压缩负担全落到收尾段
    assert "不少于 400 字" in prompt and "不超过 600 字" in prompt
    assert "写到目标字数就收尾" in prompt
    assert "二号月台" in prompt and "轨道上亮起一盏灯" in prompt


def test_beat_prompt_forbids_reopening_and_closing_boilerplate():
    """每拍若都写开场铺垫/章末升华，拼起来就是四份套话——必须在提示词里禁掉。"""
    prompt = cb.beat_prompt(_beat(), total=4, words=500)
    assert "不要写章节开场" in prompt
    assert "不要写章末总结" in prompt
    assert "不要编号" in prompt


def test_beat_prompt_includes_previous_tail_and_truncates_it():
    tail = "前" * 900
    prompt = cb.beat_prompt(_beat(), total=4, words=500, prev_tail=tail)
    assert "【上一拍结尾】" in prompt
    body = prompt.split("【上一拍结尾】", 1)[1]
    assert body.count("前") == cb.PREV_TAIL_CHARS, "上一拍只带固定长度的尾巴，不重传全文"


def test_beat_prompt_direction_is_optional_and_clipped():
    p_no = cb.beat_prompt(_beat(), total=4, words=500)
    assert "【本章走向】" not in p_no
    p_dir = cb.beat_prompt(_beat(), total=4, words=500, direction="走" * 900)
    assert "【本章走向】" in p_dir
    # 只量「本章走向」那一段：人物名里也有汉字，全局 count 会把它们算进来（本轮实测 401 vs 400）
    segment = p_dir.split("【本章走向】", 1)[1].splitlines()[0]
    assert len(segment) == cb.DIRECTION_CHARS, "整章走向必须裁到固定长度，不能整段重传"
    assert segment.count("走") == cb.DIRECTION_CHARS


# ── 配额来源：细纲自己给了就照它写 ──────────────────────────────────────

def test_beat_quotas_prefer_the_outline_own_numbers():
    """细纲给了字数就照它写：最后一拍多给是规划的有意收束，不能被均摊抹平。"""
    beats = [{"index": 1, "words": 500}, {"index": 2, "words": 500}, {"index": 3, "words": 1000}]
    assert cb.beat_quotas(beats, 2000) == [500, 500, 1000]


def test_beat_quotas_fall_back_to_even_split_when_outline_omits_words():
    beats = [{"index": 1, "words": 0}, {"index": 2}, {"index": 3, "words": 0}]
    assert cb.beat_quotas(beats, 2001) == [667, 667, 667]


def test_beat_quotas_treats_partial_numbers_as_missing():
    """只有部分拍给了字数 → 全按均摊，避免出现「一拍 500、一拍 20」的畸形分配。"""
    beats = [{"index": 1, "words": 500}, {"index": 2, "words": 0}]
    assert cb.beat_quotas(beats, 1000) == [500, 500]


# ── 配额必须锚定章目标（真机实测教训：细纲给 6×1000 去写 2000 字的章）──────

def test_beat_quotas_scale_down_when_outline_overshoots():
    """细纲 6 拍各 1000 字 = 6000，去写 2000 字的章 → 整体缩放到目标。"""
    beats = [{"index": i, "words": 1000} for i in range(1, 7)]
    got = cb.beat_quotas(beats, 2000)
    assert sum(got) == 2000, f"配额总和必须等于章目标，实得 {sum(got)}：{got}"
    assert all(200 <= w <= 500 for w in got), f"每拍该在 333 上下，实得 {got}"


def test_beat_quotas_scale_up_when_outline_undershoots():
    """细纲 3 拍各 100 字 = 300，去写 2000 字的章 → 整体放大到目标。"""
    beats = [{"index": i, "words": 100} for i in range(1, 4)]
    got = cb.beat_quotas(beats, 2000)
    assert sum(got) == 2000, got


def test_beat_quotas_keep_outline_numbers_inside_tolerance():
    """细纲自己算得差不离（±20% 内）就别改它：那是规划的收束意图。"""
    beats = [{"index": 1, "words": 600}, {"index": 2, "words": 600}, {"index": 3, "words": 600}]
    assert cb.beat_quotas(beats, 2000) == [600, 600, 600]


def test_beat_quotas_never_go_below_the_single_scene_floor():
    """缩放到 8 拍时每拍只有 250 字，仍要给够一个场面的最低量。"""
    beats = [{"index": i, "words": 4000} for i in range(1, 9)]
    got = cb.beat_quotas(beats, 2000)
    assert all(w >= cb.MIN_BEAT_WORDS for w in got), got


def test_beat_spec_states_chapter_target_and_beat_count():
    """细纲指令必须把「这一章多少字、拆几拍」写进去，否则模型按自己想象给字数。"""
    spec = cb.beat_spec(2000)
    assert spec.startswith("【段：细纲】"), "段名前缀不能丢"
    assert "本章目标" in spec and "2000" in spec
    assert "3 拍" in spec, f"2000 字该建议 3 拍，实得：{[l for l in spec.splitlines() if '本章目标' in l]}"
    assert "不要超写" in spec


def test_beat_spec_without_target_has_no_quota_clause():
    """没有字数目标就不提目标（此时也不会走逐拍）。"""
    spec = cb.beat_spec(0)
    assert spec.startswith("【段：细纲】")
    assert "【本章目标】" not in spec, "没有目标就不该出现目标区块"
    assert "不要超写" not in spec


# ── 便宜计划模型的"丢首括号"必须接住（真机 deepseek-v4.1-flash 实测形状）──

def test_parse_beats_repairs_array_missing_the_opening_bracket():
    """模型输出 `{...},\n{...}]`（开头 [ 丢了，结尾还在）——真机形状，必须解析成功。

    按原逻辑 find("[")==-1 会判"不是 JSON 数组"，整条逐拍路径静默退回整章生成，
    而模型其实每一拍都写对了。
    """
    text = (
        '{\n  "序号": 1, "场景": "第一拍", "地点": "旧库", "人物": "甲", "冲突": "小",'
        ' "情绪": "紧", "钩子": "接", "字数": 667\n  },\n'
        '  {\n  "序号": 2, "场景": "第二拍", "地点": "试验台", "人物": "乙", "冲突": "中",'
        ' "情绪": "缓", "钩子": "转", "字数": 666\n  }\n]'
    )
    beats = cb.parse_beats(text)
    assert [b["index"] for b in beats] == [1, 2]
    assert [b["words"] for b in beats] == [667, 666]


def test_parse_beats_still_rejects_genuine_garbage():
    """修复不许把真正的垃圾也当数组收下（否则等于把"解析失败"这条护栏拆了）。

    断言**具体错误文案**而不是笼统的 ValueError：单对象若被宽松修复包成数组，会改报
    「至少需要 2 拍」——那是另一条护栏，掩盖不了"这里本该判不是数组"。
    """
    for bad in ("我看不出该怎么拆。", ""):
        with pytest.raises(ValueError, match="不是 JSON 数组"):
            cb.parse_beats(bad)
    with pytest.raises(ValueError, match="不是 JSON 数组"):
        cb.parse_beats('{"序号": 1, "场景": "单个对象", "字数": 2000}')
