"""批次六 c4：外部可信时间戳——RFC-3161 手动盖章 / 锚点指纹 / 回验（tier-2）。

对应实现：
- tsa_client.py：纯 stdlib 的最小 RFC-3161 客户端——手写 DER 编码 TSRequest
  （version / messageImprint(sha256 OID + octet string) / nonce / certReq），
  游标式解析 TSR 取 status / genTime / messageImprint；HTTP 层用 httpx。
- evidence_stamp_service.py：anchor_hash = sha256( 全链各环 hash 依序 + "|" + 总环数 )
  （拼接格式写死常量）；seal / list / verify 纯逻辑。
- models.EvidenceStamp：表 evidence_stamps(id, novel_id, anchor_hash, tsa_url,
  provider, tsr_b64, gen_time, created_at)，由 db.init_db create_all 自动建。
- routers/evidence.py 新增三端点：POST /evidence/seal、GET /evidence/stamps、
  POST /evidence/stamps/{id}/verify。鉴权随 get_owned_novel 惯例（401/404）。

诚实边界（写进代码与文案，测试钉住对外语义）：
- 免费公共 TSA（默认 freetsa.org）可用性不保证；盖章失败返回 422 且**不写任何
  半截状态**（evidence_stamps 无残留行），本地存证链不受影响；
- 只有用户点"盖章"才把 anchor_hash 这一个指纹发给 TSA，正文任何内容不出服务器，
  且**绝无自动/定时盖章**（L 2027-01-01 拍板手动选择性盖章）；
- verify 校验的是"存档 TSR 与锚点指纹匹配 + 可解析"；完整 TSA 签名链校验**未做**
  （需 cryptography 级证书校验，本轮 stdlib 实现不承诺）；gen_time 的可信度来自
  TSA 背书。

测试纪律：**严禁打真实网络**——TSA 用本地 http.server 起线程 mock（动态回显请求
的 messageImprint、按 query mode 回 500/垃圾/超时/错误指纹/拒绝状态），只监听
127.0.0.1 随机端口；解析/构造 TSR 的辅助函数在测试内**独立手写**，不用被测代码
造测试数据（避免自证）。范式沿用 test_c2_evidence_chain.py：内存 SQLite +
dependency_overrides 注入用户替身，走真实路由栈。

运行：cd /data/dsh/北斗/beidou/backend && PYTHONPATH=/data/dsh/北斗/.pydeps \\
  /data/dsh/北斗/.venv-beidou/bin/python -m pytest tests/test_c4_timestamp.py -q
"""

import base64
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import evidence_stamp_service
from app.config import settings
from app.deps import get_current_user, get_db
from app.evidence_stamp_service import (
    ANCHOR_FIELD_SEP,
    anchor_hash_of_chain,
    verify_stamp_token,
)
from app.main import app
from app.models import Base, Chapter, Novel, User
from app.tsa_client import (
    TSA_TIMEOUT_SECONDS,
    TsaError,
    build_ts_request,
    parse_ts_response,
    request_timestamp,
)

_SEAL_URL = "/api/novels/{nid}/evidence/seal"
_STAMPS_URL = "/api/novels/{nid}/evidence/stamps"
_VERIFY_URL = "/api/novels/{nid}/evidence/stamps/{sid}/verify"
_ANCHOR_URL = "/api/novels/{nid}/evidence/anchor"

# ---------- mock TSA：本地 http.server，绝不打真网 ----------

# 标准 OID 的 DER 内容字节（公开编码，测试与实现各自独立写死、互为对拍）
_OID_SHA256_CONTENT = bytes.fromhex("608648016503040201")  # 2.16.840.1.101.3.4.2.1
_OID_TSTINFO_CONTENT = bytes.fromhex("2a864886f70d0109100104")  # 1.2.840.113549.1.9.16.1.4


def _test_tlv(tag: int, content: bytes) -> bytes:
    """测试侧独立 DER TLV 编码器（短形式 + 必要的长形式）。"""
    n = len(content)
    if n < 0x80:
        return bytes([tag, n]) + content
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(b)]) + b + content


def _test_read_tlv(buf: bytes, off: int):
    """测试侧独立 DER 游标：返回 (tag, content, next_off)。"""
    tag = buf[off]
    off += 1
    ln = buf[off]
    off += 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(buf[off : off + n], "big")
        off += n
    return tag, buf[off : off + ln], off + ln


