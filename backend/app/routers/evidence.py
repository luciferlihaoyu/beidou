"""创作存证链端点（批次六 c2，tier-1）+ 外部可信时间戳端点（批次六 c4，tier-2）。

- GET  /api/novels/{novel_id}/evidence-chain              升序全量链列表；
- GET  /api/novels/{novel_id}/evidence-chain/verify        服务端重算验链 → {ok, broken_at, total}；
- POST /api/novels/{novel_id}/evidence/seal               手动把当前链锚点指纹送 TSA 盖章（c4）；
- GET  /api/novels/{novel_id}/evidence/stamps             盖章记录列表（只元数据，不外泄 tsr_b64）；
- GET  /api/novels/{novel_id}/evidence/anchor             当前链锚点 → {anchor_hash, total}（c4 返工）；
- POST /api/novels/{novel_id}/evidence/stamps/{id}/verify  回验一条存档 → {ok, gen_time, message,
  anchor_matches_current_chain, current_anchor_hash}。

鉴权随 get_owned_novel 现有惯例：未登录 401，别书/不存在 404（不暴露资源存在性）。

诚实边界（tier-1）：verify 只能证明"链内各环自洽、未发现断链或改环"，不能证明
内容真实出自某时刻（tier-2 外部时间戳在批次六 c4）；攻击者整库重写可造自洽新链；
**链尾截断不可检出**（删掉最后几环，剩余链依然自洽）——但若盖章时已存下锚点（含总环数），
回验端点的 ``anchor_matches_current_chain`` 会把它揭出来。

诚实边界（tier-2 / c4）：盖章**只在用户点"时间戳盖章"时手动发生**（L 2027-01-01
拍板），**绝无自动/定时盖章**；免费公共 TSA 可用性不保证，失败返回 422 且不写任何
半截状态（本地存证链不受影响）；只把链锚点指纹（sha256）发给 TSA，正文不出服务器；
盖章前先验链，已断链/被改环的链拒绝盖章（422 点名断点 seq）；回验校验"存档 TSR 可解析
且 messageImprint 与锚点指纹一致"，并把存档锚点与**当前链重算的锚点**比对
（``anchor_matches_current_chain``）——**完整 TSA 签名链与证书链校验未做**，
gen_time 的可信度来自 TSA 背书。
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_serializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import get_owned_novel
from ..evidence_service import verify_chain
from ..evidence_stamp_service import (
    StampError,
    anchor_hash_of_chain,
    chain_hashes,
    list_stamps,
    seal_chain,
    verify_stamp_against_chain,
)
from ..models import Chapter, EvidenceChain, EvidenceStamp, Novel

router = APIRouter(prefix="/api/novels/{novel_id}", tags=["evidence"])


class EvidenceLinkOut(BaseModel):
    seq: int
    chapter_id: int
    chapter_title: str | None  # 章节删除后链行仍留存，此时为 null
    content_sha256: str
    prev_hash: str
    hash: str
    created_at: datetime

    @field_serializer("created_at")
    def _ser_created_at(self, dt: datetime) -> str:
        """显式带时区输出（UTC 的 Z 形态）。

        SQLite 读回的是 naive datetime，实际存的是 UTC（evidence_service.created_at_str
        同口径）。若原样序列化（无时区），前端 `new Date(iso)` 会按**本地时区**解析
        → CST 用户看到的存证时间早 8 小时。存证链的卖点就是"何时写的"，故这里统一
        输出 UTC ISO（带 Z），前端照常转本地时间。
        """
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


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


# ---------- c4：外部可信时间戳（RFC-3161，手动选择性盖章） ----------


def _iso_utc(dt: datetime) -> str:
    """SQLite 读回的 naive datetime 按 UTC 补齐后输出带 Z 的 ISO（与 c2 created_at 同口径）。

    存证/盖章时间是卖点：不带时区的话前端 `new Date(iso)` 会按本地时区解析，
    CST 用户看到的时间会早 8 小时。
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class EvidenceStampOut(BaseModel):
    """盖章记录对外投影：只元数据，**不含 tsr_b64**（令牌正文不外泄，回验走 verify 端点）。"""

    id: int
    anchor_hash: str
    tsa_url: str
    provider: str
    gen_time: datetime
    created_at: datetime

    @field_serializer("gen_time", "created_at")
    def _ser_utc(self, dt: datetime) -> str:
        return _iso_utc(dt)


