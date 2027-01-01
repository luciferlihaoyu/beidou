"""RFC-3161 时间戳客户端（批次六 c4，tier-2）：纯 stdlib 的最小 DER 实现。

只做三件事，刻意不引入 cryptography 依赖（仓库 venv 虽有 cryptography 51.0.1，
但本层要的结构极小——TSRequest 编码与 TSR 的 genTime/messageImprint 提取——
手写 TLV 逐字节可控、测试可逐字节对拍，依赖反而让"最小实现"变重）：

1. :func:`build_ts_request` — 编码 TSRequest（RFC 3161 §2.4.1）::

       TSRequest ::= SEQUENCE {
           version        INTEGER { v1(1) },
           messageImprint MessageImprint,      -- SEQUENCE { OID sha256, OCTET STRING }
           nonce          INTEGER OPTIONAL,    -- 随机 64bit，防重放
           certReq        [2] IMPLICIT BOOLEAN DEFAULT FALSE }

2. :func:`parse_ts_response` — 游标式解析 TimeStampResp（RFC 3161 §2.4.2），
   取 PKIStatus（仅接受 0=accepted / 1=grantedWithMods）、genTime（GeneralizedTime，
   **必须是 UTC（以 Z 结尾）**，其余形式报错不猜）、messageImprint.hashedMessage（hex；
   hashAlgorithm 必须是 sha256 的 OID），顶层 SEQUENCE 之后不许有尾随数据。

3. :func:`request_timestamp` — HTTP 层（httpx）：POST application/timestamp-query
   到配置的 TSA URL，10s **总时长**上限（asyncio.timeout，含建连+读完响应）；
   响应体流式读取并计数，**超过 :data:`MAX_TSR_BYTES`（1 MiB）立即中止**（不把超大
   body 全量收进内存，照 url_guard._read_capped 先例）；连接失败/超时/非 200/
   超限/不可解析一律抛 :class:`TsaError`，由端点映射 422。

诚实边界（tier-2）：
- **只发锚点指纹**（anchor_hash 的 32 字节摘要）——正文任何内容不出服务器；
- **不校验 TSA 签名链**：本模块不验证 TimeStampToken 内的 CMS 签名与 TSA 证书链
  （完整校验需 cryptography/ASN.1 深度解析，本轮明确声明未做）；verify 层校验的
  是"存档 TSR 可解析且 messageImprint 与锚点一致"，gen_time 的可信度来自 TSA 背书；
- **未核响应 nonce**（RFC 3161 建议项）：mock 与免费 TSA 的 nonce 行为不一，本轮
  以 messageImprint 核对为准，nonce 核对留待后续升级；
- **SSRF 口径**：TSA URL 只来自部署环境变量 BEIDOU_TSA_URL（部署者控制），端点
  不接受用户传入 URL，故不经 url_guard 的公网校验（照 alist.py 用户配置内网
  服务的先例）；测试用本地 http.server mock（127.0.0.1 随机端口），不打真网。
"""

import asyncio
import secrets
from datetime import datetime, timezone

import httpx

#: 生产默认超时（秒）。规格写死 10s；测试经 evidence_stamp_service 引用本值以便压短。
#: 该值是**总时长**上限（建连+发送+读完响应），不只是单次读超时。
TSA_TIMEOUT_SECONDS = 10.0

#: 响应体上限（字节）：正常 TSR 只有数 KB；1 MiB 足够容纳常见令牌，同时防恶意/异常
#: TSA 把任意大的 body 灌进内存（流式计数，超限即中止；声明头超限同样直接拒）。
MAX_TSR_BYTES = 1024 * 1024

#: sha256 的 DER OID（2.16.840.1.101.3.4.2.1）TLV 字节：06 09 60 86 48 01 65 03 04 02 01。
#: 手写常量（OID 编码规则固定），与测试侧独立常量互为对拍。
_SHA256_OID_TLV = bytes.fromhex("0609608648016503040201")

#: 同一 OID 的**内容**字节（不含 tag/length），解析侧核对 hashAlgorithm 用
_SHA256_OID_CONTENT = _SHA256_OID_TLV[2:]

#: id-ct-TSTInfo（1.2.840.113549.1.9.16.1.4）的 OID **内容**字节（不含 tag/length），
#: 用于核对 TimeStampToken 的 contentType。
_TSTINFO_OID_CONTENT = bytes.fromhex("2a864886f70d0109100104")

#: RFC 3161 允许的"成功"PKIStatus：0=accepted、1=grantedWithMods（都算盖到了章）。
_OK_STATUSES = (0, 1)