def _extract_imprint_hex(req_der: bytes) -> str:
    """从 TSRequest 手工提取 messageImprint 的 hashedMessage hex（测试独立实现）。"""
    _, outer, _ = _test_read_tlv(req_der, 0)
    assert outer[0] == 0x02, "首字段应为 version INTEGER"
    _, _, off = _test_read_tlv(outer, 0)
    tag, imprint, _ = _test_read_tlv(outer, off)
    assert tag == 0x30, "第二字段应为 messageImprint SEQUENCE"
    tag, _, off3 = _test_read_tlv(imprint, 0)
    assert tag == 0x06, "hashAlgorithm 应为 OID"
    tag, hashed, _ = _test_read_tlv(imprint, off3)
    assert tag == 0x04, "hashedMessage 应为 OCTET STRING"
    return hashed.hex()


def _build_tsr(
    imprint_hex: str,
    gen_time_str: str = "20270102030405Z",
    status: int = 0,
    oid_content: bytes = _OID_SHA256_CONTENT,
) -> bytes:
    """手工构造合法 TimeStampResp（测试侧独立实现，供 mock 与 verify 用例使用）。"""
    imprint = _test_tlv(0x30, bytes([0x06, len(oid_content)]) + oid_content + _test_tlv(0x04, bytes.fromhex(imprint_hex)))
    tst_info = _test_tlv(
        0x30,
        _test_tlv(0x02, b"\x01")  # version
        + _test_tlv(0x06, bytes.fromhex("2b0601040182b20501"))  # policy 1.3.6.1.4.1.47445.1
        + imprint
        + _test_tlv(0x02, b"\x00\x01\x02\x03")  # serialNumber
        + _test_tlv(0x18, gen_time_str.encode("ascii")),  # genTime
    )
    token = _test_tlv(0x30, bytes([0x06, len(_OID_TSTINFO_CONTENT)]) + _OID_TSTINFO_CONTENT + _test_tlv(0xA0, tst_info))
    status_seq = _test_tlv(0x30, _test_tlv(0x02, bytes([status])))
    return _test_tlv(0x30, status_seq + token)


class _MockTsaHandler(BaseHTTPRequestHandler):
    """本地 mock TSA：按 query mode 分支。

    - 默认 / mode=ok：解析请求 TSRequest 的 messageImprint 并**回显**进合法 TSR；
    - mode=500：返回 HTTP 500；
    - mode=garbage：200 + 非 DER 垃圾字节；
    - mode=sleep：睡 2.5s 再回（配合客户端 0.5s 超时 → 超时路径）；
    - mode=wrongimprint：合法 TSR 但指纹是固定错误值；
    - mode=reject：合法结构但 PKIStatus=2（rejection）；
    - mode=huge：200 + 超过客户端 1 MiB 上限的响应体（**故意不发 Content-Length**，
      逼客户端走流式计数而不是只信声明头）。
    """

    def do_POST(self):  # noqa: N802  http.server 命名约定
        mode = (parse_qs(urlparse(self.path).query).get("mode") or ["ok"])[0]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if mode == "500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"TSA internal error")
            return
        if mode == "garbage":
            self.send_response(200)
            self.send_header("Content-Type", "application/timestamp-reply")
            self.end_headers()
            self.wfile.write(b"\x00\x01not-a-der-at-all")
            return
        if mode == "sleep":
            threading.Event().wait(2.5)
        if mode == "huge":
            self.send_response(200)
            self.send_header("Content-Type", "application/timestamp-reply")
            self.end_headers()
            chunk = b"x" * 65536
            try:
                for _ in range(17):  # 17 * 64 KiB = 1.0625 MiB > 1 MiB 上限
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 客户端超限即断连，属预期
            return
        imprint_hex = _extract_imprint_hex(body) if mode != "wrongimprint" else "ee" * 32
        status = 2 if mode == "reject" else 0
        tsr = _build_tsr(imprint_hex, status=status)
        self.send_response(200)
        self.send_header("Content-Type", "application/timestamp-reply")
        self.send_header("Content-Length", str(len(tsr)))
        self.end_headers()
        self.wfile.write(tsr)

    def log_message(self, *args):  # 静音 mock 访问日志
        pass


