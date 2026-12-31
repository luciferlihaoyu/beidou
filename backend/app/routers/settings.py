"""设定系统：角色 / 世界观 / 伏笔 / 大纲树。"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import get_owned_novel
from ..models import Chapter, Character, Foreshadowing, Novel, NovelTerm, OutlineNode, RevisionItem, WorldviewEntry

logger = logging.getLogger("beidou.settings")

router = APIRouter(prefix="/api/novels/{novel_id}/settings", tags=["settings"])


# ---------- 角色 ----------

class CharacterIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str = Field(default="配角", max_length=50)
    tags: str = ""
    description: str = ""
    relations: str = ""


class CharacterOut(CharacterIn):
    id: int

    model_config = {"from_attributes": True}


@router.get("/characters", response_model=list[CharacterOut])
async def list_characters(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Character).where(Character.novel_id == novel.id).order_by(Character.id)
    )
    return result.scalars().all()


@router.post("/characters", response_model=CharacterOut)
async def create_character(
    data: CharacterIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = Character(novel_id=novel.id, **data.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.put("/characters/{item_id}", response_model=CharacterOut)
async def update_character(
    item_id: int, data: CharacterIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(Character, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "角色不存在")
    for key, value in data.model_dump().items():
        setattr(item, key, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/characters/{item_id}")
async def delete_character(item_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    item = await db.get(Character, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "角色不存在")
    # P4-2 废纸篓：先存档
    try:
        from ..deps import get_current_user  # noqa: F401  placeholder import
        from ..routers.recycle import archive_to_recycle
        from .chapters import _get_novel_owner

        owner = await _get_novel_owner(db, novel.id)
        if owner is not None:
            await archive_to_recycle(
                db,
                user=owner,
                novel_id=novel.id,
                kind="character",
                name=item.name,
                payload={
                    "name": item.name,
                    "role": item.role,
                    "tags": item.tags,
                    "description": item.description,
                    "relations": item.relations,
                },
            )
    except Exception as exc:  # noqa: BLE001  P0-1 同步加固：失败记日志，不阻断删除
        logger.error("废纸篓归档失败 kind=character novel=%s item_id=%s: %s", novel.id, item_id, exc)
    await db.delete(item)
    await db.commit()
    return {"ok": True}


# ---------- 世界观 ----------

class WorldviewIn(BaseModel):
    category: str = Field(default="其他", max_length=50)
    title: str = Field(min_length=1, max_length=200)
    content: str = ""
    # 批次五 t6：年代（自由文本，如"太古三年""开朝300年"）；不传落 ""，向后兼容
    era: str = Field(default="", max_length=50)


class WorldviewOut(WorldviewIn):
    id: int

    model_config = {"from_attributes": True}


@router.get("/worldview", response_model=list[WorldviewOut])
async def list_worldview(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    # 批次五 t6：era 升序在前、空 era 排最后、同 era 内按 id 稳定（原排序为纯 id 升序，
    # 无分组语义；前端 category 分组由 filter 保序承接，组内即此顺序）——大事时间轴视图直用此序
    result = await db.execute(
        select(WorldviewEntry)
        .where(WorldviewEntry.novel_id == novel.id)
        .order_by(WorldviewEntry.era == "", WorldviewEntry.era, WorldviewEntry.id)
    )
    return result.scalars().all()


@router.post("/worldview", response_model=WorldviewOut)
async def create_worldview(
    data: WorldviewIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = WorldviewEntry(novel_id=novel.id, **data.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.put("/worldview/{item_id}", response_model=WorldviewOut)
async def update_worldview(
    item_id: int, data: WorldviewIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(WorldviewEntry, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "条目不存在")
    for key, value in data.model_dump().items():
        setattr(item, key, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/worldview/{item_id}")
async def delete_worldview(item_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    item = await db.get(WorldviewEntry, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "条目不存在")
    try:
        from ..routers.recycle import archive_to_recycle
        from .chapters import _get_novel_owner

        owner = await _get_novel_owner(db, novel.id)
        if owner is not None:
            await archive_to_recycle(
                db,
                user=owner,
                novel_id=novel.id,
                kind="setting",
                name=item.title,
                payload={
                    "category": item.category,
                    "title": item.title,
                    "content": item.content,
                },
            )
    except Exception as exc:  # noqa: BLE001  P0-1 同步加固：失败记日志，不阻断删除
        logger.error("废纸篓归档失败 kind=setting novel=%s item_id=%s: %s", novel.id, item_id, exc)
    await db.delete(item)
    await db.commit()
    return {"ok": True}


# ---------- 伏笔 ----------

# 批次五 t2 新增的 4 个字段：PUT 未显式传入时保留原值（不随默认值覆盖）
_FORESHADOW_PARTIAL_FIELDS = frozenset(
    {"planted_chapter_id", "planted_chapter_no", "resolution_note", "linked_character_id"}
)

#: status 排序优先级：未回收最先、进行中其次、已回收沉底；未知值排在已回收之后
_FORESHADOW_STATUS_RANK = {"未回收": 0, "进行中": 1, "已回收": 2}


def foreshadowing_sort_key(item) -> tuple:
    """伏笔列表排序键：(status 优先级, planted_chapter_no, id)。

    - status：未回收=0 < 进行中=1 < 已回收=2，其他值排最后；
    - 同状态内 planted_chapter_no 升序，None 排该组最后；
    - 再按 id 升序稳定收尾。
    """
    status_rank = _FORESHADOW_STATUS_RANK.get(item.status, len(_FORESHADOW_STATUS_RANK))
    no = item.planted_chapter_no
    no_key = (no is None, no if no is not None else 0)
    return (status_rank, no_key, item.id)


class ForeshadowingIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = ""
    status: str = Field(default="未回收", max_length=20)
    # 批次五 t2：埋设章节锚点 + 冗余章号 + 推进备注 + 关联人物（全部可选）
    planted_chapter_id: int | None = None
    planted_chapter_no: int | None = None
    resolution_note: str = ""
    linked_character_id: int | None = None


async def _validate_foreshadow_refs(db: AsyncSession, novel: Novel, data: ForeshadowingIn) -> None:
    """埋设章节/关联人物必须属于本书，别书或不存在一律 422。"""
    if data.planted_chapter_id is not None:
        chapter = await db.get(Chapter, data.planted_chapter_id)
        if chapter is None or chapter.novel_id != novel.id:
            raise HTTPException(422, "埋设章节不属于本书")
    if data.linked_character_id is not None:
        person = await db.get(Character, data.linked_character_id)
        if person is None or person.novel_id != novel.id:
            raise HTTPException(422, "关联人物不属于本书")


class ForeshadowingOut(ForeshadowingIn):
    id: int

    model_config = {"from_attributes": True}


@router.get("/foreshadowings", response_model=list[ForeshadowingOut])
async def list_foreshadowings(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Foreshadowing).where(Foreshadowing.novel_id == novel.id))
    # 批次五 t2：按 (status 优先级, 埋设章号, id) 排序，未处理的排前面
    return sorted(result.scalars().all(), key=foreshadowing_sort_key)


@router.post("/foreshadowings", response_model=ForeshadowingOut)
async def create_foreshadowing(
    data: ForeshadowingIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    await _validate_foreshadow_refs(db, novel, data)
    item = Foreshadowing(novel_id=novel.id, **data.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.put("/foreshadowings/{item_id}", response_model=ForeshadowingOut)
async def update_foreshadowing(
    item_id: int, data: ForeshadowingIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(Foreshadowing, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "伏笔不存在")
    await _validate_foreshadow_refs(db, novel, data)
    provided = data.model_fields_set
    for key, value in data.model_dump().items():
        # t2 新增 4 字段：未显式传入时保留原值（显式传 null 才置空）；其余字段维持既有全量覆盖语义
        if key in _FORESHADOW_PARTIAL_FIELDS and key not in provided:
            continue
        setattr(item, key, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/foreshadowings/{item_id}")
async def delete_foreshadowing(
    item_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(Foreshadowing, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "伏笔不存在")
    try:
        from ..routers.recycle import archive_to_recycle
        from .chapters import _get_novel_owner

        owner = await _get_novel_owner(db, novel.id)
        if owner is not None:
            await archive_to_recycle(
                db,
                user=owner,
                novel_id=novel.id,
                kind="foreshadow",
                name=item.title,
                payload={
                    "title": item.title,
                    "content": item.content,
                    "status": item.status,
                },
            )
    except Exception as exc:  # noqa: BLE001  P0-1 同步加固：失败记日志，不阻断删除
        logger.error("废纸篓归档失败 kind=foreshadow novel=%s item_id=%s: %s", novel.id, item_id, exc)
    await db.delete(item)
    await db.commit()
    return {"ok": True}


# ---------- 修订校勘清单（批次五 t8） ----------

class RevisionItemIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    # 故意不收 done 字段：创建即待办（恒 False），防入参伪造初始状态


class RevisionItemOut(RevisionItemIn):
    id: int
    done: bool

    model_config = {"from_attributes": True}


class RevisionItemPut(BaseModel):
    """局部更新：只改显式传入的字段（model_fields_set 判定），未传保留原值。"""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    done: bool | None = None


@router.get("/revision-items", response_model=list[RevisionItemOut])
async def list_revision_items(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    # 未完成在前（id 升序）、已完成沉底（id 升序）：SQLite 里 FALSE(0) < TRUE(1)，
    # 一条 order_by(done, id) 即完成分组；进度统计 total/done_count 由前端本地算——
    # 响应保持纯列表，与伏笔/世界观等既有端点形状一致
    result = await db.execute(
        select(RevisionItem)
        .where(RevisionItem.novel_id == novel.id)
        .order_by(RevisionItem.done, RevisionItem.id)
    )
    return result.scalars().all()


@router.post("/revision-items", response_model=RevisionItemOut)
async def create_revision_item(
    data: RevisionItemIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = RevisionItem(novel_id=novel.id, title=data.title, done=False)
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.put("/revision-items/{item_id}", response_model=RevisionItemOut)
async def update_revision_item(
    item_id: int, data: RevisionItemPut, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(RevisionItem, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "修订项不存在")
    provided = data.model_fields_set
    if "title" in provided and data.title is not None:
        item.title = data.title
    if "done" in provided and data.done is not None:
        item.done = data.done
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/revision-items/{item_id}")
async def delete_revision_item(
    item_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(RevisionItem, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "修订项不存在")
    await db.delete(item)
    await db.commit()
    return {"ok": True}


# ---------- 常用词（写作用语库） ----------

class TermIn(BaseModel):
    category: str = Field(default="其他", max_length=50)
    name: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


class TermOut(TermIn):
    id: int

    model_config = {"from_attributes": True}


@router.get("/terms", response_model=list[TermOut])
async def list_terms(
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
    category: str | None = None,
):
    """列出常用词（按 category 分组排序）；可选 ?category= 过滤。"""
    query = select(NovelTerm).where(NovelTerm.novel_id == novel.id)
    if category:
        query = query.where(NovelTerm.category == category)
    query = query.order_by(NovelTerm.category, NovelTerm.id)
    result = await db.execute(query)
    return result.scalars().all()


@router.post("/terms", response_model=TermOut)
async def create_term(
    data: TermIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    # 去重：同一小说下同名词条（不分分类）视为重复
    dup = await db.execute(
        select(NovelTerm).where(NovelTerm.novel_id == novel.id, NovelTerm.name == data.name)
    )
    if dup.scalar_one_or_none() is not None:
        raise HTTPException(409, f"词条「{data.name}」已存在")
    item = NovelTerm(novel_id=novel.id, **data.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.put("/terms/{item_id}", response_model=TermOut)
async def update_term(
    item_id: int, data: TermIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(NovelTerm, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "词条不存在")
    if data.name != item.name:
        dup = await db.execute(
            select(NovelTerm).where(NovelTerm.novel_id == novel.id, NovelTerm.name == data.name)
        )
        if dup.scalar_one_or_none() is not None:
            raise HTTPException(409, f"词条「{data.name}」已存在")
    for key, value in data.model_dump().items():
        setattr(item, key, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/terms/{item_id}")
async def delete_term(item_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    item = await db.get(NovelTerm, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "词条不存在")
    await db.delete(item)
    await db.commit()
    return {"ok": True}


# ---------- 大纲（树形） ----------

class OutlineIn(BaseModel):
    parent_id: int | None = None
    title: str = Field(default="", max_length=200)
    content: str = ""
    sort_order: int = 0


class OutlineOut(OutlineIn):
    id: int

    model_config = {"from_attributes": True}


@router.get("/outline", response_model=list[OutlineOut])
async def list_outline(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(OutlineNode).where(OutlineNode.novel_id == novel.id).order_by(OutlineNode.sort_order, OutlineNode.id)
    )
    return result.scalars().all()


@router.post("/outline", response_model=OutlineOut)
async def create_outline_node(
    data: OutlineIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    if data.parent_id is not None:
        parent = await db.get(OutlineNode, data.parent_id)
        if parent is None or parent.novel_id != novel.id:
            raise HTTPException(400, "父节点不存在")
    item = OutlineNode(novel_id=novel.id, **data.model_dump())
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.put("/outline/{item_id}", response_model=OutlineOut)
async def update_outline_node(
    item_id: int, data: OutlineIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(OutlineNode, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "节点不存在")
    for key, value in data.model_dump().items():
        setattr(item, key, value)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/outline/{item_id}")
async def delete_outline_node(
    item_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(OutlineNode, item_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "节点不存在")
    await db.delete(item)
    await db.commit()
    return {"ok": True}
