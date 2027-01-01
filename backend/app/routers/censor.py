"""发布前敏感词自检的词库 / 白名单管理（批次六 c7）。

路径随既有 settings 路由惯例（``/api/novels/{novel_id}/settings/…``），鉴权随
``get_owned_novel``：未登录 401，别书/不存在 404（不暴露资源存在性）。

- GET    /api/novels/{novel_id}/settings/censor/words            词库列表
- POST   /api/novels/{novel_id}/settings/censor/words            加词（重复 409）
- POST   /api/novels/{novel_id}/settings/censor/words/seed       幂等补种子词（只补缺、不覆盖）
- PUT    /api/novels/{novel_id}/settings/censor/words/{id}       启停 / 改类别
- DELETE /api/novels/{novel_id}/settings/censor/words/{id}       删词
- GET    /api/novels/{novel_id}/settings/censor/whitelist        白名单列表
- POST   /api/novels/{novel_id}/settings/censor/whitelist        加白名单（重复 409）
- DELETE /api/novels/{novel_id}/settings/censor/whitelist/{id}   删白名单

词库语义（见 models.CensorWord 注释）：内置词库里的词 → 该词启停开关；
非内置词 → 自定义词（enabled 才参与检测）。白名单整词豁免，优先于词库与内置词库。

诚实边界：本词库**不是平台确切屏蔽词表**，需长期维护；首轮只给 50–100 条种子词。
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_serializer, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import censor
from ..censor_seed import load_censor_seed, seed_censor_words
from ..db import get_db
from ..deps import get_owned_novel
from ..models import CensorWhitelist, CensorWord, Novel

router = APIRouter(prefix="/api/novels/{novel_id}/settings/censor", tags=["censor"])

#: 内置词库的词 → 类别（内置词的类别不许改判：它是 censor.check 的词表口径）
_BUILTIN_OWNER: dict[str, str] = {w: cat for cat, words in censor.RULES.items() for w in words}

#: 允许的类别：内置类别 + 别名 + 自定义（自定义走 censor.check(custom_words=…) 的 fix 档）
_ALLOWED_CATEGORIES: set[str] = set(censor.CATEGORY_META) | set(censor.CATEGORY_ALIAS) | {"自定义"}


def _ser_dt(dt: datetime) -> str:
    """显式带时区输出（UTC 的 Z 形态），与 evidence 路由同口径：SQLite 读回是 naive UTC。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class WordOut(BaseModel):
    id: int
    word: str
    category: str
    enabled: bool
    #: 该词是否来自内置词库（True = 它是内置词的启停开关，不是新增的词）
    builtin: bool
    created_at: datetime

    @field_serializer("created_at")
    def _ser_created_at(self, dt: datetime) -> str:
        return _ser_dt(dt)


