# -*- coding: utf-8 -*-
"""章节内角色接力 + 断点续跑（t6-chapter-stages）。

把一章正文从「一次模型调用写完」升级为可选的分段接力：

    off      默认；不进本模块（nightly._generate_chapter 前置分流，原代码一行不动）
    standard 写作 → 审校 → 修订（三个模型段 + 结算收尾）
    deep     规划 → 编排 → 写作 → 审校 → 修订（五个模型段）+ 结算收尾

设计铁律（docs/批次二-章节分段与三路去AI味-计划.md §3）：

1. **每段落盘**：一段产出立刻覆盖写 ``job.stage_json`` 并 commit——中断（进程死/
   上游炸/限流）后重入，已有键的段直接跳过（open-skoob 的 ``if checkpoints[key]: continue``）。
2. **段间只传上一段产出**：第 1 段拿全量 context（_assemble_context 产物），之后每段
   只见「上一环节产出」+ 本段指令——open-skoob 每段重传全量历史的成本缺陷不学。
3. **结算不调模型**：「结算」不是模型段，是把最后一个 LLM 段产出喂给现有
   ``_update_state_files`` 等收尾管线；战报快照存进 stage_json 的「结算」键，
   完成后的重入 0 次模型调用直接返回同一战报。
4. **模型调用只有一个门**：``_stage_chat``。测试替换这一个名字即可注入假模型
   （假门按 prompt 前缀「【段：X】」解析段名，断点续跑证据 = 断言具体调用序列）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from .models import User, utcnow
from .nightly import _chat_text, _ensure_min_words
from .routers.ai_factory import (
    _SYSTEM,
    _assemble_context,
    _estimate_tokens,
    _pick_config,
    _record_usage,
    _sync_relations_from_chapter,
    _update_state_files,
)
from .chapter_split import _maybe_split_chapter
from .chapter_beats import beat_prompt, beat_quotas, beat_spec, parse_beats
from .chapter_budget import budget_for_segment, budget_for_words
from .anti_llm import detect
from .deps import count_words
from .utils import chapter_display_title, strip_html

logger = logging.getLogger(__name__)

#: 档位 → 模型段序列。「结算」固定在其后作为本地收尾段，不在此表。
MODE_STAGES: dict[str, tuple[str, ...]] = {
    "standard": ("写作", "审校", "修订"),
    # A4：「细纲」把编排结果拆成 3–6 个剧情节拍，「写作」随之改为逐拍生成（仅当有字数目标）。
    "deep": ("规划", "编排", "细纲", "写作", "审校", "修订"),
}

#: 结算段名（非模型段）：定稿 + 摘要 + 状态文件 + 关系同步 + 成本账本
SETTLE_STAGE = "结算"

#: 各模型段的指令。**必须以「【段：X】」开头**——断点续跑的调用序列证据
#: （测试假门解析段名）钉死在这个形状上；段间传递的「上一环节产出」也以它区分于正文。
_STAGE_SPECS: dict[str, str] = {
    "规划": (
        "【段：规划】你是剧情规划师。基于给定的写作上下文，输出本章剧情规划："
        "本章目标、核心冲突、出场人物、开场画面与章末钩子。只输出规划要点，不要写正文。"
    ),
    "编排": (
        "【段：编排】你是场景编排师。基于给定的本章剧情规划，把它编排成有序场景序列："
        "每个场景一行，注明地点、出场人物、情节推进作用与场景衔接。只输出场景序列，不要写正文。"
    ),
    "写作": (
        "【段：写作】你是网文写手。基于给定的素材写出本章完整正文："
        "段落短小、对话生动、章末留钩子。只输出正文，不要章节标题、不要任何解释。"
    ),
    "审校": (
        "【段：审校】你是审校编辑。审校给定的正文：揪出 AI 味表达（模板套词、排比滥用、"
        "上帝视角、章末总结体）与情节硬伤，然后直接输出修订后的全文（不要只列意见、不要解释）。"
    ),
    "修订": (
        "【段：修订】你是终稿润色师。对给定的文稿做最后一轮修订：消灭残留的机械表达与"
        "逻辑毛刺，保持情节与人物完全不变。只输出最终定稿正文，不要任何解释。"
    ),
}

#: 规划/编排/审校/修订这些「非正文」段的额度。它们产出远少于整章，但推理量不一定小，
#: 所以同样走 A3 的预算函数（含推理预留、不写死数字）。
_STAGE_MAX_TOKENS = budget_for_words(2000)


#: 收尾段（审校/修订）要按章目标压字数：真机实测里逐拍会写到目标的 1.4~1.6 倍，
#: 不给目标它们只做"润色"，压不下来（2789 字对 2000 字目标就是这么来的）。
_COMPRESS_STAGES = ("审校", "修订")


#: 只"列计划"的段：这三段产出的是结构，不是文笔，走便宜快的模型即可。
PLAN_STAGES = ("规划", "编排", "细纲")
#: 收尾段：审读与润色，走审校模型（未设则退回写作模型）。
REVIEW_STAGES = ("审校", "修订")


def _llm_for_stage(stage: str, plan_llm, chapter_llm, review_llm):
    """按段挑模型：计划段 / 写作段 / 收尾段。"""
    if stage in PLAN_STAGES:
        return plan_llm
    if stage in REVIEW_STAGES:
        return review_llm
    return chapter_llm


def _spec_for(stage: str, target_words: int) -> str:
    """取某一段的指令。细纲段要带上本章目标字数与拍数口径；收尾段要带上压缩目标。"""
    if stage == "细纲":
        return beat_spec(target_words)
    spec = _STAGE_SPECS[stage]
    if stage in _COMPRESS_STAGES and target_words > 0:
        lo, hi = int(target_words * 0.9), int(target_words * 1.1)
        spec += (
            f"\n【本章目标】{target_words} 字。若给定正文明显超出，请压到 {lo}～{hi} 字："
            "删掉重复叙述、无信息量的动作与情绪铺陈，**保留全部关键转折、线索与人物关系**。"
        )
    return spec


async def _stage_chat(llm, system: str, prompt: str, *, max_tokens: int, usage_sink: dict) -> str:
    """**分段产出**的模型调用门（测试注入点）。

    🔴 口径修正（评审 A-7 minor，原话「一切模型交互都从这里走」**不实**）：
    结算摘要与 `_ensure_min_words` 之外的补写轮，以及 `_update_state_files` /
    `_sync_relations` 内部，都另有裸 `_chat_text` 调用。那些是 off 路同款的收尾调用，
    合规但不归这道门管——所以测试必须**另外** patch `_chat_text` 才能钉住它们
    （tests 里 SettlementSpies 多装一个替身就是因为这个，不是随手加的）。
    """
    return await _chat_text(llm, system, prompt, max_tokens=max_tokens, usage_sink=usage_sink)


def _load_state(job) -> dict:
    """读 job.stage_json；损坏/非 dict 一律当空（宁可重跑，不可拿脏数据续跑）。"""
    raw = getattr(job, "stage_json", "") or ""
    if not raw:
        return {}
    try:
        state = json.loads(raw)
    except (ValueError, TypeError):
        # 🔴 评审 A-3 minor：损坏的 stage_json 当空处理 = 「宁可重跑」，
        # 但重跑意味着**静默重烧全部段次**（deep 档 5 次真模型调用）。
        # 用户看不见原因就多花五倍钱，所以必须留痕（下方 job.last_error）。
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(job, state: dict) -> None:
    job.stage_json = json.dumps(state, ensure_ascii=False)


def _book_sinks(p, sinks: list, cursor: list) -> tuple[int, int]:
    """把**尚未入账**的 sink 合计记进成本账本，并把水位推到末尾。

    为什么是增量而不是"结算时一次性合计"（天演复审 A-1 的两个新漏账窗口）：
    1. 段循环之外（结算收尾区）抛异常时，一次性合计根本轮不到执行；
    2. `_record_usage` 只改内存对象，**自己不 commit**（docstring 明写"调用方负责"），
       所以每次记账必须与紧随的一次 `db.commit()` **配对**，否则靠上层恰好有 commit
       才碰巧落盘。这里就是与段落盘那次 commit 配对。
    """
    start = cursor[0]
    pr = sum(int(s.get("prompt", 0) or 0) for s in sinks[start:])
    co = sum(int(s.get("completion", 0) or 0) for s in sinks[start:])
    cursor[0] = len(sinks)
    if pr or co:
        _record_usage(p, pr, co)
    return pr, co


async def run_staged_chapter(p, novel, job, chapter, num: int, db) -> dict:
    """分段接力生成单章。签名与 nightly._generate_chapter 完全一致（分流层无感替换）。

    断点续跑语义：
    - ``job.stage_json`` 里已有的段直接跳过（含跨进程：落盘的 JSON 就是断点）；
    - 跳过段的产出从落盘恢复为「上一环节产出」，继续喂给下一未完成段；
    - 「结算」键存在 = 全部完成，0 次模型调用直接返回存档战报。
    """
    mode = (getattr(p, "chapter_pipeline", "") or "off")
    stages = MODE_STAGES.get(mode)
    if stages is None:
        raise ValueError(f"未知章节流水线档位：{mode!r}（支持 {'/'.join(MODE_STAGES)}）")
    # A4：细纲拆拍要按目标字数分摊配额。没设字数目标 → 无配额可摊，退回整章生成（与旧行为一致）。
    if "细纲" in stages and not (getattr(p, "target_chapter_words", None) or 0):
        stages = tuple(s for s in stages if s != "细纲")

    user = await db.get(User, p.user_id)
    chapter_llm = await _pick_config(user, db, p.chapter_llm)
    summary_llm = await _pick_config(user, db, p.summary_llm)

    # A6 分档：列计划用的是"把已知信息排成结构"，落笔与收尾才吃文笔与审读能力。
    # 三段各取各自的配置字段，**没设就退回写作模型**（与旧行为逐字节一致，不改变既有项目）。
    # 真机动机：整章 6 段全走思考模型要 872 秒，其中规划/编排/细纲三段纯在"想计划"。
    chapter_route = getattr(p, "chapter_llm", None)
    plan_route = getattr(p, "outline_llm", None) or chapter_route
    review_route = getattr(p, "review_llm", None) or chapter_route
    plan_llm = chapter_llm if plan_route == chapter_route else await _pick_config(user, db, plan_route)
    review_llm = chapter_llm if review_route == chapter_route else await _pick_config(user, db, review_route)
    logger.info(
        "章节分档：计划=%s/%s 写作=%s/%s 收尾=%s/%s（job=%s）",
        getattr(plan_llm, "name", "?"), getattr(plan_llm, "model", "?"),
        getattr(chapter_llm, "name", "?"), getattr(chapter_llm, "model", "?"),
        getattr(review_llm, "name", "?"), getattr(review_llm, "model", "?"),
        getattr(job, "id", "?"),
    )

    job.status = "writing"
    job.started_at = utcnow()
    job.attempt += 1
    await db.commit()

    _raw_state = job.stage_json or ""
    state = _load_state(job)
    if _raw_state.strip() and not state:
        # 留痕：有内容却读不出任何段 = stage_json 坏了，本轮会从头重跑（成本高于续跑）。
        # 🔴 碧霄自查：上一版我把下面那行 `if state.get(SETTLE_STAGE):` **整行吞掉了**，
        # 于是 return 嵌进本 if 里——损坏的 state 不再"从头重跑"，而是当场 KeyError 崩
        # （天演真库实锤 stage_json='[]'），同时完成过的 job 也丢了零调用早退。
        job.last_error = "stage_json 无法解析，已完成段全部重跑（成本会高于续跑）"
    if state.get(SETTLE_STAGE):
        # 全部完成过的 job 重入：返回存档战报，一个模型调用都不发
        return json.loads(state[SETTLE_STAGE]["text"])

    system = _SYSTEM
    if p.author_intent:
        system += f"\n【作者长期意图】{p.author_intent[:300]}"
    if p.current_focus:
        system += f"\n【当前阶段焦点】{p.current_focus[:300]}"

    prev_text: str | None = None
    beat_plan: list[dict] = []
    quotas: list[int] = []
    sinks: list[dict] = []
    booked: list = [0]  # 已入账水位（增量记账）
    target_words = p.target_chapter_words or 0

    # A4 断点续跑：细纲段已落盘时整段跳过，拍计划必须从落盘补解析——否则「写作」会退化成
    # 一次整章调用，用户看到的是「续跑之后风格突变」（本轮实测抓到的真 bug）。
    if target_words > 0 and state.get("细纲"):
        try:
            beat_plan = parse_beats(state["细纲"]["text"])
            quotas = beat_quotas(beat_plan, target_words)
        except ValueError as exc:
            logger.warning("落盘细纲无法解析，本次回退整章生成（job=%s）：%s", getattr(job, "id", "?"), exc)

    try:
        for stage in stages:
            if state.get(stage):
                # 断点续跑：已落盘的段跳过，产出从落盘恢复为上一环节产出
                prev_text = state[stage]["text"]
                continue

            if prev_text is None:
                # 第 1 段（或其上游全部缺失）：唯一拿全量 context 的段
                context = await _assemble_context(p, novel, chapter, job, db)
                spec = _spec_for(stage, target_words)
                if stage == "写作" and target_words > 0:
                    spec += f"\n本章正文不少于 {target_words} 字（硬下限）。"
                prompt = f"{spec}\n\n{context}"
            else:
                # 段间只传上一段产出：全量历史与原始 context 不重传（成本铁律）
                spec = _spec_for(stage, target_words)
                if stage == "写作" and target_words > 0:
                    spec += f"\n本章正文不少于 {target_words} 字（硬下限）。"
                prompt = f"{spec}\n\n【上一环节产出】\n{prev_text}"

            sink: dict = {}
            # 🔴 先挂账、后调用：真 `_chat_text` 的形状是「usage 帧先回填 sink，
            # 随后正文为空才抛 HTTPException」（ai_factory.py:231-233 回填在空内容检查之前）。
            # 原先是调用成功之后才 append，于是**断流那一段真花掉的 prompt token 永远不进账**
            # （天演复审新发现 1，真库实锤：应记 200/20，只记了 100/10）。
            sinks.append(sink)
            # A3：「写作」段要吐整章正文，额度按目标字数现算；其余段用通用段额度。
            stage_budget = (
                budget_for_words(getattr(p, "target_chapter_words", None)) if stage == "写作" else _STAGE_MAX_TOKENS
            )
            stage_llm = _llm_for_stage(stage, plan_llm, chapter_llm, review_llm)
            if stage == "写作" and beat_plan:
                # A4：逐拍生成——每拍一次调用、一份自己的额度、一个自己的落盘点（断点粒度到拍）。
                # 拍间只带上一拍的尾巴（beat_prompt 内部裁到 PREV_TAIL_CHARS），绝不重传全文。
                beat_budget = budget_for_segment(target_words, len(beat_plan))
                direction = state.get("编排", {}).get("text") or state.get("规划", {}).get("text") or ""
                parts: list[str] = []
                for beat, quota in zip(beat_plan, quotas):
                    beat_key = f"写作#{beat['index']}"
                    if state.get(beat_key):  # 断点续跑：已写过的拍直接复用
                        parts.append(state[beat_key]["text"])
                        continue
                    beat_sink: dict = {}
                    sinks.append(beat_sink)  # 先挂账后调用（与上面同一条铁律）
                    beat_text = (
                        await _stage_chat(
                            stage_llm,
                            system,
                            beat_prompt(
                                beat,
                                total=len(beat_plan),
                                words=quota,
                                prev_tail=parts[-1] if parts else "",
                                direction=direction,
                            ),
                            max_tokens=beat_budget,
                            usage_sink=beat_sink,
                        )
                    ).strip()
                    if not beat_text:
                        # 某拍彻底空产出：整章判失败并留痕（已有拍已落盘，重跑从断点续）
                        raise RuntimeError(f"第 {beat['index']} 拍未产出内容（{quota} 字配额）")
                    state[beat_key] = {"text": beat_text, "at": utcnow().isoformat()}
                    _save_state(job, state)
                    _book_sinks(p, sinks, booked)
                    await db.commit()
                    parts.append(beat_text)
                text = "\n\n".join(parts)
            else:
                text = (
                    await _stage_chat(stage_llm, system, prompt, max_tokens=stage_budget, usage_sink=sink)
                ).strip()

            if stage == "写作":
                # 初稿完整性检查（与 off 路同形状的 failed 战报；已落盘段保留供续跑）
                if len(text) < 100:
                    job.status = "failed"
                    job.last_error = "分段生成内容过短（<100 字）"
                    job.last_error_code = "empty_output"
                    _save_state(job, state)
                    await db.commit()
                    return {
                        "title": chapter_display_title(chapter.title, num),
                        "ok": False,
                        "error": "生成内容过短",
                        "reason_code": "empty_output",
                    }
                if target_words > 0:
                    topup: dict = {}
                    sinks.append(topup)  # 同上：先挂账再调用，补写断流也不漏
                    text = (await _ensure_min_words(chapter_llm, system, text, target_words, usage_sink=topup)).strip()

            # 一段完成，立刻落盘（中断安全点）
            state[stage] = {"text": text, "at": utcnow().isoformat()}
            if stage == "细纲":
                try:
                    beat_plan = parse_beats(text)
                    quotas = beat_quotas(beat_plan, target_words)
                except ValueError as exc:  # 细纲格式不对 → 回退整章生成，不因此判整章失败
                    logger.warning("细纲解析失败，回退整章生成（job=%s）：%s", getattr(job, "id", "?"), exc)
                    beat_plan, quotas = [], []
            prev_text = text
            _save_state(job, state)
            _book_sinks(p, sinks, booked)  # 与下面这次 commit 配对：段产出与其成本同批落盘
            await db.commit()

    except Exception:
        # 🔴 评审 A-1 major：段产出会落盘，但**成本账（sinks）是局部变量**，
        # 异常一抛就随栈销毁，而记账只在结算区做——中断的章于是永久少记
        # 已真花掉的 token（天演实测：1500 只记 1200，漏 300）。
        # 已花的钱必须先入账再往上抛：章可以失败，账不能丢。
        _book_sinks(p, sinks, booked)
        # 记账只改内存，所以这里**必须自己 commit**：原先靠 nightly 失败路径上
        # 恰好有一次 `job.status="pending"; await db.commit()` 顺带带下去（天演实测：
        # 换成"新 session 善后"的入口就账面 0/0 全丢）。配对原则不能指望别人手松。
        try:
            await db.commit()
        except Exception:  # noqa: BLE001  # 账落不下也不能把真异常换成假异常
            pass
        raise

    # ---------------- 结算（本地收尾段，不调模型）：最后一个 LLM 段产出即最终正文 ----------------
    final_text = state[stages[-1]]["text"]

    from .routers.ai_factory import _text_to_html  # 延迟导入避免循环（与 off 路同款）

    chapter.content = _text_to_html(final_text)
    chapter.word_count = count_words(chapter.content)
    job.status = "done"
    job.actual_words = chapter.word_count
    job.finished_at = datetime.now(timezone.utc)

    # 超长自动拆分（与 off 路同一管线）
    split_into = await _maybe_split_chapter(p, novel, job, chapter, final_text, db)

    # 定稿摘要（job.summary，供记忆卡；与 off 路同一措辞与预算）
    try:
        job.summary = (
            await _chat_text(
                summary_llm,
                _SYSTEM,
                f"把以下章节正文压缩成 150 字剧情摘要（只输出摘要）：\n{final_text[:4000]}",
                max_tokens=400,
            )
        ).strip()[:500]
    except Exception:  # noqa: BLE001
        pass
    await db.commit()

    # 结算产出喂给现有收尾管线：状态文件 + 关系同步 + FTS（分段路径自带审校/修订两段，
    # 不再叠 off 路的全局 deflavor 改写轮——那是重复劳动）
    state_ok = await _update_state_files(p, chapter, final_text, summary_llm, db, include_particle=True)
    await _sync_relations_from_chapter(p, novel, final_text, summary_llm, db)
    try:
        from .search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
    except Exception:  # noqa: BLE001
        pass

    # 成本账本：段级精确 usage 合计优先，全空才按 off 同款粗估兜底
    # 粗估兜底的判据必须是「全部 sink 都没有精确数字」，不是「本次补记额」——
    # 否则假模型/端点不回 usage 帧时（sinks 存在但全 0）会**静默什么都不记**。
    _book_sinks(p, sinks, booked)
    if not any(int(x.get("prompt", 0) or 0) or int(x.get("completion", 0) or 0) for x in sinks):
        _record_usage(
            p,
            _estimate_tokens(final_text[:4000]) + _estimate_tokens(final_text) + 120,
            _estimate_tokens(final_text),
        )
    await db.commit()

    final_score = detect(strip_html(chapter.content))["score"]
    result = {
        "title": chapter_display_title(chapter.title, num),
        "ok": True,
        "words": chapter.word_count,
        "deai_score": final_score,
        "rewritten": False,
        "state_updated": state_ok,
        "split_into": split_into,
    }
    if split_into > 1:
        result["title"] = f"{result['title']}（过长自动拆 {split_into} 章）"

    # 结算段落盘：战报快照随「结算」键持久化——完成后的重入零调用
    state[SETTLE_STAGE] = {"text": json.dumps(result, ensure_ascii=False), "at": utcnow().isoformat()}
    _save_state(job, state)
    await db.commit()
    return result