#: RFC 3161 的 MIME 类型（请求侧）
_TS_QUERY_CONTENT_TYPE = "application/timestamp-query"


class TsaError(Exception):
    """TSA 交互失败（连接/超时/非200/拒绝/不可解析）。消息为用户可读中文。"""


def _der_tlv(tag: int, content: bytes) -> bytes:
    """DER TLV 编码：短形式长度 <0x80，长形式按字节序（本实现只产这两种）。"""
    n = len(content)
    if n < 0x80:
        return bytes([tag, n]) + content
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(b)]) + b + content


def _der_integer(n: int) -> bytes:
    """DER INTEGER：正数按最小字节，首字节 ≥0x80 必须前导 0x00（补码规则）。"""
    b = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return _der_tlv(0x02, b)


def build_ts_request(message_imprint: bytes, nonce: int | None = None) -> bytes:
    """编码 TSRequest（见模块 docstring 的 ASN.1）。message_imprint 即锚点摘要 32 字节。"""
    if nonce is None:
        nonce = int.from_bytes(secrets.token_bytes(8), "big")
    imprint = _der_tlv(0x30, _SHA256_OID_TLV + _der_tlv(0x04, message_imprint))
    body = (
        _der_integer(1)  # version = v1
        + imprint
        + _der_integer(nonce)
        + _der_tlv(0x82, b"\x00")  # certReq [2] IMPLICIT BOOLEAN = FALSE
    )
    return _der_tlv(0x30, body)


def _der_read(buf: bytes, off: int) -> tuple[int, bytes, int]:
    """游标读一个 TLV，返回 (tag, content, next_off)；越界/非法长度抛 TsaError。"""
    if off + 2 > len(buf):
        raise TsaError("DER 结构提前结束")
    tag = buf[off]
    off += 1
    ln = buf[off]
    off += 1
    if ln & 0x80:
        n = ln & 0x7F
        if n == 0 or off + n > len(buf):
            raise TsaError("DER 长度字段非法")
        ln = int.from_bytes(buf[off : off + n], "big")
        off += n
    if off + ln > len(buf):
        raise TsaError("DER 内容越界")
    return tag, buf[off : off + ln], off + ln


def _parse_generalized_time(raw: str) -> datetime:
    """GeneralizedTime（YYYYMMDDHHMMSS[.fff]Z）→ UTC datetime。

    只支持以 Z 结尾（免费公共 TSA 的实际行为）；**不带 Z 或带 +hh'mm' 偏移一律报错
    不猜**——此前"不带 Z 静默当 UTC"与注释里"其余明确报错不猜"自相矛盾，已改为 fail-closed。
    """
    body = raw.strip()
    if not body.endswith("Z"):
        raise TsaError(f"genTime 缺少 UTC 标记 Z（其余时区形式不猜）：{raw!r}")
    body = body[:-1]
    micro = 0
    if "." in body:
        body, _, frac = body.partition(".")
        micro = int(frac[:6].ljust(6, "0"))
    if len(body) != 14 or not body.isdigit():
        raise TsaError(f"genTime 格式不支持：{raw!r}")
    return datetime(
        int(body[0:4]), int(body[4:6]), int(body[6:8]),
        int(body[8:10]), int(body[10:12]), int(body[12:14]), micro, tzinfo=timezone.utc,
    )