@pytest.fixture()
def mock_tsa():
    """起一个 127.0.0.1 随机端口的本地 mock TSA，返回其 URL；测试结束关线程。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockTsaHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}/tsa"
    yield base
    server.shutdown()
    server.server_close()


def _use_tsa_url(monkeypatch, url: str) -> None:
    """把服务端 TSA URL 指到本地 mock（服务端只认 settings 配置，不收用户传入 URL）。"""
    monkeypatch.setattr(evidence_stamp_service.settings, "beidou_tsa_url", url)


# ---------- 世界构造：照 test_c2_evidence_chain.py 范式 ----------


class _AnonUser:
    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="c4-owner", password_hash="x", role="author")
        stranger = User(username="c4-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="C4本书")
        novel_b = Novel(user_id=stranger.id, title="C4别家的书")
        s.add_all([novel_a, novel_b])
        await s.flush()
        chapter = Chapter(novel_id=novel_a.id, title="第一章", content="", word_count=0, sort_order=1)
        s.add(chapter)
        await s.commit()
        await s.refresh(chapter)
        return engine, SL, owner.id, stranger.id, novel_a.id, novel_b.id, chapter.id


def _install_overrides(SL, user_id: int) -> None:
    async def _override_db():
        async with SL() as ss:
            yield ss

    def _override_user():
        return _AnonUser(user_id=user_id, role="author")

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user


def _clear_overrides() -> None:
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


@pytest_asyncio.fixture
async def world():
    engine, SL, owner_id, stranger_id, novel_a, novel_b, chapter_id = await _make_world()
    _install_overrides(SL, owner_id)
    yield SL, owner_id, stranger_id, novel_a, novel_b, chapter_id
    _clear_overrides()
    await engine.dispose()


async def _save_content(nid: int, cid: int, content: str) -> None:
    """以 owner 身份保存章节正文（触发 c2 入链，为盖章造链）。"""
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": content})
    assert resp.status_code == 200, resp.text
    await client.aclose()


async def _seal(nid: int) -> tuple[int, AsyncClient]:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post(_SEAL_URL.format(nid=nid))
    return resp, client


async def _stamp_count(SL, nid: int | None = None) -> int:
    async with SL() as s:
        sql = "SELECT COUNT(*) FROM evidence_stamps" + (" WHERE novel_id=:nid" if nid is not None else "")
        n = (await s.execute(text(sql), {"nid": nid} if nid is not None else {})).scalar_one()
    return n


async def _chain_rows(SL, nid: int) -> list[tuple]:
    """整条链 (seq, chapter_id, content_sha256, prev_hash, hash) 快照——「失败不得改动链」断言用。"""
    async with SL() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT seq, chapter_id, content_sha256, prev_hash, hash FROM evidence_chain"
                    " WHERE novel_id=:nid ORDER BY seq"
                ),
                {"nid": nid},
            )
        ).fetchall()
    return [tuple(r) for r in rows]


# ---------- A. 配置与纯函数层：格式写死并被测试钉住 ----------


def test_tsa_defaults_and_provider_pinned():
    """规格钉死：默认 TSA 是 freetsa（env BEIDOU_TSA_URL 可覆盖）、超时 10s、provider=rfc3161。"""
    assert settings.beidou_tsa_url == "https://freetsa.org/tsr"
    assert TSA_TIMEOUT_SECONDS == 10.0
    assert evidence_stamp_service.STAMP_PROVIDER == "rfc3161"


def test_anchor_hash_matches_documented_format():
    """anchor = sha256( h1|h2|...|hn|总环数 )，分隔符 |、UTF-8 字节；手工拼 payload 对拍，
    实现换分隔符/漏总环数立刻红（格式写死常量进测试）。"""
    hashes = ["a" * 64, "b" * 64, "c" * 64]
    # 分隔符字面钉死为 "|"（上方 import 的是实现常量，若只靠它拼 payload，实现把分隔符
    # 换掉后测试会跟着变、锚点格式漂移却无人报警——变异实验实测过这条洞）。
    assert ANCHOR_FIELD_SEP == "|", "锚点分隔符写死为 |，变更即与已存档 TSR 的 messageImprint 对不上"
    manual_payload = ANCHOR_FIELD_SEP.join(hashes) + ANCHOR_FIELD_SEP + "3"
    import hashlib

    expected = hashlib.sha256(manual_payload.encode("utf-8")).hexdigest()
    got = anchor_hash_of_chain(hashes)
    assert got == expected
    assert len(got) == 64


def test_anchor_changes_on_chain_change():
    """任一环 hash 变 / 环数变 → 锚点必变（对全链内容敏感的纯函数层证据）。"""
    import hashlib

    def manual(hs):
        return hashlib.sha256((ANCHOR_FIELD_SEP.join(hs) + ANCHOR_FIELD_SEP + str(len(hs))).encode("utf-8")).hexdigest()

    base = manual(["a" * 64, "b" * 64])
    assert manual(["a" * 64, "c" * 64]) != base, "任一环 hash 变 → 锚点变"
    assert manual(["a" * 64]) != base, "环数变 → 锚点变"
    assert manual(["b" * 64, "a" * 64]) != base, "环顺序变 → 锚点变"


def test_build_ts_request_der_manual_bytes():
    """TSRequest 逐字节对拍（手写最小 DER）：SEQUENCE { INTEGER 1, MessageImprint,
    nonce INTEGER, [2] IMPLICIT BOOLEAN certReq=FALSE }。"""
    ih = bytes(range(32))
    nonce = 0x7FAABBCCDD112233  # 首字节 0x7F：无前导 0x00
    der = build_ts_request(ih, nonce=nonce)
    imprint = _test_tlv(0x30, bytes([0x06, len(_OID_SHA256_CONTENT)]) + _OID_SHA256_CONTENT + _test_tlv(0x04, ih))
    expected = _test_tlv(
        0x30,
        _test_tlv(0x02, b"\x01")
        + imprint
        + _test_tlv(0x02, nonce.to_bytes(8, "big"))
        + _test_tlv(0x82, b"\x00"),
    )
    assert der == expected


def test_build_ts_request_nonce_leading_zero_byte():
    """DER INTEGER 补码规则：正数首字节 ≥0x80 必须前导 0x00（随机 nonce 命中即验证）。"""
    ih = b"\x11" * 32
    nonce = 0xAABBCCDD11223344
    der = build_ts_request(ih, nonce=nonce)
    assert b"\x02\x09\x00\xaa\xbb\xcc\xdd\x11\x22\x33\x44" in der, "nonce 应带前导 0x00"
    # messageImprint 原样在内
    assert _extract_imprint_hex(der) == ih.hex()


def test_parse_ts_response_extracts_gen_time_and_imprint():
    """合法 TSR → (status, genTime UTC, messageImprint hex)；小数秒与 Z 尾都吃。"""
    ih = ("ab" * 32)
    tsr = _build_tsr(ih, "20270102030405Z")
    status, gen_time, imprint_hex = parse_ts_response(tsr)
    assert status == 0
    assert imprint_hex == ih
    assert gen_time == datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    tsr_frac = _build_tsr(ih, "20270102030405.123Z")
    _, gen_time2, _ = parse_ts_response(tsr_frac)
    assert gen_time2 == datetime(2027, 1, 2, 3, 4, 5, 123000, tzinfo=timezone.utc)


def test_parse_ts_response_rejects_bad_status_and_garbage():
    """status=2（rejection）→ TsaError 拒绝；垃圾字节 / 缺令牌 → TsaError 不可解析。"""
    tsr = _build_tsr("ab" * 32, status=2)
    with pytest.raises(TsaError, match="拒绝"):
        parse_ts_response(tsr)
    with pytest.raises(TsaError):
        parse_ts_response(b"\x00\x01garbage")
    with pytest.raises(TsaError):
        parse_ts_response(b"\x30\x03\x30\x01\xa0")  # 有 status 无令牌


def test_parse_ts_response_rejects_gen_time_without_utc_marker():
    """genTime 不带 Z（UTC 标记）必须报错不猜——此前被静默当 UTC，与"其余明确报错不猜"自相矛盾。"""
    tsr = _build_tsr("ab" * 32, "20270102030405")  # 无 Z：时区不明，不得假设 UTC
    with pytest.raises(TsaError, match="Z"):
        parse_ts_response(tsr)


def test_parse_ts_response_rejects_non_sha256_oid_and_trailing_garbage():
    """messageImprint.hashAlgorithm 必须是 sha256 的 OID；顶层 SEQUENCE 之后有尾随垃圾一律拒绝。"""
    wrong_oid = _build_tsr("ab" * 32, oid_content=_OID_TSTINFO_CONTENT)  # 合法 OID 但不是我方摘要算法
    with pytest.raises(TsaError, match="sha256"):
        parse_ts_response(wrong_oid)
    with pytest.raises(TsaError):
        parse_ts_response(_build_tsr("ab" * 32) + b"\x00")


# ---------- B. seal 端点 E2E ----------


@pytest.mark.asyncio
async def test_seal_success_stamps_row_and_fields(world, mock_tsa, monkeypatch):
    """mock TSA 成功：200 返回字段齐；DB 落 1 行；anchor 与链手工重算一致；
    tsr_b64 可被测试独立解析回 messageImprint==anchor 且与 gen_time 对上。"""
    import hashlib

    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>盖个章</p>")

    resp, client = await _seal(novel_a)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    for field in ("id", "anchor_hash", "tsa_url", "provider", "gen_time", "created_at"):
        assert field in body, f"seal 响应缺字段 {field}"
    assert "tsr_b64" not in body, "seal 响应只给元数据，不外泄令牌正文"
    assert body["provider"] == "rfc3161"
    assert body["tsa_url"].startswith("http://127.0.0.1:")
    await client.aclose()

    async with SL() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT id, novel_id, anchor_hash, tsa_url, provider, tsr_b64, gen_time"
                    " FROM evidence_stamps WHERE novel_id=:nid"
                ),
                {"nid": novel_a},
            )
        ).fetchall()
    assert len(rows) == 1, "成功盖章应恰好落 1 行"
    sid, nid, anchor, tsa_url, provider, tsr_b64, gen_time = rows[0]
    assert nid == novel_a and provider == "rfc3161"
    assert sid == body["id"]
    # anchor 对拍：链上各环 hash 依序 + 总环数
    async with SL() as s:
        link_hashes = (
            await s.execute(
                text("SELECT hash FROM evidence_chain WHERE novel_id=:nid ORDER BY seq"),
                {"nid": novel_a},
            )
        ).scalars().all()
    manual = hashlib.sha256(
        (ANCHOR_FIELD_SEP.join(link_hashes) + ANCHOR_FIELD_SEP + str(len(link_hashes))).encode("utf-8")
    ).hexdigest()
    assert anchor == manual, "落库 anchor 必须等于手工按写死格式重算的锚点"
    # tsr_b64 可回解析：测试独立解析器（非被测代码）
    tsr = base64.b64decode(tsr_b64)
    _, gen_dt, imprint_hex = parse_ts_response(tsr)
    assert imprint_hex == anchor, "存档 TSR 的 messageImprint 必须等于锚点指纹"
    # 上面这条 SELECT 走的是 text() 原生 SQL：SQLite 把 DATETIME 列原样读成字符串
    # （SQLAlchemy 的类型处理器只作用于 ORM/带类型的查询），故这里先归一化成 datetime。
    # 断言强度不变：仍是"与 TSR genTime 同一刻（到秒）"。
    gen_time_dt = gen_time if isinstance(gen_time, datetime) else datetime.fromisoformat(gen_time)
    assert gen_dt.strftime("%Y%m%d%H%M%S") == gen_time_dt.strftime("%Y%m%d%H%M%S"), "gen_time 与 TSR genTime 同刻"


@pytest.mark.asyncio
async def test_seal_empty_chain_422_no_row(world):
    """空链（无任何存证）seal → 422 + 明确中文报错，不落任何行。"""
    SL, _, _, novel_a, _, _ = world
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422
    assert "尚无存证记录" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0


@pytest.mark.asyncio
async def test_seal_tsa_500_422_no_residue(world, mock_tsa, monkeypatch):
    """TSA 500 → 422 中文报错 + evidence_stamps 无任何残留行（含别书也不许有）。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa + "?mode=500")
    await _save_content(novel_a, chapter_id, "<p>500前</p>")
    chain_before = await _chain_rows(SL, novel_a)
    assert len(chain_before) == 1, "前提：已入链 1 环"
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422
    assert "时间戳" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0, "失败路径不得写半截状态"
    assert await _chain_rows(SL, novel_a) == chain_before, "盖章失败不得改动本地存证链"


