"""章节：序号（第X章）由系统按显示顺序计算，不落库；title 只存自定义名。

章节状态（status）：draft / writing / done；默认 draft
章节标签（tags）：自由输入，存为 JSON 数组字符串，读时 json.loads 反序列化
"""

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import count_words, count_words_split, get_owned_chapter, get_owned_novel
from ..models import Chapter, Novel, Volume
from ..utils import chapter_display_title, order_chapters

router = APIRouter(prefix="/api/novels/{novel_id}/chapters", tags=["chapters"])

logger = logging.getLogger("beidou.chapters")

# 尺寸审计（F-f315de2b05）：章节正文与标签的入库上限。
# - 正文 2_000_000 字符：顶格目标章 2 万字、整章润色 15000 字上限，正常使用
#   距上限两个数量级；2MB 挡住巨型粘贴/脚本灌库。
# - 标签 ≤ 50 个、单个 ≤ 50 字：自由标签是检索辅助，超过这个量级只会把列表
#   接口与 tag 过滤拖成无界串。
CHAPTER_CONTENT_MAX_CHARS = 2_000_000
CHAPTER_TAGS_MAX_COUNT = 50
CHAPTER_TAG_MAX_CHARS = 50


class ChapterOut(BaseModel):
    id: int
    volume_id: int | None
    number: int  # 全书连续序号（跨卷）
    title: str  # 自定义名，可为空
    display_title: str  # 第X章 + 自定义名
    sort_order: int
    word_count: int
    word_count_split: dict[str, int] = {}  # 双口径：{"cjk": N, "en": M, "total": K}
    status: str = "draft"  # 草稿 / 写作中 / 已完成
    tags: list[str] = []  # 自由标签，列表
    updated_at: object = None


class ChapterDetailOut(ChapterOut):
    content: str


class ChapterIn(BaseModel):
    title: str = Field(default="", max_length=200)  # 只传自定义名，不带"第X章"
    volume_id: int | None = None


class ChapterUpdateIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    content: str | None = Field(default=None, max_length=CHAPTER_CONTENT_MAX_CHARS)  # 尺寸审计（F-f315de2b05）
    volume_id: int | None = None  # 提供时移动到其他卷（null = 未分卷）
    # status 合法值仅三档；非法值由 Pydantic 422 自动拒绝
    status: str | None = Field(default=None, pattern="^(draft|writing|done)$")
    # tags: None = 不改；显式传 [] = 清空；传 ["a","b"] = 覆盖
    # 尺寸审计（F-f315de2b05）：数量与单项长度双上限（Pydantic 422 拒绝）
    tags: list[Annotated[str, StringConstraints(max_length=CHAPTER_TAG_MAX_CHARS)]] | None = Field(
        default=None, max_length=CHAPTER_TAGS_MAX_COUNT
    )


class ReorderIn(BaseModel):
    volume_id: int | None = None  # 在哪个分组内排序
    ordered_ids: list[int]


async def _ordered_with_numbers(novel: Novel, db: AsyncSession) -> list[tuple[Chapter, int]]:
    """按显示顺序返回 (章节, 序号) 列表。"""
    chapters = (await db.execute(select(Chapter).where(Chapter.novel_id == novel.id))).scalars().all()
    volumes = (await db.execute(select(Volume).where(Volume.novel_id == novel.id))).scalars().all()
    ordered = order_chapters(chapters, volumes)
    return [(c, i + 1) for i, c in enumerate(ordered)]


def _filter_chapter_pairs(
    pairs: list[tuple[Chapter, int]],
    status: str | None,
    tag: list[str] | None,
) -> list[tuple[Chapter, int]]:
    """纯函数：按 status 精确匹配 + tag 包含匹配（任一命中）过滤章节对。

    拆出纯函数便于单测（直呼路由时 Query 包装不会被 FastAPI 解析，函数体内
    迭代 Query 对象会 TypeError；纯函数直传 list[str] 即可）。
    tag 匹配以引号包裹避开子串误中（如 tag="伏" 不会误中 tag="伏笔"）。
    status 与 tag 都为 None/空时直接返回原列表。
    """
    if status is None and not tag:
        return pairs
    return [
        (c, n)
        for c, n in pairs
        if (status is None or c.status == status)
        and (not tag or any(f'"{t}"' in (c.tags or "") for t in tag))
    ]


