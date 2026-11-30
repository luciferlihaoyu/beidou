# -*- coding: utf-8 -*-
"""细纲拆拍 + 逐拍写作（A4，2026-11-28）。

## 为什么值得拆

「让模型一口气想完整章、再写 2000 字」对会思考的模型是无底洞：思考量与目标字数无关，
额度再大也能被吃光（线上 502 实证：思考 8 万字、正文 0 字）。商业平台的做法是先出细纲
（场景节拍卡），再**按拍逐段生成**——每拍都是独立小场面，字数可均摊、偏差可逐拍检查。

## 为什么按「剧情节拍」拆，而不是按「对话/环境/描写」拆

模型是**顺序产出**的。按表达类型分会真的写出「（此处描写环境）」式的机械分割；而且每块都要
重传上下文，于是对话里人物在门口、描写里又下起雨——前后矛盾。一拍是「地点 + 人物 + 冲突 +
情绪 + 钩子」的完整小场面，自带对话与描写，接上去才自然。

本模块只做三件纯函数的事，便于单测与变异实验：
``allocate_words`` / ``parse_beats`` / ``beat_prompt``。模型调用留在 chapter_stages。
"""

from __future__ import annotations

import json
import re

#: 一拍不少于/不多于配额的倍率（下硬上限防注水、防某拍写成小半章）。
LOW_RATIO = 0.8
HIGH_RATIO = 1.2

#: 拍数上限：再多每拍就短到写不出场面了（截断而不报错，模型给多了也能用）。
MAX_BEATS = 8

#: 拍数下限：只有一拍等于没拆，交给整章生成。
MIN_BEATS = 2

#: 上一拍只带这么多字的尾巴用于衔接——绝不重传全文（与段间传递的成本铁律一致）。
PREV_TAIL_CHARS = 300

#: 本章走向只带这么多字（防止把整章规划再塞一遍）。
DIRECTION_CHARS = 400

#: 细纲段要模型吐的 JSON 契约（字段缺失也能容忍，见 parse_beats）。
def beat_spec(target_words: int) -> str:
    """细纲段指令：把「这一章多少字」「拆几拍」直接写进提示词。

    实测教训（2026-11-29）：不写清目标，模型会按自己的想象给每拍 1000 字，
    6 拍就是 6000 字——计划一旦脱离章目标，后面只能靠压缩和拆章补偿。
    """
    if target_words and target_words > 0:
        beats = max(MIN_BEATS, min(MAX_BEATS, round(target_words / 600)))
        each = f"每拍约 {round(target_words / beats)} 字"
        quota = (
            f"\n【本章目标】本章正文共 {target_words} 字，请拆成 {beats} 拍左右，{each}；"
            f"各拍「字数」之和必须等于 {target_words}（允许 ±20%），**不要超写**——"
            f"超出的字数不会变成更多内容，只会被压掉或把一章拆成几章。"
        )
    else:
        quota = ""
    return BEAT_SPEC_BASE + quota


BEAT_SPEC_BASE = (
    "【段：细纲】你是章节细纲师。把给定的本章规划与场景序列，拆成 3–6 个**剧情节拍**"
    "（一拍是一个能独立成立的小场面，自带对话与描写）。"
    "只输出 JSON 数组，每个元素字段："
    '{"序号":1,"场景":"一句话概括","地点":"","人物":"","冲突":"","情绪":"","钩子":"","字数":500}。'
    "要求：①拍与拍按时间顺序推进，前一拍的「钩子」就是后一拍的起点；"
    "②不要按「对话部分/环境描写」这类表达类型拆，每拍都应是完整场面；"
    "③各拍字数之和约等于本章目标字数；④不要输出 JSON 以外的任何文字。"
)

_ALIASES: dict[str, tuple[str, ...]] = {
    "scene": ("场景", "场景标题", "标题", "scene", "title", "name"),
    "place": ("地点", "place", "location"),
    "people": ("人物", "出场人物", "角色", "people", "characters", "cast"),
    "conflict": ("冲突", "本拍冲突", "情节", "conflict", "turn", "goal"),
    "mood": ("情绪", "情绪基调", "mood", "emotion", "tone"),
    "hook": ("钩子", "结尾钩子", "hook", "hook_line", "cliffhanger"),
    "words": ("字数", "目标字数", "words", "target", "target_words"),
}


def allocate_words(total_words: int, beats: int) -> list[int]:
    """把整章目标字数均摊到各拍；余数进最后一拍，保证总和精确等于目标。"""
    total = int(total_words or 0)
    n = int(beats or 0)
    if total <= 0 or n <= 0:
        return []
    base, rem = divmod(total, n)
    quotas = [base] * n
    quotas[-1] += rem
    return quotas


#: 细纲自报字数与章目标的容忍带：落在这之间就照细纲写（保留规划的收束意图），
#: 出了带就按比例缩放——**细纲只是计划，章目标才是契约**。
QUOTA_LOW_RATIO = 0.8
QUOTA_HIGH_RATIO = 1.25
#: 单拍低于这个字数就写不出一个完整场面（人物说不完一句话），缩放时保底。
MIN_BEAT_WORDS = 200


