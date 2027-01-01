"""外部可信时间戳服务（批次六 c4，tier-2）：RFC-3161 手动选择性盖章 / 锚点指纹 / 回验。

锚点口径（写死常量，改动即与已存档 TSR 的 messageImprint 对不上，任何调整必须迁移历史数据）：

    payload = "|".join(各环 hash 按 seq 升序) + "|" + str(总环数)
    anchor  = sha256(payload.encode("utf-8")).hexdigest()

即 :data:`ANCHOR_FIELD_SEP` 拼接"全链各环 hash 依序"再补一个分隔符与总环数——环数参与
摘要，链尾截断（删掉最后几环）会让锚点变化，这是 tier-1 本地链检不出的那一类篡改在
tier-2 上的补强：**回验时会把存档锚点与「当前链重算的锚点」比对**
（:func:`verify_stamp_against_chain` → ``anchor_matches_current_chain``），链在盖章之后
被增删/改写会立刻在回验里显形。空链按同一公式得 sha256("|0")，但 :func:`seal_chain`
会先拒绝空链（"尚无存证记录"），不会把无意义的锚点送去盖章。

诚实边界（tier-2，写进代码与前端文案，测试钉住对外语义）：
- 免费公共 TSA（默认 freetsa.org，环境变量 BEIDOU_TSA_URL 可换）**可用性不保证**：
  连不上/超时/非 200/拒绝/响应不可解析/响应超过 1 MiB 上限，一律抛 :class:`StampError`
  映射 422，且**不写任何半截状态**（evidence_stamps 无残留行）；本地存证链（c2）完全
  不受影响；
- **只把 anchor_hash 这一个 32 字节指纹发给 TSA**，正文任何内容不出服务器；
- **绝无自动/定时盖章**：只有用户点"时间戳盖章"才走 :func:`seal_chain`
  （L 2027-01-01 拍板"手动选择性盖章"）；
- **盖章前先验链**：:func:`seal_chain` 开头跑 :func:`evidence_service.verify_chain`，
  已断链/被改环的链**拒绝盖章**（422，点名断点 seq）——不为一条坏链出"可信时间戳"背书；
- **不校验 TSA 签名链**：verify 校验的是"存档 TSR 可解析且 messageImprint 与锚点一致"，
  完整 CMS 签名与 TSA 证书链校验未做（需 cryptography 级证书校验，本轮 stdlib 实现
  不承诺）；gen_time 的可信度来自 TSA 背书；
- 回验比对两侧：存档 TSR 的 messageImprint ↔ 落库 anchor_hash（:func:`verify_stamp_token`），
  以及落库 anchor_hash ↔ **当前链重算的锚点**（:func:`verify_stamp_against_chain`）。
  后者能发现"盖章之后链被截断/追加/改写"，但若有人同时改掉 evidence_chain 与
  evidence_stamps 两侧、造出一条与新锚点自洽的链，本机库仍会自洽——tier-2 的防线是
  外部 TSA 那份不可改的存档，不是本机库。
"""

import base64
import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .evidence_service import verify_chain
from .models import EvidenceChain, EvidenceStamp, utcnow
from .tsa_client import (
    MAX_TSR_BYTES,
    TSA_TIMEOUT_SECONDS,
    TsaError,
    parse_ts_response,
    request_timestamp,
)

#: 锚点拼接分隔符（显式写死，与 evidence_service.HASH_FIELD_SEP 同风格）
ANCHOR_FIELD_SEP = "|"

#: 盖章提供方标识（落库 provider 字段，测试钉死）
STAMP_PROVIDER = "rfc3161"

#: tsa_client.parse_ts_response 对 PKIStatus 非 0/1 的中文消息里带"拒绝"二字。
#: 盖章失败要按语义分流（拒绝 ≠ 不可解析），这里只认这一处既有消息，不改 tsa_client。
_REJECT_MARK = "拒绝"


class StampError(Exception):
    """盖章/回验失败（消息为用户可读中文，端点映射 422 或 verify 的 ok=false）。"""


def anchor_hash_of_chain(link_hashes: list[str]) -> str:
    """链上各环 hash 依序 + "|" + 总环数 → sha256 hex（格式见模块头注，测试手工对拍）。"""
    payload = ANCHOR_FIELD_SEP.join(link_hashes) + ANCHOR_FIELD_SEP + str(len(link_hashes))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def chain_hashes(db: AsyncSession, novel_id: int) -> list[str]:
    """按 seq 升序取全链各环 hash（锚点输入）。"""
    rows = (
        await db.execute(
            select(EvidenceChain.hash).where(EvidenceChain.novel_id == novel_id).order_by(EvidenceChain.seq.asc())
        )
    ).scalars().all()
    return list(rows)


