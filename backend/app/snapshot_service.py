"""章节快照/存稿点服务：节流 + hash 去重 + 防呆回滚 + diff。

设计要点：
- 同 hash 不重复：同一章节同内容已有快照时直接返回已有，避免无意义膨胀
- auto 触发节流：同章节距最近 auto 快照 < `AUTO_SNAPSHOT_INTERVAL` 秒则跳过；
  思源默认 10 分钟，作者连续敲字也不至于把表撑爆
- pre_rollback 必存：回滚流程不经过节流/去重，保证当前内容一定有迹可循
- auto 封顶清理（批次六 c1）：每章 auto 快照最多 `MAX_AUTO_SNAPSHOTS` 条，
  超限删最旧的 auto；manual / pre_rollback / ai_rewrite 永不自动清理
"""

import difflib
import hashlib
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Chapter, ChapterSnapshot, utcnow
from .utils import strip_html

# auto 触发的默认节流间隔（秒）。调小会更频繁、调大会更稀疏
AUTO_SNAPSHOT_INTERVAL = 600

# 每章 auto 快照封顶条数（批次六 c1）。超限删最旧 auto；
# manual / pre_rollback / ai_rewrite 不在清理范围（用户存稿点与保险档案）
MAX_AUTO_SNAPSHOTS = 50


def _as_utc(dt: datetime) -> datetime:
    """SQLite 不存时区，从 DB 读出的 datetime 是 naive。比较前补 UTC 标记避免与
    aware datetime 直接比较时抛 TypeError（生产 bug：在已有 auto 快照的章节上
    触发第二次 auto 会把章节保存整个打挂）。"""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _content_hash(content: str) -> str:
    """基于章节 HTML 计算 sha256 摘要（hex）。"""
    return hashlib.sha256(content.encode()).hexdigest()


async def create_snapshot(
    db: AsyncSession,
    chapter: Chapter,
    trigger: str,
    label: str = "",
    *,
    interval_seconds: int = AUTO_SNAPSHOT_INTERVAL,
) -> ChapterSnapshot | None:
    """根据 chapter 当前内容创建快照。

    去重与节流策略：
    1. 任何 trigger 都会先查同 chapter+content_hash 是否已存在 → 命中则直接返回已有
    2. 仅 trigger=="auto" 时再做时间窗节流：距最近 auto 快照 < interval_seconds → 返回 None
    3. 上述都通过才 INSERT 并 commit，返回新对象

    返回 None 表示"此次无操作"（节流命中），由调用方自行处理；
    返回已有对象表示"已存在等价快照，跳过新建"。
    """
    content = chapter.content or ""
    content_hash = _content_hash(content)
    content_text = strip_html(content)
    word_count = chapter.word_count

    # 1) 同 hash 去重（同章节内同内容已存过）
    existing = await db.execute(
        select(ChapterSnapshot).where(
            ChapterSnapshot.chapter_id == chapter.id,
            ChapterSnapshot.content_hash == content_hash,
        )
    )
    hit = existing.scalars().first()
    if hit is not None:
        return hit

    # 2) auto 触发节流：同章节最近一次 auto 快照
    if trigger == "auto" and interval_seconds > 0:
        recent = await db.execute(
            select(ChapterSnapshot)
            .where(ChapterSnapshot.chapter_id == chapter.id, ChapterSnapshot.trigger == "auto")
            .order_by(ChapterSnapshot.created_at.desc())
            .limit(1)
        )
        last_auto = recent.scalars().first()
        if last_auto is not None:
            threshold = _as_utc(last_auto.created_at) + timedelta(seconds=interval_seconds)
            if utcnow() < threshold:
                return None

    snap = ChapterSnapshot(
        chapter_id=chapter.id,
        content=content,
        content_text=content_text,
        word_count=word_count,
        content_hash=content_hash,
        label=label or "",
        trigger=trigger,
    )
    db.add(snap)
    await db.commit()
    await db.refresh(snap)
    # 批次六 c1：auto 插入后做封顶清理。只在新快照真正落库时触发——
    # 节流命中（返回 None）与去重命中（返回已有）都不动存量。
    # 清理失败只记日志，绝不影响本次快照创建（调用方 PUT 已把整段包在 try 里）。
    if trigger == "auto":
        try:
            await prune_auto_snapshots(db, chapter.id)
        except Exception:  # noqa: BLE001
            # 清理失败时 session 可能已处于失败事务态：先 rollback，避免把后续
            # 请求内查询一起拖挂（快照本体已在上方 commit，不受影响）。
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            logging.getLogger(__name__).warning(
                "auto 快照封顶清理失败（chapter_id=%s）", chapter.id, exc_info=True
            )
    return snap


async def prune_auto_snapshots(
    db: AsyncSession,
    chapter_id: int,
    cap: int = MAX_AUTO_SNAPSHOTS,
) -> int:
    """每章 auto 快照封顶：超出 cap 的**最旧** auto 快照删除。

    清理范围**只有** trigger=="auto"——manual（用户存稿点）、
    pre_rollback（回滚保险，保证"永远可以再回"）、ai_rewrite（改写前备份）
    永不自动清理。排序键 (created_at desc, id desc)：created_at 相同时按 id
    定序（id 单调递增=插入序），保证删除对象确定。
    返回删除条数（无超限返回 0）。
    """
    rows = await db.execute(
        select(ChapterSnapshot.id)
        .where(ChapterSnapshot.chapter_id == chapter_id, ChapterSnapshot.trigger == "auto")
        .order_by(ChapterSnapshot.created_at.desc(), ChapterSnapshot.id.desc())
        .offset(cap)
    )
    stale_ids = [rid for (rid,) in rows.all()]
    if not stale_ids:
        return 0
    await db.execute(delete(ChapterSnapshot).where(ChapterSnapshot.id.in_(stale_ids)))
    await db.commit()
    return len(stale_ids)