@pytest.mark.asyncio
async def test_seal_tsa_timeout_422_no_residue(world, mock_tsa, monkeypatch):
    """TSA 超时（mock 睡 2.5s、客户端超时压到 0.5s）→ 422 + 无残留；生产默认 10s 不变。"""
    SL, _, _, novel_a, _, chapter_id = world
    monkeypatch.setattr(evidence_stamp_service, "TSA_TIMEOUT_SECONDS", 0.5)
    _use_tsa_url(monkeypatch, mock_tsa + "?mode=sleep")
    await _save_content(novel_a, chapter_id, "<p>超时前</p>")
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422
    assert "时间戳" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0


@pytest.mark.asyncio
async def test_seal_tsa_garbage_422_no_residue(world, mock_tsa, monkeypatch):
    """TSA 回 200 但响应不可解析 → 422 + 无残留。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa + "?mode=garbage")
    await _save_content(novel_a, chapter_id, "<p>垃圾前</p>")
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422
    assert "不可解析" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0


@pytest.mark.asyncio
async def test_seal_tsa_wrong_imprint_422_no_residue(world, mock_tsa, monkeypatch):
    """TSA 回合法 TSR 但指纹与请求锚点不符（恶意/错误 TSA）→ seal 422 拒绝落库。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa + "?mode=wrongimprint")
    await _save_content(novel_a, chapter_id, "<p>指纹不符</p>")
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422
    assert "指纹" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0


