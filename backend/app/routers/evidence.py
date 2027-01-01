"""创作存证链端点（批次六 c2，tier-1）。

- GET /api/novels/{novel_id}/evidence-chain      升序全量链列表；
- GET /api/novels/{novel_id}/evidence-chain/verify 服务端重算验链 → {ok, broken_at, total}。

鉴权随 get_owned_novel 现有惯例：未登录 401，别书/不存在 404（不暴露资源存在性）。

诚实边界（tier-1）：verify 只能证明"链未被单行篡改"，不能证明内容真实出自某时刻
（tier-2 外部时间戳在批次六 c4）；攻击者整库重写可造自洽新链，tier-1 不防。
"""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import get_owned_novel
from ..evidence_service import verify_chain
from ..models import Chapter, EvidenceChain, Novel

router = APIRouter(prefix="/api/novels/{novel_id}", tags=["evidence"])


class EvidenceLinkOut(BaseModel):
    seq: int
    chapter_id: int
    chapter_title: str | None  # 章节删除后链行仍留存，此时为 null
    content_sha256: str
    prev_hash: str
    hash: str
    created_at: datetime


class EvidenceVerifyOut(BaseModel):
    ok: bool
    broken_at: int | None
    total: int


@router.get("/evidence-chain", response_model=list[EvidenceLinkOut])
async def list_evidence_chain(
    novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """升序全量链列表（seq/chapter_id/章节标题/时间/指纹）。

    chapter_title 一次性 JOIN 回填（章数 <500 全量映射即可，与 chapters._ordered_with_numbers
    同口径）；章节已删除的链行标题为 null——链行因"故意不建 FK"而不随章销毁。
    """
    links = (
        (
            await db.execute(
                select(EvidenceChain).where(EvidenceChain.novel_id == novel.id).order_by(EvidenceChain.seq.asc())
            )
        )
        .scalars()
        .all()
    )
    titles: dict[int, str | None] = {}
    if links:
        rows = (
            await db.execute(select(Chapter.id, Chapter.title).where(Chapter.novel_id == novel.id))
        ).all()
        titles = {cid: title for cid, title in rows}
    return [
        EvidenceLinkOut(
            seq=link.seq,
            chapter_id=link.chapter_id,
            chapter_title=titles.get(link.chapter_id),
            content_sha256=link.content_sha256,
            prev_hash=link.prev_hash,
            hash=link.hash,
            created_at=link.created_at,
        )
        for link in links
    ]


@router.get("/evidence-chain/verify", response_model=EvidenceVerifyOut)
async def verify_evidence_chain(
    novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """重算整条链逐环比对：prev_hash 衔接 + seq 连续 + hash 复现。

    空链如实返回 ok=True / total=0（"没有存证记录"是合法状态，不是错误）。
    """
    return EvidenceVerifyOut(**await verify_chain(db, novel.id))