def _out(chapter: Chapter, number: int) -> dict:
    """章节转 dict。tags 是 JSON 字符串，输出前反序列化为 list[str]。

    列表端点会基于本 dict 排除 ``content`` 字段，``status`` / ``tags`` 保留。
    word_count_split 由 ``count_words_split`` 实时计算（不存 DB，避免每次
    编辑后重算所有章节快照）。
    """
    return {
        "id": chapter.id,
        "volume_id": chapter.volume_id,
        "number": number,
        "title": chapter.title,
        "display_title": chapter_display_title(chapter.title, number),
        "sort_order": chapter.sort_order,
        "word_count": chapter.word_count,
        "word_count_split": count_words_split(chapter.content or ""),
        "status": chapter.status,
        "tags": json.loads(chapter.tags or "[]"),
        "updated_at": chapter.updated_at,
        "content": chapter.content,
    }


@router.get("", response_model=list[ChapterOut])
async def list_chapters(
    status: str | None = Query(default=None, pattern="^(draft|writing|done)$"),
    tag: list[str] | None = Query(default=None),
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    # 内存过滤：_ordered_with_numbers 已全量加载章节，章数 <500 直接 Python 过滤即可，
    # 避免和 order_chapters 排序逻辑对不齐。tag 匹配以引号包裹避开子串误中。
    pairs = await _ordered_with_numbers(novel, db)
    pairs = _filter_chapter_pairs(pairs, status, tag)
    return [{k: v for k, v in _out(c, n).items() if k != "content"} for c, n in pairs]


async def _check_volume(novel: Novel, volume_id: int | None, db: AsyncSession) -> None:
    if volume_id is None:
        return
    volume = await db.get(Volume, volume_id)
    if volume is None or volume.novel_id != novel.id:
        raise HTTPException(400, "分卷不存在")


@router.post("", response_model=ChapterDetailOut)
async def create_chapter(
    data: ChapterIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    await _check_volume(novel, data.volume_id, db)
    result = await db.execute(
        select(Chapter.sort_order)
        .where(Chapter.novel_id == novel.id, Chapter.volume_id.is_(None) if data.volume_id is None else Chapter.volume_id == data.volume_id)
        .order_by(Chapter.sort_order.desc())
        .limit(1)
    )
    max_order = result.scalar_one_or_none() or 0
    chapter = Chapter(novel_id=novel.id, volume_id=data.volume_id, title=data.title.strip(), sort_order=max_order + 1)
    db.add(chapter)
    await db.commit()
    await db.refresh(chapter)
    pairs = await _ordered_with_numbers(novel, db)
    number = next(n for c, n in pairs if c.id == chapter.id)
    return _out(chapter, number)


async def _get_chapter(novel: Novel, chapter_id: int, db: AsyncSession) -> Chapter:
    chapter = await db.get(Chapter, chapter_id)
    if chapter is None or chapter.novel_id != novel.id:
        raise HTTPException(404, "章节不存在")
    return chapter


@router.get("/{chapter_id}", response_model=ChapterDetailOut)
async def get_chapter(
    chapter_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    chapter = await _get_chapter(novel, chapter_id, db)
    pairs = await _ordered_with_numbers(novel, db)
    number = next(n for c, n in pairs if c.id == chapter.id)
    return _out(chapter, number)


@router.put("/{chapter_id}", response_model=ChapterDetailOut)
async def update_chapter(
    chapter_id: int,
    data: ChapterUpdateIn,
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    chapter = await _get_chapter(novel, chapter_id, db)
    # P4-3 段落级废纸篓：记录旧正文用于 diff（在改之前快照）
    old_content_snapshot = chapter.content if data.content is not None else None
    content_changed = False
    if data.title is not None:
        chapter.title = data.title.strip()
    if data.content is not None:
        new_count = count_words(data.content)
        delta = new_count - chapter.word_count
        chapter.content = data.content
        chapter.word_count = new_count
        if delta > 0:
            from .stats import record_writing

            await record_writing(db, novel.id, delta)
        content_changed = True
    if "volume_id" in data.model_fields_set and data.volume_id != chapter.volume_id:
        await _check_volume(novel, data.volume_id, db)
        # 移到目标卷末尾
        result = await db.execute(
            select(Chapter.sort_order)
            .where(Chapter.novel_id == novel.id, Chapter.volume_id.is_(None) if data.volume_id is None else Chapter.volume_id == data.volume_id)
            .order_by(Chapter.sort_order.desc())
            .limit(1)
        )
        chapter.sort_order = (result.scalar_one_or_none() or 0) + 1
        chapter.volume_id = data.volume_id
    # status / tags：None 表示不改；显式传值则覆盖（Pydantic pattern 已校验 status）
    if data.status is not None:
        chapter.status = data.status
    if data.tags is not None:
        # ensure_ascii=False 保留中文标签原文；list → JSON 字符串存进 DB
        chapter.tags = json.dumps(data.tags, ensure_ascii=False)
    # P4-3 段落级废纸篓：在 commit 前算 diff（被删的段落入档）
    archived_paragraphs: list[str] = []
    if old_content_snapshot is not None and data.content is not None:
        try:
            from ..utils import split_into_paragraphs

            old_paras = split_into_paragraphs(old_content_snapshot)
            new_paras = split_into_paragraphs(data.content)
            new_set = set(new_paras)
            # 整段不在 new_paras 集合里的 → 被删（v1 简化：不区分"删"和"移"，
            # 段落移动也会入档——可接受 false positive；避免 LCS 复杂度）
            for p in old_paras:
                if p not in new_set:
                    archived_paragraphs.append(p)
        except Exception:  # noqa: BLE001
            archived_paragraphs = []
    await db.commit()
    await db.refresh(chapter)
    # 段落级废纸篓归档（commit 后做，避免污染事务）
    if archived_paragraphs:
        try:
            from ..routers.recycle import archive_to_recycle

            owner = await _get_novel_owner(db, novel.id)
            if owner is not None:
                display_title = chapter.title or f"第{chapter.sort_order}章"
                # 把多段落合并到一条废纸篓条目（payload 存 list）
                # 名字：用首段摘要（前 40 字）
                from ..utils import strip_html as _strip

                first_text = _strip(archived_paragraphs[0])[:40]
                await archive_to_recycle(
                    db,
                    user=owner,
                    novel_id=novel.id,
                    kind="paragraph",
                    name=f"{display_title} · 删 {len(archived_paragraphs)} 段",
                    payload={
                        "chapter_id": chapter.id,
                        "chapter_title": display_title,
                        "paragraphs": archived_paragraphs,
                        "preview": _strip(archived_paragraphs[0])[:300],
                    },
                )
                # 已在 archive_to_recycle 内 add，不需要额外 commit
                await db.commit()
        except Exception as exc:  # noqa: BLE001  废纸篓失败不影响保存，但必须可观测（P0-1）
            logger.error(
                "废纸篓归档失败 kind=paragraph chapter=%s novel=%s: %s",
                chapter.id,
                novel.id,
                exc,
            )
    # 同步 FTS 索引（P3-1 全文搜索）：title / content 改了就 upsert
    if content_changed or data.title is not None:
        try:
            from ..search_fts import sync_chapter

            await sync_chapter(db, chapter.id)
        except Exception:  # noqa: BLE001  FTS 失败不影响编辑
            pass
    # 章节正文更新后挂接 auto 快照：节流 + hash 去重，副作用忽略（失败也不应影响编辑）
    if data.content is not None:
        from ..snapshot_service import create_snapshot

        try:
            await create_snapshot(db, chapter, "auto")
        except Exception:  # noqa: BLE001  快照失败不影响章节保存
            pass
    # 批次六 c2 创作存证链：**内容实际变化**（非 None 且与旧值不同）才追加一环。
    # 同内容重复保存 / 仅标题·状态·标签变化不入链。注意：前端 1.2s 防抖自动保存
    # 带内容就 PUT，**会入链**（每次内容变化一环；链无节流无封顶，与 auto 快照的
    # 600s 节流不同）。存证失败不影响章节保存主流程（与快照挂钩同款容错）。
    # 其余内容写入路径本轮不挂钩——清单见 evidence_service.py 模块头注"未挂钩"。
    if data.content is not None and data.content != old_content_snapshot:
        from ..evidence_service import append_link

        # 先把 id 取成 int：append_link 并发撞 (novel_id, seq) 唯一约束时会 rollback 重试，
        # rollback 会把本 session 的 ORM 对象全部 expire（连主键一起）——之后访问
        # novel.id / chapter.id 会触发同步 lazy load，在 async 下直接 MissingGreenlet → 500。
        nid, cid = novel.id, chapter.id
        try:
            await append_link(db, nid, cid, data.content)
        except Exception:  # noqa: BLE001  存证失败不影响编辑
            logger.error("存证链追加失败 chapter=%s novel=%s", cid, nid, exc_info=True)
        # 无论成功/失败都显式刷新（rollback 后对象处于 expired 态）：保证返回路径
        # （_ordered_with_numbers / _out）能正常取属性。见 tests 的并发碰撞回归用例。
        await db.refresh(novel)
        await db.refresh(chapter)
    pairs = await _ordered_with_numbers(novel, db)
    number = next(n for c, n in pairs if c.id == chapter.id)
    return _out(chapter, number)


async def _delete_one_chapter(db: AsyncSession, novel: Novel, chapter: Chapter) -> None:
    """删除单章的完整流程：废纸篓归档 → FTS 清理 → 删行（供单个/批量删除复用）。"""
    try:
        from ..routers.recycle import archive_to_recycle

        await archive_to_recycle(
            db,
            user=await _get_novel_owner(db, novel.id),
            novel_id=novel.id,
            kind="chapter",
            name=chapter.title or f"第{chapter.sort_order}章",
            payload={
                "title": chapter.title,
                "content": chapter.content,
                "word_count": chapter.word_count,
                "sort_order": chapter.sort_order,
                "volume_id": chapter.volume_id,
                "status": chapter.status,
                "tags": chapter.tags,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("废纸篓归档失败 kind=chapter chapter=%s novel=%s: %s", chapter.id, novel.id, exc)
    # 删 FTS 行（必须在 commit 前；CASCADE 不会触发虚拟表）
    try:
        from ..search_fts import remove_chapter

        await remove_chapter(db, chapter.id)
    except Exception:  # noqa: BLE001
        pass
    await db.delete(chapter)


@router.delete("/{chapter_id}")
async def delete_chapter(
    chapter_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    chapter = await _get_chapter(novel, chapter_id, db)
    await _delete_one_chapter(db, novel, chapter)
    await db.commit()
    return {"ok": True}


# ---------- 大章节拆分 ----------


class SplitIn(BaseModel):
    split_at_char: int = Field(ge=0)  # 光标前的纯文本字符数（前端 textBetween 口径）


@router.post("/{chapter_id}/split")
async def split_chapter(
    chapter_id: int,
    data: SplitIn,
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    """把章节在指定纯文本位置拆成两章。

    content 是 HTML：先用 split_into_paragraphs 切段，再用 strip_html 逐段累计
    纯文本长度定位 split_at_char 落在哪一段，从该段落切开（光标所在段归入下半章）。
    新章排在原章之后（同卷后续章节 sort_order +1），两章重算 word_count 并同步 FTS。
    """
    from ..utils import split_into_paragraphs, strip_html

    chapter = await _get_chapter(novel, chapter_id, db)
    paras = split_into_paragraphs(chapter.content or "")
    if len(paras) < 2:
        raise HTTPException(400, "章节段落太少，无法拆分")
    if not 0 < data.split_at_char < len(strip_html(chapter.content or "")):
        raise HTTPException(400, "拆分位置超出正文范围")

    # 段落间补 1 个换行符，与前端 textBetween(0, pos, "\n") 的纯文本口径对齐
    idx = len(paras) - 1
    pos = 0
    for i, p in enumerate(paras):
        para_len = len(strip_html(p))
        if data.split_at_char <= pos + para_len:
            idx = i
            break
        pos += para_len + 1
    # 保证前后各至少一段
    idx = max(1, min(idx, len(paras) - 1))
    front_html = "".join(paras[:idx])
    back_html = "".join(paras[idx:])

    chapter.content = front_html
    chapter.word_count = count_words(front_html)

    # 后半存为新章：插到原章之后（同卷后续章节 sort_order +1）
    cond = (
        Chapter.volume_id.is_(None)
        if chapter.volume_id is None
        else Chapter.volume_id == chapter.volume_id
    )
    siblings = (
        await db.execute(
            select(Chapter).where(
                Chapter.novel_id == novel.id, cond, Chapter.sort_order > chapter.sort_order
            )
        )
    ).scalars().all()
    for sib in siblings:
        sib.sort_order += 1
    # title 只存自定义名：原标题 + （下），超长截断到字段上限
    new_title = (f"{chapter.title}（下）" if chapter.title.strip() else "（下）")[:200]
    new_chapter = Chapter(
        novel_id=novel.id,
        volume_id=chapter.volume_id,
        title=new_title,
        content=back_html,
        sort_order=chapter.sort_order + 1,
        word_count=count_words(back_html),
    )
    db.add(new_chapter)
    await db.commit()
    await db.refresh(chapter)
    await db.refresh(new_chapter)
    # FTS 同步两章（失败不影响拆分结果）
    try:
        from ..search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
        await sync_chapter(db, new_chapter.id)
    except Exception:  # noqa: BLE001
        pass
    pairs = await _ordered_with_numbers(novel, db)
    num_old = next(n for c, n in pairs if c.id == chapter.id)
    num_new = next(n for c, n in pairs if c.id == new_chapter.id)
    return {"original": _out(chapter, num_old), "created": _out(new_chapter, num_new)}


    # ---------- 批次六 c3 一键排版 ----------


@router.post("/{chapter_id}/format")
async def format_chapter(
    chapter_id: int,
    dry_run: bool = Query(default=True),
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    """一键排版：纯函数规则集（标点全角化/空行规范/trim），dry_run 预览、apply 落库。

    - dry_run=true（默认）：不落库，返回 changes 规则计数汇总 + total + 一处前后对照示例；
    - dry_run=false：先存「一键排版前」manual 快照（快照失败即中止、不改正文），再落库
      新内容并同步字数与 FTS 索引（与拆章同款；存证链不挂钩——沿用 c2「其余内容写入
      路径本轮不入链」的口径，清单见 app/evidence_service.py 模块头注「未挂钩的内容
      写入路径」，其中明确列着 c3 一键排版 apply）。

    幂等：对已规范内容 apply 返回 changed=false，不产生快照（不灌快照库）。
    排版规则与保守边界见 app/formatter.py 模块注释与 tests/test_c3_formatter.py 反例。
    """
    chapter = await _get_chapter(novel, chapter_id, db)
    from ..formatter import format_text_detail

    detail = format_text_detail(chapter.content or "")
    if dry_run:
        example = None
        for before, after in detail["pairs"]:
            if before != after:
                from ..utils import strip_html

                example = {"before": strip_html(before)[:160], "after": strip_html(after)[:160]}
                break
        return {
            "changes": detail["changes"],
            "total": sum(c["count"] for c in detail["changes"]),
            "example": example,
        }
    if detail["formatted"] == (chapter.content or ""):
        return {
            "content": chapter.content or "",
            "word_count": chapter.word_count,
            "changed": False,
        }
    # 排版是显式用户动作：先落「一键排版前」快照（manual 不受 auto 节流影响），
    # 与前端既有客户端排版的安全网一致；快照失败则中止，绝不出现无快照的改稿。
    from ..snapshot_service import create_snapshot

    await create_snapshot(db, chapter, "manual", "一键排版前")
    chapter.content = detail["formatted"]
    chapter.word_count = count_words(detail["formatted"])
    await db.commit()
    await db.refresh(chapter)
    # 同步 FTS 索引（失败不影响排版落库，与拆章同款容错）
    try:
        from ..search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
    except Exception:  # noqa: BLE001
        pass
    return {
        "content": chapter.content,
        "word_count": chapter.word_count,
        "changed": True,
    }


@router.post("/{chapter_id}/censor-check")
async def censor_check_chapter(
    chapter: Chapter = Depends(get_owned_chapter),
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    """发布前敏感词自检（批次六 c7）：返回可定位的命中列表。

    - 检测规则/分级/误报规避全部复用既有 ``app/censor.py``（不重建引擎）；
    - 叠加**本书**词库（自定义词 / 内置词停用）与白名单（整词豁免，优先于词库）；
    - ``pos``/``length`` 是**纯文本**（去标签后正文）偏移，不是 HTML 偏移；无位置的
      问题（如「重复填充」）``pos`` 为 null；
    - 鉴权随 ``get_owned_chapter``：未登录 401，别书章节/不存在 404。
    - 诚实边界见 ``censor_check.NOTE``（随响应返回，前端直接展示）。
    """
    from ..censor_check import check_chapter
    from ..utils import strip_html

    plain = strip_html(chapter.content or "")
    return await check_chapter(db, novel.id, plain)


# ---------- B3 章节批量操作 ----------


class BatchIn(BaseModel):
    action: str = Field(pattern=r"^(delete|move|status)$")
    chapter_ids: list[int] = Field(min_length=1, max_length=200)
    volume_id: int | None = None  # action=move：目标卷（None=未分卷）
    status: str | None = Field(default=None, pattern=r"^(draft|writing|done)$")


@router.post("/batch")
async def batch_chapters(
    data: BatchIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """批量删除 / 移动到卷 / 改状态。删除走与单删一致的废纸篓归档。"""
    chapters = (
        await db.execute(
            select(Chapter).where(Chapter.novel_id == novel.id, Chapter.id.in_(data.chapter_ids))
        )
    ).scalars().all()
    if len(chapters) != len(set(data.chapter_ids)):
        raise HTTPException(400, "部分章节不存在")

    if data.action == "delete":
        for c in chapters:
            await _delete_one_chapter(db, novel, c)
    elif data.action == "move":
        if data.volume_id is not None:
            volume = await db.get(Volume, data.volume_id)
            if volume is None or volume.novel_id != novel.id:
                raise HTTPException(400, "目标卷不存在")
            max_sort = (
                await db.execute(
                    select(func.max(Chapter.sort_order)).where(
                        Chapter.novel_id == novel.id, Chapter.volume_id == data.volume_id
                    )
                )
            ).scalar_one()
            base = (max_sort or 0) + 1
        else:
            max_sort = (
                await db.execute(
                    select(func.max(Chapter.sort_order)).where(
                        Chapter.novel_id == novel.id, Chapter.volume_id.is_(None)
                    )
                )
            ).scalar_one()
            base = (max_sort or 0) + 1
        # 按当前 sort_order 顺序追加到目标卷末尾
        for i, c in enumerate(sorted(chapters, key=lambda x: x.sort_order)):
            c.volume_id = data.volume_id
            c.sort_order = base + i
    else:  # status
        assert data.status is not None
        for c in chapters:
            c.status = data.status
    await db.commit()
    return {"ok": True, "affected": len(chapters)}


async def _get_novel_owner(db: AsyncSession, novel_id: int) -> "User":
    from ..models import Novel as _N, User

    n = await db.get(_N, novel_id)
    return await db.get(User, n.user_id) if n else None


@router.post("/reorder")
async def reorder_chapters(
    data: ReorderIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """在指定分组（某卷或未分卷）内重排章节。"""
    cond = Chapter.volume_id.is_(None) if data.volume_id is None else Chapter.volume_id == data.volume_id
    result = await db.execute(select(Chapter).where(Chapter.novel_id == novel.id, cond))
    chapters = {c.id: c for c in result.scalars().all()}
    if set(data.ordered_ids) != set(chapters.keys()):
        raise HTTPException(400, "章节列表不匹配")
    for index, chapter_id in enumerate(data.ordered_ids):
        chapters[chapter_id].sort_order = index
    await db.commit()
    return {"ok": True}