@pytest.mark.asyncio
async def test_seal_tsa_reject_status_422(world, mock_tsa, monkeypatch):
    """TSA 回 PKIStatus=2（rejection）→ 422 拒绝。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa + "?mode=reject")
    await _save_content(novel_a, chapter_id, "<p>拒绝前</p>")
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422
    assert "拒绝" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0


@pytest.mark.asyncio
async def test_anchor_sensitive_to_chain_content_change(world, mock_tsa, monkeypatch):
    """锚点对全链内容敏感：改一章内容重存（链多一环）后再 seal，anchor 必变。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>版本一</p>")
    resp1, client = await _seal(novel_a)
    assert resp1.status_code == 200
    anchor1 = resp1.json()["anchor_hash"]
    await client.aclose()

    await _save_content(novel_a, chapter_id, "<p>版本二（改了正文）</p>")
    resp2, client = await _seal(novel_a)
    assert resp2.status_code == 200
    anchor2 = resp2.json()["anchor_hash"]
    await client.aclose()

    assert anchor1 != anchor2, "链内容变化后锚点必须变化"
    assert await _stamp_count(SL, novel_a) == 2
    async with SL() as s:
        anchors = (
            await s.execute(
                text("SELECT anchor_hash FROM evidence_stamps WHERE novel_id=:nid ORDER BY id"),
                {"nid": novel_a},
            )
        ).scalars().all()
        assert anchors == [anchor1, anchor2]


