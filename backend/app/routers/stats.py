"""写作统计：每日字数累计 + 码字日历数据（按北京时间记日）。"""

import math
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import get_owned_novel
from ..models import Chapter, Novel, WritingStat

router = APIRouter(prefix="/api/novels/{novel_id}/stats", tags=["stats"])

_BEIJING = timezone(timedelta(hours=8))


def today_str() -> str:
    return datetime.now(_BEIJING).strftime("%Y-%m-%d")


async def record_writing(db: AsyncSession, novel_id: int, delta: int) -> None:
    """把字数正增量记入当天（调用方负责 commit）。"""
    if delta <= 0:
        return
    day = today_str()
    stat = (
        await db.execute(
            select(WritingStat).where(WritingStat.novel_id == novel_id, WritingStat.date == day)
        )
    ).scalar_one_or_none()
    if stat is None:
        db.add(WritingStat(novel_id=novel_id, date=day, words=delta))
    else:
        stat.words += delta


class DailyStat(BaseModel):
    date: str
    words: int


@router.get("/daily", response_model=list[DailyStat])
async def daily_stats(
    days: int = Query(default=120, ge=1, le=365),
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    since = (datetime.now(_BEIJING) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    result = await db.execute(
        select(WritingStat)
        .where(WritingStat.novel_id == novel.id, WritingStat.date >= since)
        .order_by(WritingStat.date)
    )
    return [{"date": s.date, "words": s.words} for s in result.scalars().all()]


class OverviewProjection(BaseModel):
    remaining_words: int
    days: int
    finish_date: str  # YYYY-MM-DD


class OverviewStats(BaseModel):
    status_groups: dict[str, int]
    total_words: int
    daily_avg_7d: float
    projection: OverviewProjection | None = None
    projection_hint: str | None = None


@router.get("/overview", response_model=OverviewStats)
async def overview_stats(
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    """创作总览仪表盘：状态分组 + 总字数 + 近 7 天日均 + 完本预计。

    口径（全部沿用既有统计，不另造第二套）：
    - total_words：``sum(Chapter.word_count)``，与 novels._with_stats 的 total_words 同口径；
    - daily_avg_7d：数据源与 /daily 相同（WritingStat、北京时间），窗口 = 北京今天-6..今天；
      日均 = 窗口内总字数 / 有记录的实际天数（不足 7 天按实际天数算；0 天 = 0）；
    - projection：**只有** planned_chapters 与 planned_words 都已填且日均 > 0 才计算：
      剩余字数 = max(planned_words - total_words, 0)，天数 = ceil(剩余/日均)，
      finish_date = 北京今天 + 天数。缺目标如实报"数据积累中"，有目标但日均 0
      如实报"日均字速不足"——绝不编造预计日期。
    - status_groups：按库里实际取值如实分组（现网仅 draft/writing/done，由 chapters.py
      的 Pydantic pattern 约束；异常历史值也如实呈现，不默默吞掉）。
    """
    group_rows = await db.execute(
        select(Chapter.status, func.count(Chapter.id))
        .where(Chapter.novel_id == novel.id)
        .group_by(Chapter.status)
    )
    status_groups = {row[0]: row[1] for row in group_rows.all()}

    total_words = (
        await db.execute(
            select(func.coalesce(func.sum(Chapter.word_count), 0)).where(Chapter.novel_id == novel.id)
        )
    ).scalar_one()

    # 近 7 天写作统计（与 /daily 同数据源、同北京时间口径）
    today = datetime.now(_BEIJING).date()
    since = (today - timedelta(days=6)).strftime("%Y-%m-%d")
    recent = (
        await db.execute(
            select(WritingStat).where(WritingStat.novel_id == novel.id, WritingStat.date >= since)
        )
    ).scalars().all()
    active_days = len({s.date for s in recent})
    recent_words = sum(s.words for s in recent)
    daily_avg = round(recent_words / active_days, 1) if active_days > 0 else 0.0

    has_goal = novel.planned_chapters is not None and novel.planned_words is not None
    projection = None
    projection_hint = None
    if not has_goal:
        projection_hint = "数据积累中"
    elif daily_avg <= 0:
        projection_hint = "日均字速不足"
    else:
        remaining = max(novel.planned_words - total_words, 0)
        days = math.ceil(remaining / daily_avg)
        projection = OverviewProjection(
            remaining_words=remaining,
            days=days,
            finish_date=(today + timedelta(days=days)).isoformat(),
        )

    return OverviewStats(
        status_groups=status_groups,
        total_words=total_words,
        daily_avg_7d=daily_avg,
        projection=projection,
        projection_hint=projection_hint,
    )