def parse_ts_response(der: bytes) -> tuple[int, datetime, str]:
    """解析 TimeStampResp → (status, genTime UTC, messageImprint hex)。

    status 仅接受 0/1（其余按"TSA 拒绝"抛 TsaError）；令牌必须为 id-ct-TSTInfo
    的 ContentInfo；genTime / messageImprint 缺任一即视为不可解析。
    """
    try:
        raw_der = bytes(der)
        tag, outer, end = _der_read(raw_der, 0)
        if tag != 0x30:
            raise TsaError("响应顶层不是 SEQUENCE，不是合法 TSR")
        if end != len(raw_der):
            raise TsaError("响应顶层 SEQUENCE 之后有尾随数据，不是合法 TSR")
        tag, status_seq, off = _der_read(outer, 0)
        if tag != 0x30:
            raise TsaError("响应缺少 PKIStatusInfo")
        tag, status_int, _ = _der_read(status_seq, 0)
        if tag != 0x02 or len(status_int) == 0:
            raise TsaError("PKIStatus 不是 INTEGER")
        status = int.from_bytes(status_int, "big", signed=True)
        if status not in _OK_STATUSES:
            raise TsaError(f"TSA 拒绝盖章（PKIStatus={status}）")
        tag, token, _ = _der_read(outer, off)
        if tag != 0x30:
            raise TsaError("响应缺少时间戳令牌")
        tag, oid, off2 = _der_read(token, 0)
        if tag != 0x06 or oid != _TSTINFO_OID_CONTENT:
            raise TsaError("令牌类型不是 TSTInfo")
        tag, explicit, _ = _der_read(token, off2)
        if tag != 0xA0:
            raise TsaError("ContentInfo.content 不是 [0] EXPLICIT")
        tag, tst, _ = _der_read(explicit, 0)
        if tag != 0x30:
            raise TsaError("TSTInfo 不是 SEQUENCE")
        gen_time: datetime | None = None
        imprint_hex: str | None = None
        o = 0
        while o < len(tst):
            tag, content, o = _der_read(tst, o)
            if tag == 0x18 and gen_time is None:
                gen_time = _parse_generalized_time(content.decode("ascii", errors="strict"))
            elif tag == 0x30 and imprint_hex is None:
                # MessageImprint = SEQUENCE { hashAlgorithm OID, hashedMessage OCTET STRING }
                t_oid, oid_content, off3 = _der_read(content, 0)
                if t_oid != 0x06:
                    raise TsaError("messageImprint.hashAlgorithm 不是 OID")
                if oid_content != _SHA256_OID_CONTENT:
                    raise TsaError("messageImprint.hashAlgorithm 不是 sha256，暂不支持其他摘要算法")
                t3, hashed, end3 = _der_read(content, off3)
                if t3 != 0x04:
                    raise TsaError("messageImprint.hashedMessage 不是 OCTET STRING")
                if end3 != len(content):
                    raise TsaError("messageImprint 之后有尾随数据")
                imprint_hex = hashed.hex()
        if gen_time is None or imprint_hex is None:
            raise TsaError("令牌缺少 genTime 或 messageImprint")
        return status, gen_time, imprint_hex
    except TsaError:
        raise
    except UnicodeDecodeError as exc:
        raise TsaError("genTime 不是 ASCII，响应不可解析") from exc
    except Exception as exc:  # noqa: BLE001  任何结构意外都归为"不可解析"
        raise TsaError(f"响应 DER 结构无法解析（{type(exc).__name__}）") from exc


async def _post_ts_query(tsa_url: str, der: bytes, timeout: float, transport) -> bytes:
    """发 TSRequest 并**流式**读回 TSR，超过 :data:`MAX_TSR_BYTES` 立即中止。

    不用 `resp.content`（那是全量进内存）：逐 chunk 累加计数，超限即抛（连接随
    `async with` 退出关闭）。声明头 Content-Length 超限时先拒，省掉白读的流量。
    """
    headers = {"Content-Type": _TS_QUERY_CONTENT_TYPE}
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        async with client.stream("POST", tsa_url, content=der, headers=headers) as resp:
            if resp.status_code != 200:
                raise TsaError(f"时间戳服务器返回非 200 状态（HTTP {resp.status_code}）")
            declared = resp.headers.get("content-length")
            if declared:
                try:
                    declared_bytes = int(declared)
                except ValueError:
                    declared_bytes = None  # 声明头不是数字就只靠流式计数兜底
                if declared_bytes is not None and declared_bytes > MAX_TSR_BYTES:
                    raise TsaError("时间戳响应超过上限")
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_TSR_BYTES:
                    raise TsaError("时间戳响应超过上限")
    return bytes(buf)


async def request_timestamp(
    anchor_hash_hex: str,
    tsa_url: str,
    *,
    timeout: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bytes:
    """把锚点指纹送 TSA，返回原始 TSR 字节（供存档 tsr_b64）。

    失败路径（连接失败/超时/非 200/响应超限）一律 TsaError；transport 参数照
    alist.py 先例仅供依赖注入（生产为 None 走真实网络；测试用本地 mock server，
    不走真网）。timeout 是**总时长**上限（asyncio.timeout 包住整次交互）。
    """
    try:
        digest = bytes.fromhex(anchor_hash_hex)
    except ValueError as exc:
        raise TsaError("锚点指纹不是合法 hex") from exc
    der = build_ts_request(digest)
    timeout_s = timeout or TSA_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(timeout_s):
            return await _post_ts_query(tsa_url, der, timeout_s, transport)
    except TimeoutError as exc:  # asyncio.timeout 到期（总时长超限）
        raise TsaError(f"时间戳服务器连接失败或超时（总时长超过 {timeout_s:g}s）") from exc
    except httpx.HTTPError as exc:
        raise TsaError(f"时间戳服务器连接失败或超时（{type(exc).__name__}）") from exc