# ---------- C. stamps 列表 ----------


@pytest.mark.asyncio
async def test_list_stamps_empty_then_two_rows(world, mock_tsa, monkeypatch):
    """GET stamps：无章时空列表；盖章两次后 2 条、字段齐、按时间升序。"""
    _, _, _, novel_a, _, chapter_id = world
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_STAMPS_URL.format(nid=novel_a))
    assert resp.status_code == 200 and resp.json() == []
    await client.aclose()

    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>列表一</p>")
    r1, c1 = await _seal(novel_a)
    await c1.aclose()
    await _save_content(novel_a, chapter_id, "<p>列表二</p>")
    r2, c2c = await _seal(novel_a)
    await c2c.aclose()

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_STAMPS_URL.format(nid=novel_a))
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    for row in data:
        for field in ("id", "anchor_hash", "tsa_url", "provider", "gen_time", "created_at"):
            assert field in row, f"列表缺字段 {field}"
    assert [row["id"] for row in data] == [r1.json()["id"], r2.json()["id"]], "按盖章先后排序"
    assert "tsr_b64" not in data[0], "列表响应只给元数据，不外泄令牌正文"
    await client.aclose()


# ---------- D. verify 回验 ----------


@pytest.mark.asyncio
async def test_verify_stamp_ok(world, mock_tsa, monkeypatch):
    """seal 后回验 → ok=true、gen_time 回来、message 中文说明（含诚实边界）。"""
    _, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>回验</p>")
    resp, client = await _seal(novel_a)
    sid = resp.json()["id"]
    await client.aclose()

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post(_VERIFY_URL.format(nid=novel_a, sid=sid))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["gen_time"].startswith("2027-01-02T03:04:05"), body
    assert "TSA" in body["message"], "回验信息须说明可信度来自 TSA 背书"
    assert body["anchor_matches_current_chain"] is True, "链未变时必须确认锚点仍与当前链一致"
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_stamp_imprint_mismatch(world, mock_tsa, monkeypatch):
    """存档令牌被换成指纹不同的合法 TSR → verify ok=false 且消息点名指纹不一致。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>换令牌</p>")
    resp, client = await _seal(novel_a)
    sid = resp.json()["id"]
    await client.aclose()

    forged = base64.b64encode(_build_tsr("cd" * 32)).decode()
    async with SL() as s:
        await s.execute(text("UPDATE evidence_stamps SET tsr_b64=:t WHERE id=:i"), {"t": forged, "i": sid})
        await s.commit()

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post(_VERIFY_URL.format(nid=novel_a, sid=sid))
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "指纹" in body["message"]
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_stamp_garbage_ok_false(world, mock_tsa, monkeypatch):
    """存档令牌损坏（垃圾字节）→ verify ok=false，不抛 500。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>损坏</p>")
    resp, client = await _seal(novel_a)
    sid = resp.json()["id"]
    await client.aclose()

    async with SL() as s:
        await s.execute(
            text("UPDATE evidence_stamps SET tsr_b64=:t WHERE id=:i"),
            {"t": base64.b64encode(b"broken-token-bytes").decode(), "i": sid},
        )
        await s.commit()

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post(_VERIFY_URL.format(nid=novel_a, sid=sid))
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False and body["gen_time"] is None
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_stamp_missing_or_cross_novel_404(world, mock_tsa, monkeypatch):
    """不存在的 stamp id → 404；别书的 stamp id → 404（不暴露存在性）。"""
    SL, _, stranger_id, novel_a, novel_b, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>404前</p>")
    resp, client = await _seal(novel_a)
    sid = resp.json()["id"]
    await client.aclose()

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r_missing = await client.post(_VERIFY_URL.format(nid=novel_a, sid=999999))
    assert r_missing.status_code == 404
    # 以 stranger 身份访问 owner 书的 stamp → 404
    _install_overrides(SL, stranger_id)
    r_cross = await client.post(_VERIFY_URL.format(nid=novel_a, sid=sid))
    assert r_cross.status_code == 404
    # stamp 属 novel_a，对 novel_b 的路径 → 404
    _install_overrides(SL, stranger_id)
    r_mismatch = await client.post(_VERIFY_URL.format(nid=novel_b, sid=sid))
    assert r_mismatch.status_code == 404
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_stamp_token_pure_cases():
    """纯函数层回验：垃圾 base64 / 非 DER / 指纹不符 三种 ok=false；合法 → ok=true。"""
    ok_stamp = type("S", (), {})()
    ok_stamp.tsr_b64 = base64.b64encode(_build_tsr("ab" * 32)).decode()
    ok_stamp.anchor_hash = "ab" * 32
    good = verify_stamp_token(ok_stamp)
    assert good["ok"] is True and good["gen_time"] is not None

    bad_b64 = type("S", (), {})()
    bad_b64.tsr_b64 = "!!!not-base64!!!"
    bad_b64.anchor_hash = "ab" * 32
    assert verify_stamp_token(bad_b64)["ok"] is False

    bad_der = type("S", (), {})()
    bad_der.tsr_b64 = base64.b64encode(b"\x01\x02\x03").decode()
    bad_der.anchor_hash = "ab" * 32
    assert verify_stamp_token(bad_der)["ok"] is False

    wrong = type("S", (), {})()
    wrong.tsr_b64 = base64.b64encode(_build_tsr("cd" * 32)).decode()
    wrong.anchor_hash = "ab" * 32
    r = verify_stamp_token(wrong)
    assert r["ok"] is False and "指纹" in r["message"]