class WordIn(BaseModel):
    word: str = Field(min_length=1, max_length=100)
    category: str = Field(default="", max_length=50)
    enabled: bool = True

    @field_validator("word")
    @classmethod
    def _strip_word(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("词不能为空白")
        return v


class WordUpdate(BaseModel):
    enabled: bool | None = None
    category: str | None = Field(default=None, max_length=50)


class WhitelistOut(BaseModel):
    id: int
    word: str
    created_at: datetime

    @field_serializer("created_at")
    def _ser_created_at(self, dt: datetime) -> str:
        return _ser_dt(dt)


class WhitelistIn(BaseModel):
    word: str = Field(min_length=1, max_length=100)

    @field_validator("word")
    @classmethod
    def _strip_word(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("词不能为空白")
        return v


def _resolve_category(word: str, given: str) -> str:
    """定类别：内置词按内置词库钉死；自定义词必须给合法类别（空 = 自定义）。"""
    if word in _BUILTIN_OWNER:
        return _BUILTIN_OWNER[word]
    cat = (given or "").strip()
    if not cat:
        return "自定义"
    if cat not in _ALLOWED_CATEGORIES:
        raise HTTPException(422, f"未知类别「{cat}」：可用内置类别、别名或「自定义」")
    # 别名归一（色情 → 淫秽色情），与 censor.resolve_category 同口径；自定义保持原样
    return cat if cat == "自定义" else censor.resolve_category(cat)


def _word_out(row: CensorWord) -> WordOut:
    return WordOut(
        id=row.id,
        word=row.word,
        category=row.category,
        enabled=bool(row.enabled),
        builtin=row.word in _BUILTIN_OWNER,
        created_at=row.created_at,
    )


# ---------- 词库 ----------


@router.get("/words", response_model=list[WordOut])
async def list_words(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    """词库列表（按 id 升序，稳定）。空表 = 未灌种子（老书可用 POST .../words/seed 补）。"""
    rows = (
        (
            await db.execute(
                select(CensorWord).where(CensorWord.novel_id == novel.id).order_by(CensorWord.id)
            )
        )
        .scalars()
        .all()
    )
    return [_word_out(r) for r in rows]


@router.post("/words", response_model=WordOut)
async def add_word(
    data: WordIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """加词。重复加同一个词 → 409（不静默复用旧行：重复行会让启停出现二义）。"""
    category = _resolve_category(data.word, data.category)
    item = CensorWord(
        novel_id=novel.id, word=data.word, category=category, enabled=bool(data.enabled)
    )
    db.add(item)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, f"词「{data.word}」已在词库中") from None
    await db.refresh(item)
    return _word_out(item)


@router.post("/words/seed")
async def seed_words(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    """幂等补种子词：只补本书还没有的词，已存在的行（含用户停用的）零改动。"""
    added = await seed_censor_words(db, novel.id)
    rows = (
        (await db.execute(select(CensorWord).where(CensorWord.novel_id == novel.id)))
        .scalars()
        .all()
    )
    return {"added": added, "total": len(rows), "seed_total": len(load_censor_seed())}


@router.put("/words/{word_id}", response_model=WordOut)
async def update_word(
    word_id: int,
    data: WordUpdate,
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    """启停 / 改类别。内置词的类别不许改判（它就是内置词库的词表口径）。"""
    item = await db.get(CensorWord, word_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "词不存在")
    if data.category is not None and data.category.strip():
        if item.word in _BUILTIN_OWNER:
            if data.category != item.category:
                raise HTTPException(422, "内置词库里的词类别不可修改（它是内置词表口径）")
        else:
            item.category = _resolve_category(item.word, data.category)
    if data.enabled is not None:
        item.enabled = bool(data.enabled)
    await db.commit()
    await db.refresh(item)
    return _word_out(item)


@router.delete("/words/{word_id}")
async def delete_word(
    word_id: int, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    item = await db.get(CensorWord, word_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "词不存在")
    await db.delete(item)
    await db.commit()
    return {"ok": True}


# ---------- 白名单 ----------


@router.get("/whitelist", response_model=list[WhitelistOut])
async def list_whitelist(novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)):
    rows = (
        (
            await db.execute(
                select(CensorWhitelist)
                .where(CensorWhitelist.novel_id == novel.id)
                .order_by(CensorWhitelist.id)
            )
        )
        .scalars()
        .all()
    )
    return [WhitelistOut(id=r.id, word=r.word, created_at=r.created_at) for r in rows]


@router.post("/whitelist", response_model=WhitelistOut)
async def add_whitelist(
    data: WhitelistIn, novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """加白名单（整词豁免，优先于词库与内置词库）。重复加 → 409。"""
    item = CensorWhitelist(novel_id=novel.id, word=data.word)
    db.add(item)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, f"「{data.word}」已在白名单中") from None
    await db.refresh(item)
    return WhitelistOut(id=item.id, word=item.word, created_at=item.created_at)


@router.delete("/whitelist/{whitelist_id}")
async def delete_whitelist(
    whitelist_id: int,
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    item = await db.get(CensorWhitelist, whitelist_id)
    if item is None or item.novel_id != novel.id:
        raise HTTPException(404, "白名单条目不存在")
    await db.delete(item)
    await db.commit()
    return {"ok": True}