async def seal_chain(db: AsyncSession, novel_id: int) -> EvidenceStamp:
    """把当前存证链的锚点指纹送 TSA 盖章，成功后落一行 evidence_stamps。

    手动触发（仅端点调用，无定时器）；失败抛 :class:`StampError`，**不写任何行**——
    行在 TSA 成功且指纹核对通过之后才 add/commit，失败路径连 session.add 都没走到。

    诚实边界：TSA URL 只取部署配置（settings.beidou_tsa_url），不接受用户传入；
    免费 TSA 可用性不保证；只发锚点指纹，正文不出服务器。
    盖章前先 :func:`evidence_service.verify_chain`：已断链/被改环的链**拒绝盖章**
    （StampError → 422 点名断点 seq），不为坏链出"可信时间戳"背书。
    """
    res = await verify_chain(db, novel_id)
    if not res["ok"]:
        raise StampError(
            f"当前存证链校验未通过（断点 seq={res['broken_at']}），请先修复再盖章"
        )
    hashes = await chain_hashes(db, novel_id)
    if not hashes:
        raise StampError("尚无存证记录，无法盖章：请先编辑并保存章节正文生成存证链")
    anchor = anchor_hash_of_chain(hashes)
    tsa_url = settings.beidou_tsa_url
    try:
        tsr = await request_timestamp(anchor, tsa_url, timeout=TSA_TIMEOUT_SECONDS)
    except TsaError as exc:  # 连接/超时/非 200/超限——消息已含"时间戳"
        raise StampError(str(exc)) from exc
    if len(tsr) > MAX_TSR_BYTES:  # 入库前再断言一次长度（客户端已流式限流，双保险）
        raise StampError("时间戳响应超过上限")
    try:
        _status, gen_time, imprint_hex = parse_ts_response(tsr)
    except TsaError as exc:
        detail = str(exc)
        if _REJECT_MARK in detail:  # TSA 明确拒绝（PKIStatus 非 0/1），不是结构不可解析
            raise StampError(detail) from exc
        raise StampError(f"时间戳响应不可解析：{detail}") from exc
    if imprint_hex.lower() != anchor.lower():
        # 恶意/错误 TSA 回了别家指纹的合法 TSR：拒绝落库（落库即变成"盖章成功"的假证据）
        raise StampError("TSA 返回的时间戳指纹与本次锚点指纹不一致，已拒绝落库")
    stamp = EvidenceStamp(
        novel_id=novel_id,
        anchor_hash=anchor,
        tsa_url=tsa_url,
        provider=STAMP_PROVIDER,
        tsr_b64=base64.b64encode(tsr).decode("ascii"),
        gen_time=gen_time,
        created_at=utcnow(),
    )
    db.add(stamp)
    await db.commit()
    await db.refresh(stamp)
    return stamp


async def list_stamps(db: AsyncSession, novel_id: int) -> list[EvidenceStamp]:
    """按盖章先后（id 升序）列出该书的盖章记录（端点只投影元数据，不外泄 tsr_b64 正文）。"""
    rows = (
        await db.execute(select(EvidenceStamp).where(EvidenceStamp.novel_id == novel_id).order_by(EvidenceStamp.id.asc()))
    ).scalars().all()
    return list(rows)


def verify_stamp_token(stamp) -> dict:
    """回验一条存档：TSR 可解析 + messageImprint == 落库锚点指纹。

    纯函数（只读 stamp.tsr_b64 / stamp.anchor_hash，不碰 DB、不联网、不抛异常）——
    返回 ``{ok, gen_time, message}``；gen_time 只在 ok=True 时给出（回验不通过时
    那个时间不可采信），为 UTC ISO 字符串。

    诚实边界：**不校验 TSA 签名链/证书链**，只证明"这份存档 TSR 与锚点指纹匹配"；
    时间本身的可信度来自 TSA 背书（见模块头注）。本函数**不碰当前存证链**——"锚点是否
    仍与当前链一致"由 :func:`verify_stamp_against_chain` 在端点侧补上。
    """
    try:
        tsr = base64.b64decode(stamp.tsr_b64 or "", validate=True)
    except Exception:  # noqa: BLE001  任何 base64 损坏都归为"不可回验"
        return {"ok": False, "gen_time": None, "message": "存档时间戳令牌不是合法 base64，无法回验"}
    try:
        _status, gen_time, imprint_hex = parse_ts_response(tsr)
    except TsaError as exc:
        return {"ok": False, "gen_time": None, "message": f"存档时间戳令牌不可解析：{exc}"}
    if imprint_hex.lower() != (stamp.anchor_hash or "").lower():
        return {
            "ok": False,
            "gen_time": None,
            "message": "存档时间戳的 messageImprint 与锚点指纹不一致：令牌被替换或与本次存证链不匹配",
        }
    iso = gen_time.astimezone(gen_time.tzinfo).isoformat().replace("+00:00", "Z")
    return {
        "ok": True,
        "gen_time": iso,
        "message": (
            "回验通过：存档 TSR 可解析，messageImprint 与锚点指纹一致；"
            "gen_time 的可信度来自 TSA 背书（完整 TSA 签名链校验未做）"
        ),
    }


async def verify_stamp_against_chain(db: AsyncSession, stamp) -> dict:
    """回验一条存档**并把存档锚点与当前链重算的锚点比对**（端点用；DB 只读、不联网）。

    返回 :func:`verify_stamp_token` 的三个键 + 两个新增键：

    - ``anchor_matches_current_chain``：落库 anchor_hash == 当前链重算锚点。链在盖章之后
      被截断/追加/改环 → False（tier-1 的 verify_chain 检不出链尾截断，这里靠"锚点含总环数"
      补上；前端据此显示黄/红并说明"当前链与该次盖章时的链不一致"）；
    - ``current_anchor_hash``：当前链的锚点（空链为 sha256("|0")），供前端并排对照。

    注意 ``ok`` 仍只表示"存档 TSR 可解析且 messageImprint 与落库锚点一致"——链变了不代表
    TSR 是假的，两件事分开报，避免把"链被改"误读成"时间戳是伪造的"。
    """
    result = verify_stamp_token(stamp)
    current = anchor_hash_of_chain(await chain_hashes(db, stamp.novel_id))
    stored = (stamp.anchor_hash or "").lower()
    matches = bool(stored) and current == stored
    if result["ok"] and not matches:
        result["message"] = (
            result["message"]
            + "；但当前存证链与该次盖章时的链不一致（链在盖章后被增删或改写）"
        )
    result["anchor_matches_current_chain"] = matches
    result["current_anchor_hash"] = current
    return result