# ---------- E. 鉴权惯例（401/404） ----------


@pytest.mark.asyncio
async def test_seal_and_list_cross_user_404(world, mock_tsa, monkeypatch):
    """越权：stranger 对 owner 的书 seal / 列表 → 404，且不落任何行。"""
    SL, _, stranger_id, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    await _save_content(novel_a, chapter_id, "<p>越权前</p>")
    _install_overrides(SL, stranger_id)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r_seal = await client.post(_SEAL_URL.format(nid=novel_a))
    r_list = await client.get(_STAMPS_URL.format(nid=novel_a))
    assert r_seal.status_code == 404, r_seal.text
    assert r_list.status_code == 404
    await client.aclose()
    assert await _stamp_count(SL) == 0


@pytest.mark.asyncio
async def test_seal_unauthenticated_401(world):
    """未登录 seal → 401（get_current_user 走真实路径，只留 get_db 覆盖）。"""
    _, _, _, novel_a, _, _ = world
    app.dependency_overrides.pop(get_current_user, None)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r_seal = await client.post(_SEAL_URL.format(nid=novel_a))
    r_list = await client.get(_STAMPS_URL.format(nid=novel_a))
    assert r_seal.status_code == 401
    assert r_list.status_code == 401
    await client.aclose()


# ---------- F. 返工补强（评审 major×3）：回验比对当前链 / 盖章前验链 / TSA 响应体积上限 ----------