async def try_snapshot_before_ai(
    db: AsyncSession,
    chapter: Chapter,
    label: str,
) -> ChapterSnapshot | None:
    """AI 改写覆盖正文前的自动备份（trigger="ai_rewrite"）。

    快照失败绝不阻塞改写主流程：任何异常只记日志并返回 None。
    同内容已存在快照时 create_snapshot 会去重返回已有对象，不会膨胀。
    """
    try:
        return await create_snapshot(db, chapter, "ai_rewrite", label)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning(
            "AI 改写前自动快照失败（chapter_id=%s, label=%s）", chapter.id, label, exc_info=True
        )
        return None


async def restore_snapshot(
    db: AsyncSession,
    chapter: Chapter,
    snapshot_id: int,
) -> tuple[ChapterSnapshot, ChapterSnapshot]:
    """回滚流程：

    1. 先为 chapter 当前内容创建 pre_rollback 快照（不走节流/去重，必存）
    2. 把目标快照的 content/word_count 写回 chapter，并更新 updated_at
    3. 一次 commit
    返回 (pre_rollback_snapshot, restored_snapshot) — 前端可告知用户已自动存档。
    """
    target = await db.get(ChapterSnapshot, snapshot_id)
    if target is None or target.chapter_id != chapter.id:
        from fastapi import HTTPException

        raise HTTPException(404, "快照不存在")

    # 1) pre_rollback：直接落库，不走去重/节流
    pre = ChapterSnapshot(
        chapter_id=chapter.id,
        content=chapter.content or "",
        content_text=strip_html(chapter.content or ""),
        word_count=chapter.word_count,
        content_hash=_content_hash(chapter.content or ""),
        label="",
        trigger="pre_rollback",
    )
    db.add(pre)
    await db.flush()  # 拿 pre.id，但暂不 commit

    # 2) 把目标快照内容写回章节
    chapter.content = target.content
    chapter.word_count = target.word_count
    chapter.updated_at = utcnow()  # onupdate 已会做，但显式更稳

    await db.commit()
    await db.refresh(pre)
    await db.refresh(target)
    return pre, target


def diff_html(text_a: str, text_b: str) -> str:
    """基于 difflib.HtmlDiff 渲染两段文本的差异（按行）。

    返回仅包含 ``<table class="diff">`` 的 body 片段，前端用
    ``dangerouslySetInnerHTML`` 渲染。内容是用户自己的章节文本，零脚本注入风险。
    """
    from_lines = (text_a or "").splitlines()
    to_lines = (text_b or "").splitlines()
    differ = difflib.HtmlDiff(wrapcolumn=80)
    return differ.make_table(from_lines, to_lines, "较早", "较晚", context=True)


def diff_summary(
    text_a: str,
    text_b: str,
    *,
    max_fragments: int = 20,
    max_line_chars: int = 120,
) -> dict:
    """行级差异摘要（批次六 c1）：增/删/改的行数与片段。

    计数口径（difflib.SequenceMatcher 按行 opcodes）：
    - delete 块 → removed += 旧行数
    - insert 块 → added += 新行数
    - replace 块 → 先按 min(旧, 新) 记 changed（替换行对数），
      多出的旧行记 removed、多出的新行记 added——三计数相加恰等于
      两侧参与差异的行数，不重不漏
    片段展示：added_lines / removed_lines / changed_pairs（{old, new}），
    各最多 max_fragments 条、单行截断 max_line_chars 字（计数仍是真实行数，
    截断只作用于展示，防止整段大正文把响应撑爆）。
    """
    a_lines = (text_a or "").splitlines()
    b_lines = (text_b or "").splitlines()
    sm = difflib.SequenceMatcher(a=a_lines, b=b_lines, autojunk=False)

    added = removed = changed = 0
    added_lines: list[str] = []
    removed_lines: list[str] = []
    changed_pairs: list[dict[str, str]] = []

    for tag, a1, a2, b1, b2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            removed += a2 - a1
            removed_lines.extend(a_lines[a1:a2])
        elif tag == "insert":
            added += b2 - b1
            added_lines.extend(b_lines[b1:b2])
        else:  # replace
            n_old, n_new = a2 - a1, b2 - b1
            pairs = min(n_old, n_new)
            changed += pairs
            if n_old > pairs:
                removed += n_old - pairs
                removed_lines.extend(a_lines[a1 + pairs : a2])
            if n_new > pairs:
                added += n_new - pairs
                added_lines.extend(b_lines[b1 + pairs : b2])
            for k in range(pairs):
                changed_pairs.append({"old": a_lines[a1 + k], "new": b_lines[b1 + k]})

    def _clip(lines: list[str]) -> list[str]:
        return [ln[:max_line_chars] for ln in lines[:max_fragments]]

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "added_lines": _clip(added_lines),
        "removed_lines": _clip(removed_lines),
        "changed_pairs": [
            {"old": p["old"][:max_line_chars], "new": p["new"][:max_line_chars]}
            for p in changed_pairs[:max_fragments]
        ],
    }