class EvidenceStampVerifyOut(BaseModel):
    ok: bool
    gen_time: str | None  # 仅在 ok=True 时给出（回验不过时那个时间不可采信）
    message: str
    # 盖章时的锚点是否仍等于**当前链重算的锚点**（链在盖章后被截断/追加/改环 → False）
    anchor_matches_current_chain: bool
    # 当前链锚点（空链为 sha256("|0")），供前端与存档 anchor_hash 并排对照
    current_anchor_hash: str


class EvidenceAnchorOut(BaseModel):
    """当前存证链的锚点指纹与环数（前端盖章前/后并排对照用；不落库、不联网）。"""

    anchor_hash: str
    total: int


@router.get("/evidence/anchor", response_model=EvidenceAnchorOut)
async def get_evidence_anchor(
    novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """当前存证链的锚点指纹与环数（与盖章时落库的 anchor_hash 同公式，前端并排对照用）。

    空链如实返回 sha256("|0") / total=0（锚点公式对空链也成立；盖章仍被 seal 拒绝）。
    """
    hashes = await chain_hashes(db, novel.id)
    return EvidenceAnchorOut(anchor_hash=anchor_hash_of_chain(hashes), total=len(hashes))


@router.post("/evidence/seal", response_model=EvidenceStampOut)
async def seal_evidence_chain(
    novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """手动把当前存证链的锚点指纹送 TSA 盖章（一次一枚，**无任何自动/定时触发**）。

    - 空链 → 422「尚无存证记录」；
    - 存证链自身校验未过（断链/改环）→ 422 点名断点 seq，不为坏链出时间戳背书；
    - TSA 不可用/超时/拒绝/响应不可解析/响应超过 1 MiB 上限/指纹不符 → 422 中文说明，
      **不落任何行**；
    - 成功 → 落 1 行 evidence_stamps 并返回元数据（tsr_b64 不外泄）。
    """
    try:
        stamp = await seal_chain(db, novel.id)
    except StampError as exc:
        raise HTTPException(422, str(exc)) from exc
    return EvidenceStampOut(
        id=stamp.id,
        anchor_hash=stamp.anchor_hash,
        tsa_url=stamp.tsa_url,
        provider=stamp.provider,
        gen_time=stamp.gen_time,
        created_at=stamp.created_at,
    )


@router.get("/evidence/stamps", response_model=list[EvidenceStampOut])
async def get_evidence_stamps(
    novel: Novel = Depends(get_owned_novel), db: AsyncSession = Depends(get_db)
):
    """盖章记录列表（按盖章先后 id 升序）；只给元数据，不外泄令牌正文。"""
    stamps = await list_stamps(db, novel.id)
    return [
        EvidenceStampOut(
            id=s.id,
            anchor_hash=s.anchor_hash,
            tsa_url=s.tsa_url,
            provider=s.provider,
            gen_time=s.gen_time,
            created_at=s.created_at,
        )
        for s in stamps
    ]


@router.post("/evidence/stamps/{stamp_id}/verify", response_model=EvidenceStampVerifyOut)
async def verify_evidence_stamp(
    stamp_id: int,
    novel: Novel = Depends(get_owned_novel),
    db: AsyncSession = Depends(get_db),
):
    """回验一条盖章记录：存档 TSR 可解析 + messageImprint 与落库锚点指纹一致，
    并把存档锚点与**当前链重算的锚点**比对（``anchor_matches_current_chain``）。

    不存在 / 不属于本作品（含别书的 stamp id）一律 404（不暴露存在性）。
    **不校验 TSA 签名链/证书链**——gen_time 的可信度来自 TSA 背书（诚实边界见模块头注）。
    令牌损坏只回 ok=false，不抛 500；链变了只让 anchor_matches_current_chain=false
    （TSR 本身有效与否是另一件事，两者分开报）。
    """
    stamp = (
        await db.execute(
            select(EvidenceStamp).where(EvidenceStamp.id == stamp_id, EvidenceStamp.novel_id == novel.id)
        )
    ).scalars().first()
    if stamp is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "时间戳盖章记录不存在")
    return EvidenceStampVerifyOut(**await verify_stamp_against_chain(db, stamp))