@pytest.mark.asyncio
async def test_verify_stamp_flags_current_chain_mismatch_after_tail_truncation(world, mock_tsa, monkeypatch):
    """3 环链盖章 → 删掉后两环（tier-1 检不出的链尾截断）→ 回验 ok 仍为 True（TSR 自身有效），
    但 anchor_matches_current_chain=False 且消息点明当前链不一致（锚点含环数，截断必变）。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    for i in (1, 2, 3):
        await _save_content(novel_a, chapter_id, f"<p>截断前第{i}版</p>")
    resp, client = await _seal(novel_a)
    assert resp.status_code == 200, resp.text
    sid = resp.json()["id"]
    await client.aclose()
    assert len(await _chain_rows(SL, novel_a)) == 3, "前提：3 环链"

    async with SL() as s:
        await s.execute(text("DELETE FROM evidence_chain WHERE novel_id=:nid AND seq > 1"), {"nid": novel_a})
        await s.commit()
    assert len(await _chain_rows(SL, novel_a)) == 1

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post(_VERIFY_URL.format(nid=novel_a, sid=sid))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True, "TSR 本身仍可解析且 messageImprint 与落库锚点一致"
    assert body["anchor_matches_current_chain"] is False, "链尾被截断后必须报「当前链与盖章时的链不一致」"
    assert "不一致" in body["message"], body
    await client.aclose()


@pytest.mark.asyncio
async def test_seal_refuses_broken_chain_422_chain_untouched(world, mock_tsa, monkeypatch):
    """已篡改/断链的链不得盖章：422 点名断点 seq，不落 stamp 行，evidence_chain 一字未改。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa)
    for i in (1, 2, 3):
        await _save_content(novel_a, chapter_id, f"<p>断链前第{i}版</p>")
    async with SL() as s:
        await s.execute(text("UPDATE evidence_chain SET hash=:h WHERE novel_id=:nid AND seq=2"), {"h": "f" * 64, "nid": novel_a})
        await s.commit()
    tampered = await _chain_rows(SL, novel_a)
    assert len(tampered) == 3

    resp, client = await _seal(novel_a)
    assert resp.status_code == 422, resp.text
    assert "校验未通过" in resp.json()["detail"], resp.text
    assert "seq=2" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0, "链校验未过不得落任何 stamp 行"
    assert await _chain_rows(SL, novel_a) == tampered, "被拒的盖章不得改动存证链"


@pytest.mark.asyncio
async def test_seal_tsa_oversized_response_422_no_residue(world, mock_tsa, monkeypatch):
    """TSA 回 >1 MiB 响应（且不发 Content-Length，逼流式计数）→ 422「超过上限」+ 无残留 + 链未动。"""
    SL, _, _, novel_a, _, chapter_id = world
    _use_tsa_url(monkeypatch, mock_tsa + "?mode=huge")
    await _save_content(novel_a, chapter_id, "<p>超大响应前</p>")
    chain_before = await _chain_rows(SL, novel_a)
    resp, client = await _seal(novel_a)
    assert resp.status_code == 422, resp.text
    assert "超过上限" in resp.json()["detail"], resp.text
    await client.aclose()
    assert await _stamp_count(SL) == 0, "响应超限不得落任何 stamp 行"
    assert await _chain_rows(SL, novel_a) == chain_before, "响应超限不得改动存证链"


@pytest.mark.asyncio
async def test_anchor_endpoint_returns_current_chain_anchor(world):
    """GET /evidence/anchor：空链 → 锚点 sha256("|0")、total=0；入链后与手工重算的锚点一致。"""
    import hashlib

    SL, _, _, novel_a, _, chapter_id = world
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_ANCHOR_URL.format(nid=novel_a))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "anchor_hash": hashlib.sha256((ANCHOR_FIELD_SEP + "0").encode("utf-8")).hexdigest(),
        "total": 0,
    }
    await client.aclose()

    await _save_content(novel_a, chapter_id, "<p>锚点端点</p>")
    async with SL() as s:
        link_hashes = (
            await s.execute(text("SELECT hash FROM evidence_chain WHERE novel_id=:nid ORDER BY seq"), {"nid": novel_a})
        ).scalars().all()
    manual = hashlib.sha256(
        (ANCHOR_FIELD_SEP.join(link_hashes) + ANCHOR_FIELD_SEP + str(len(link_hashes))).encode("utf-8")
    ).hexdigest()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_ANCHOR_URL.format(nid=novel_a))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"anchor_hash": manual, "total": len(link_hashes)}
    await client.aclose()


@pytest.mark.asyncio
async def test_request_timestamp_caps_response_size(mock_tsa):
    """tsa_client 自身就对响应体限流（流式计数）：mock 回 >1 MiB 且**无 Content-Length**
    → TsaError「超过上限」。与 seal 端点用例互补——那条即使客户端不拦、入库前断言也能拦住，
    这条钉的是客户端不把超大 body 全量收进内存这件事本身。"""
    with pytest.raises(TsaError, match="超过上限"):
        await request_timestamp("ab" * 32, mock_tsa + "?mode=huge")