def beat_quotas(beats: list[dict], target_words: int) -> list[int]:
    """每拍的字数配额，**总和锚定章目标**。

    细纲自报的字数在容忍带内就照它写（最后一拍多给是有意的收束）；
    出了带就整体按比例缩放，因为真正要兑现的是「这一章 N 字」——
    实测（2026-11-29 真机）：细纲给 6 拍 × 1000 字 = 6000 字去写 2000 字的章，
    逐拍照写得出 8589 字，再靠审校压回 2031 字并触发「过长自动拆 4 章」，
    白烧 4 倍 token、还把那章的意图搞成了四章。配额不锚定，后面全是补偿动作。
    """
    words = [int(b.get("words") or 0) for b in beats]
    if not words or not all(w > 0 for w in words):
        return allocate_words(target_words, len(beats))
    planned = sum(words)
    if target_words <= 0 or planned <= 0:
        return words
    ratio = planned / target_words
    if QUOTA_LOW_RATIO <= ratio <= QUOTA_HIGH_RATIO:
        return words
    scaled = [max(MIN_BEAT_WORDS, round(w * target_words / planned)) for w in words]
    # 取整后把差额并到最长的一拍，避免出现总和 1998/2002 这种残差
    diff = target_words - sum(scaled)
    if diff:
        i = scaled.index(max(scaled))
        scaled[i] = max(MIN_BEAT_WORDS, scaled[i] + diff)
    return scaled


def _extract_json_array(text: str):
    """从模型输出里抠出 JSON 数组（容忍 ```json 围栏、前后废话、以及丢括号）。

    真机（2026-11-29，deepseek-v4.1-flash 充当计划模型）：它把数组写成
    ``{...},\n{...},\n{...}]``——**开头那个 ``[`` 丢了**，结尾还在。按原逻辑
    ``find("[") == -1`` 直接判"不是 JSON 数组"，整条逐拍路径静默退回整章生成，
    而模型其实把每一拍都写对了。便宜模型这种"丢首括号"很常见，必须接住。
    """
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    start, end = t.find("["), t.rfind("]")
    if start != -1 and end > start:
        try:
            return json.loads(t[start : end + 1])
        except json.JSONDecodeError:
            pass
    # 丢开括号的修复：首字符是 { 且至少有两个对象，就人为补成数组再试。
    body = t
    if "}" in body:
        body = body[: body.rfind("}") + 1]
    if body.lstrip().startswith("{") and "},{" in body.replace(" ", "").replace("\n", ""):
        try:
            return json.loads("[" + body.lstrip().lstrip(",") + "]")
        except json.JSONDecodeError:
            return None
    return None


def _pick(raw: dict, key: str) -> str:
    for alias in _ALIASES[key]:
        if alias in raw and raw[alias] not in (None, ""):
            return str(raw[alias]).strip()
    return ""


def parse_beats(text: str) -> list[dict]:
    """解析细纲 JSON 为规范化拍列表。

    - 字段名中英文皆可，缺的补空串（模型不保证字段齐全，别因此整章失败）；
    - 拍数 < ``MIN_BEATS`` 抛 ``ValueError``——调用方据此回退成整章生成；
    - 拍数 > ``MAX_BEATS`` 截断（多给的丢弃，不报错）。
    """
    data = _extract_json_array(text)
    if not isinstance(data, list):
        raise ValueError("细纲不是 JSON 数组")
    beats: list[dict] = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict):
            continue
        beat = {
            "index": len(beats) + 1,
            "scene": _pick(item, "scene"),
            "place": _pick(item, "place"),
            "people": _pick(item, "people"),
            "conflict": _pick(item, "conflict"),
            "mood": _pick(item, "mood"),
            "hook": _pick(item, "hook"),
        }
        words = _pick(item, "words")
        beat["words"] = int(re.sub(r"[^0-9]", "", words) or 0)
        beats.append(beat)
    if len(beats) < MIN_BEATS:
        raise ValueError(f"细纲只给了 {len(beats)} 拍（至少要 {MIN_BEATS} 拍）")
    return beats[:MAX_BEATS]


def beat_prompt(
    beat: dict,
    *,
    total: int,
    words: int,
    prev_tail: str = "",
    direction: str = "",
) -> str:
    """生成「只写这一拍」的提示词。

    段名前缀固定为 ``【段：写作】``（整条链路的假门与断点续跑都按它识别段名，只能出现一次）。
    """
    lo = int(words * LOW_RATIO)
    hi = int(words * HIGH_RATIO)
    lines = [
        "【段：写作】",
        f"【第 {beat.get('index', 1)}/{total} 拍】只写这一拍：不要写章节开场，不要写章末总结，"
        "不要提前写下一拍的内容。",
        f"场景：{beat.get('scene', '')}",
        f"地点：{beat.get('place', '')}",
        f"出场人物：{beat.get('people', '')}",
        f"本拍冲突：{beat.get('conflict', '')}",
        f"情绪基调：{beat.get('mood', '')}",
        f"本拍结尾钩子：{beat.get('hook', '')}",
        f"本拍字数：不少于 {lo} 字、不超过 {hi} 字（目标 {words} 字）。"
        f"写到目标字数就收尾：宁可留白，不要灌水；超出的字数不会换来更多情节，只会被压掉。",
    ]
    if direction:
        lines.append(f"【本章走向】{direction[:DIRECTION_CHARS]}")
    if prev_tail:
        lines.append("【上一拍结尾】")
        lines.append(prev_tail[-PREV_TAIL_CHARS:])
        lines.append("【衔接要求】接着上一拍结尾往下写，不要重复上一拍已发生的内容。")
    lines.append("直接输出本拍正文（纯文本，段落之间空一行）：不要编号，不要小标题，不要任何解释。")
    return "\n".join(lines)
