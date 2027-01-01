"""创作存证链服务（批次六 c2，tier-1）：本地 hash 链的入链 / 验链纯逻辑。

hash 拼接格式（写死常量，改动即断旧链，任何调整必须同步迁移历史数据）：

    payload = prev_hash + "|" + str(chapter_id) + "|" + content_sha256 + "|" + created_at_str(created_at)
    hash    = sha256(payload.encode("utf-8")).hexdigest()

- 分隔符显式（HASH_FIELD_SEP = "|"），四要素缺一不可；
- created_at 经 :func:`created_at_str` 归一化为 UTC ISO 字符串——SQLite 存取会把
  aware datetime 读成 naive（snapshot_service._as_utc 同款已知行为），naive 按 UTC
  补齐后 isoformat()，与写入时刻的字符串逐字节一致，verify 重算才成立；
- 链起点 prev_hash = GENESIS_PREV_HASH（64 个 0），每书一条链，seq 从 1 连续递增。

诚实边界（tier-1）：只防"单行篡改/误改"（verify 重算即可发现），**不防"整库
替换"**——攻击者若能整库重写，可以照同一格式造出一条全新的自洽链；**链尾截断
不可检出**（删掉最后几环，剩下的链依然自洽——verify 无法证明"总数就是这么多"）；
**novel_id 不参与 hash**（同用户两本书之间整链搬运后 verify 仍 ok）；tier-2 外部
可信时间戳（RFC-3161）在批次六 c4。

未挂钩的内容写入路径（本轮最小挂接，只有 chapters.update_chapter 的内容变化路径入链）：
- create_chapter（POST 建空章，无 content）
- split_chapter 拆章
- c3 一键排版 apply（chapters.py format_chapter，只落快照+改正文，不入链）
- ai_import.py 的 AI 拆章导入建章（Chapter(content=html)）
- batch.py 的 AI 批量生成 / 润色 / 重写
- ai_factory.py 的正文生成写回
- search.py 的全文替换
- chapter_split.py / chapter_stages.py / nightly.py 夜间管线
- recycle 恢复重建章节
- snapshot 回滚写回正文

并发边界（fail-closed）：append_link 无事务级锁，(novel_id, seq) 唯一约束兜底——
两个并发保存（如两个标签页 / 自动保存与手动保存撞车）抢同一个 seq 时，后到者
commit 撞 IntegrityError → rollback → 重读尾环（seq 已推进）重试，最多
_MAX_APPEND_RETRIES 次；仍失败则抛给调用方（保存主流程的 try/except 兜底）——
**最坏只丢这一环，不会把链撞成重复 seq 的永久坏链**（2027-01-01 独立评审实测
6 并发原为 [1,2,2,2,2,2] 永久 broken_at=2，加约束后降级为丢环）。
"""

import hashlib
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .models import EvidenceChain, utcnow

#: 链起点 prev_hash：64 个 0（每书一条链的第一环 prev_hash 指向它）
GENESIS_PREV_HASH = "0" * 64

#: hash 拼接分隔符（显式写死；四要素 prev_hash|chapter_id|content_sha256|created_at）
HASH_FIELD_SEP = "|"

#: 并发撞 (novel_id, seq) 唯一约束时的重试次数（见模块头注"并发边界"）
_MAX_APPEND_RETRIES = 2


def created_at_str(dt: datetime) -> str:
    """created_at → 确定性字符串（hash 拼接口径）。

    SQLite 读出的 naive datetime 按 UTC 补齐（照 snapshot_service._as_utc 先例）；
    aware 则转到 UTC。这样写入（utcnow() aware）与读回（naive）同一时刻得到
    逐字节相同的字符串，verify 重算才成立（测试 test_created_at_str_* 钉死）。
    """
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).isoformat()


def content_sha256_of(content: str) -> str:
    """章节正文（HTML 原文）的 sha256 hex，UTF-8 字节口径。"""
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def compute_hash(prev_hash: str, chapter_id: int, content_sha256: str, created_at: datetime) -> str:
    """按写死格式重算单环 hash（测试用手工拼 payload 对拍钉死格式）。"""
    payload = HASH_FIELD_SEP.join([prev_hash, str(chapter_id), content_sha256, created_at_str(created_at)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def append_link(db: AsyncSession, novel_id: int, chapter_id: int, content: str) -> EvidenceChain:
    """为一次内容变更追加一环（seq = 尾环 + 1，prev_hash = 尾环 hash 或 genesis）。

    服务内自带 commit（照 snapshot_service.create_snapshot 先例）；调用方须在
    try/except 内调用——存证失败不得影响章节保存主流程。

    并发：见模块头注"并发边界"——(novel_id, seq) 唯一约束兜底，撞约束则 rollback
    重读尾环重试，最多 _MAX_APPEND_RETRIES 次；仍失败抛出（调用方兜底）。

    ⚠️ 副作用：重试路径的 ``db.rollback()`` 会回滚**调用方本 session 的整个事务**并把
    该 session 的 ORM 对象全部 expire。调用方必须已把要保留的改动 commit 掉，且在调用
    之后显式 refresh 自己还要用的 ORM 对象（chapters.update_chapter 的用法，见其中
    "rollback 会 expire" 注释与并发碰撞回归用例）。
    """
    last_err: IntegrityError | None = None
    for _ in range(_MAX_APPEND_RETRIES + 1):
        tail = (
            await db.execute(
                select(EvidenceChain)
                .where(EvidenceChain.novel_id == novel_id)
                .order_by(EvidenceChain.seq.desc())
                .limit(1)
            )
        ).scalars().first()
        now = utcnow()
        csha = content_sha256_of(content)
        prev_hash = tail.hash if tail is not None else GENESIS_PREV_HASH
        link = EvidenceChain(
            novel_id=novel_id,
            chapter_id=chapter_id,
            seq=(tail.seq if tail is not None else 0) + 1,
            content_sha256=csha,
            prev_hash=prev_hash,
            hash=compute_hash(prev_hash, chapter_id, csha, now),
            created_at=now,
        )
        db.add(link)
        try:
            await db.commit()
        except IntegrityError as exc:  # 并发抢到同一 seq：rollback 后重读尾环再试
            last_err = exc
            await db.rollback()
            continue
        await db.refresh(link)
        return link
    assert last_err is not None
    raise last_err


async def verify_chain(db: AsyncSession, novel_id: int) -> dict:
    """服务端重算整条链逐环比对，返回 {ok, broken_at, total}。

    每环三道检查，任一不过 → ok=False 且 broken_at 指向**第一处**断裂环：
    1. seq 连续递增（断号 = 链被动过手脚）；
    2. prev_hash 与上一环 hash 衔接（首环须为 genesis）；
    3. hash 用链上四字段重算复现（content_sha256 / created_at / chapter_id
       任一被改都会在此暴露）。

    空链如实返回 ok=True, total=0（"没有存证记录"本身是合法状态）。
    """
    links = (
        (
            await db.execute(
                select(EvidenceChain)
                .where(EvidenceChain.novel_id == novel_id)
                .order_by(EvidenceChain.seq.asc())
            )
        )
        .scalars()
        .all()
    )
    total = len(links)
    expected_prev = GENESIS_PREV_HASH
    expected_seq = 1
    for link in links:
        if (
            link.seq != expected_seq
            or link.prev_hash != expected_prev
            or compute_hash(link.prev_hash, link.chapter_id, link.content_sha256, link.created_at) != link.hash
        ):
            return {"ok": False, "broken_at": link.seq, "total": total}
        expected_prev = link.hash
        expected_seq += 1
    return {"ok": True, "broken_at": None, "total": total}
