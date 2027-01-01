from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import get_current_user, get_owned_novel
from ..models import Chapter, Novel, User, AiProject

router = APIRouter(prefix="/api/novels", tags=["novels"])

COVER_COLORS = ["#004EFF", "#0EA5E9", "#6366F1", "#0F766E", "#B45309", "#BE123C", "#4D7C0F", "#24272A"]


class NovelIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    author: str = Field(default="", max_length=100)
    description: str = ""
    genre: str = Field(default="", max_length=50)
    status: str = Field(default="连载中", max_length=20)
    cover_color: str = Field(default="#004EFF", max_length=20)
    daily_goal: int = Field(default=0, ge=0, le=1_000_000)
    # 批次五 t7：完本目标（可选；None = 未填/清除，0 无意义故 ge=1）。
    # ⚠️ update_novel 是全字段覆盖语义（model_dump 后逐键 setattr），漏发字段会被重置为
    # 这里的默认值——客户端保存目标必须先 GET 全量再合并（见 OverviewCards.saveGoals）。
    planned_chapters: int | None = Field(default=None, ge=1, le=1_000_000)
    planned_words: int | None = Field(default=None, ge=1, le=1_000_000)


class NovelOut(BaseModel):
    id: int
    title: str
    author: str
    description: str
    genre: str
    status: str
    cover_color: str
    daily_goal: int = 0
    # 批次五 t7：完本目标（null = 未填）
    planned_chapters: int | None = None
    planned_words: int | None = None
    chapter_count: int = 0
    total_words: int = 0
    updated_at: object = None
    # AI 工厂项目 id（非空 = 这本是 AI 工厂生成的小说，可从书架直接跳回项目）
    ai_project_id: int | None = None

    model_config = {"from_attributes": True}


async def _with_stats(db: AsyncSession, novels: list[Novel], user_id: int) -> list[NovelOut]:
    if not novels:
        return []
    ids = [n.id for n in novels]
    result = await db.execute(
        select(Chapter.novel_id, func.count(Chapter.id), func.coalesce(func.sum(Chapter.word_count), 0))
        .where(Chapter.novel_id.in_(ids))
        .group_by(Chapter.novel_id)
    )
    stats = {row[0]: (row[1], row[2]) for row in result.all()}
    # AI 工厂生成的小说：回填项目 id，供书架「跳回 AI 工厂」使用
    proj_result = await db.execute(
        select(AiProject.novel_id, AiProject.id).where(
            AiProject.novel_id.in_(ids), AiProject.user_id == user_id
        )
    )
    projects = {row[0]: row[1] for row in proj_result.all() if row[0] is not None}
    out = []
    for n in novels:
        item = NovelOut.model_validate(n)
        item.chapter_count, item.total_words = stats.get(n.id, (0, 0))
        item.updated_at = n.updated_at
        item.ai_project_id = projects.get(n.id)
        out.append(item)
    return out


@router.get("", response_model=list[NovelOut])
async def list_novels(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    query = select(Novel).order_by(Novel.updated_at.desc())
    if user.role != "admin":
        query = query.where(Novel.user_id == user.id)
    result = await db.execute(query)
    return await _with_stats(db, list(result.scalars().all()), user.id)


@router.post("", response_model=NovelOut)
async def create_novel(data: NovelIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    novel = Novel(user_id=user.id, **data.model_dump())
    db.add(novel)
    await db.commit()
    await db.refresh(novel)
    # 批次六 c7：新书自动灌一份敏感词种子词库（可逐词启停的清单；内置词库本身永远在跑）。
    # 灌库失败绝不影响建书——种子只是管理面板的起点，用 POST .../censor/words/seed 可重试。
    try:
        from ..censor_seed import seed_censor_words

        await seed_censor_words(db, novel.id)
    except Exception:  # noqa: BLE001  建书是主路径，种子失败不阻断
        import logging

        logging.getLogger("beidou.novels").warning("敏感词种子灌库失败（书已创建）", exc_info=True)
    return NovelOut.model_validate(novel)


@router.get("/{novel_id}", response_model=NovelOut)
async def get_novel(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    return (await _with_stats(db, [novel], novel.user_id))[0]


@router.put("/{novel_id}", response_model=NovelOut)
async def update_novel(
    data: NovelIn,
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    for key, value in data.model_dump().items():
        setattr(novel, key, value)
    await db.commit()
    await db.refresh(novel)
    return (await _with_stats(db, [novel], novel.user_id))[0]


class GoalIn(BaseModel):
    daily_goal: int = Field(ge=0, le=1_000_000)


@router.put("/{novel_id}/goal")
async def set_daily_goal(
    data: GoalIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """单独设置每日码字目标（0 = 关闭）。"""
    novel.daily_goal = data.daily_goal
    await db.commit()
    return {"ok": True, "daily_goal": novel.daily_goal}


@router.delete("/{novel_id}")
async def delete_novel(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    await db.delete(novel)
    await db.commit()
    return {"ok": True}
