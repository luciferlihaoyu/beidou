"""SSO 联邦认证接收端（P1-3）：GET /sso/launch。

接收天宫（Tiangang）签发的短期一次性 JWT，校验通过后按北斗本地登录
机制（HS256 JWT Bearer token，见 security.create_token）建立登录态，
302 跳转首页 "/"。

SSO Launch 协议 v1（固定契约，不得更改）：
- 密钥：环境变量 TIANGONG_SSO_SECRET；未配置 → HTTP 501 {"detail":"SSO 未配置"}
- 端点：GET /sso/launch?token=<jwt>
- JWT：HS256，claims {typ:"sso-launch", sub, username?, role, app:"beidou",
  iat, exp=iat+120, jti}
- 校验顺序：SSO 配置 → token 存在 → 验签+exp（任何失败 → 401
  {"detail":"凭证无效或已过期"}）→ typ==="sso-launch" 且 app==="beidou"
  （否则 401）→ jti 一次性（模块级内存 dict {jti: exp}，命中已存在 → 401，
  顺手清理过期项，TTL 到各自 exp）。
- 通过 → 按北斗自身登录流程同样机制建本地登录态（与 /api/auth/login
  返回的 token 同款：HS256 本地 JWT，前端存 localStorage 后以
  Authorization: Bearer 使用）→ 302 跳转 "/?sso_token=<local_token>"。
- 任何失败不建立登录态。

取舍说明：
- 本地用户自动建档：SSO 首次登录时若本地无对应账号，自动创建
  （password_hash 置不可验证占位符 "!"，verify_password 恒 False，杜绝
  密码登录）；role 仅在天宫声明 admin 时映射为 admin，其余一律 author。
- 账号绑定以外部稳定标识 sub 为准（users.sso_sub，t2-sso-sub-binding）：
  同 sub 复登直接命中；同 username 但 sub 不同 → 401（防撞名接管/串户）；
  存量老用户（sso_sub 为空）首次 SSO 登录回填绑定。
- 已存在用户不更新角色（v1 不做角色同步）。
- token 经 URL query 传递是 302 无响应体下的最小衔接方案；前端拿到后应
  立即用 history.replaceState 清除 URL 中的 sso_token，避免残留历史记录。

P1 加固（审计 F-d62c4146b3）：v2 验签（含同步 JWKS 拉取）经 anyio 丢进
worker 线程，不再阻塞事件循环；未知 kid 短 TTL 负缓存，随机 kid 不再每次
触发外部 JWKS 请求；/sso/launch 按来源 IP 做内存级固定窗口限流（429）。
"""

import logging
import time

import anyio
import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_db
from ..models import User
from ..security import create_token

router = APIRouter(prefix="/sso", tags=["sso"])

logger = logging.getLogger("beidou.sso")

# jti 一次性缓存：{jti: exp_unix}。仅进程内存（v1 单实例足够），
# TTL 各自到 exp；每次使用前清理已过期项，避免误判复用并控制内存上限。
_USED_JTIS: dict[str, int] = {}

_SSO_ALGORITHM = "HS256"

_INVALID_MSG = "凭证无效或已过期"

# ─── v2（EdDSA/JWKS）公钥缓存 ───
# {kid: {"key": PyJWK, "fetched": unix}}；TTL 1 小时，kid 未命中刷新一次。
_JWK_CACHE: dict[str, dict] = {}
_JWK_TTL = 3600

# 未知 kid 负缓存：{kid: 到期 unix}。TTL 内同一未知 kid 不再触发 JWKS
# 刷新——否则随机 kid 的未登录请求每次都是一次外部请求（5s 超时）。
# 只在「确实刷新过一次、刷新后仍找不到该 kid」时登记。
_UNKNOWN_KIDS: dict[str, float] = {}
_UNKNOWN_KID_TTL = 60.0
# 容量上限：随机 kid 不可控，超限即清空重来（负缓存只是省外部请求的
# 优化，丢了不影响验签正确性与安全语义），防止内存被随机 kid 灌爆。
_UNKNOWN_KIDS_MAX = 1024

# ─── /sso/launch 内存级限流（固定窗口，按来源 IP）───
# 该端点未登录即可打，限流是 JWKS 刷新的最后一层兜底（超限 429）。
# 来源只取 request.client.host：不采信 X-Forwarded-For——本服务无「信任
# 反向代理」配置，客户端可任意伪造该头绕过限流（等于没有限流）。若日后
# 部署确在反向代理之后，须在此按可信代理列表来解析。
# 测试环境 TestClient 的 client.host 是 "testclient"。
_LAUNCH_RATE_MAX = 60          # 每窗口最多请求次数（<= 0 关闭限流）
_LAUNCH_RATE_WINDOW = 60.0     # 窗口秒数
_LAUNCH_HITS: dict[str, tuple[int, float]] = {}  # {来源: (窗口内计数, 窗口起始)}
_LAUNCH_HITS_MAX = 4096        # 来源数上限（防内存被大量来源灌爆）
_RATE_LIMIT_MSG = "请求过于频繁，请稍后再试"


def _fetch_jwks_sync(url: str) -> dict:
    """同步拉取 JWKS（由 anyio worker 线程调用，不阻塞事件循环）。"""
    resp = httpx.get(url, timeout=5.0)
    resp.raise_for_status()
    return resp.json()


def _refresh_jwks(now: float) -> None:
    """拉一次 JWKS 并写入公钥缓存（同步；只在 worker 线程里被调用）。"""
    jwks = _fetch_jwks_sync(settings.tiangong_jwks_url)
    for k in jwks.get("keys", []):
        if k.get("kid"):
            _JWK_CACHE[k["kid"]] = {
                "key": jwt.PyJWK.from_dict(k),
                "fetched": now,
            }


def _remember_unknown_kid(kid: str, now: float) -> None:
    """登记未知 kid 的短 TTL 负缓存（顺手清理过期项，超容则清空重来）。"""
    for k in [k for k, exp in _UNKNOWN_KIDS.items() if exp <= now]:
        _UNKNOWN_KIDS.pop(k, None)
    if len(_UNKNOWN_KIDS) >= _UNKNOWN_KIDS_MAX:
        _UNKNOWN_KIDS.clear()
    _UNKNOWN_KIDS[kid] = now + _UNKNOWN_KID_TTL


def _check_launch_rate_limit(request: Request) -> None:
    """按来源 IP 的固定窗口计数限流；超限抛 429（统一文案，不区分票真伪）。"""
    max_hits = _LAUNCH_RATE_MAX
    if max_hits <= 0:  # 逃生口：<=0 关闭限流
        return
    now = time.time()
    host = request.client.host if request.client else "unknown"
    count, window_start = _LAUNCH_HITS.get(host, (0, 0.0))
    if now - window_start >= _LAUNCH_RATE_WINDOW:
        count, window_start = 0, now
    count += 1
    if count > max_hits:
        # 超限请求同样计入窗口：持续轰炸在窗口内一直 429
        _LAUNCH_HITS[host] = (count, window_start)
        raise HTTPException(429, _RATE_LIMIT_MSG)
    if len(_LAUNCH_HITS) >= _LAUNCH_HITS_MAX:
        for k in [k for k, (_, ws) in _LAUNCH_HITS.items() if now - ws >= _LAUNCH_RATE_WINDOW]:
            _LAUNCH_HITS.pop(k, None)
        if len(_LAUNCH_HITS) >= _LAUNCH_HITS_MAX:
            _LAUNCH_HITS.clear()
    _LAUNCH_HITS[host] = (count, window_start)


def _verify_v2(token: str) -> dict:
    """v2 验签：拉天宫 JWKS 按 kid 找 Ed25519 公钥验 EdDSA 票。

    - 缓存命中 kid 直接验；未命中刷新一次再验（轮换容错）。
    - 未知 kid 的票记 60s 负缓存：TTL 内不再重复刷新 JWKS（审计
      F-d62c4146b3：随机 kid 的未登录请求每次都会打一次外部请求）。
    - PyJWT 自动校验 exp；任何失败抛 jwt.PyJWTError（调用方统一 401）。

    ⚠️ 同步函数：由 sso_launch 经 anyio.to_thread.run_sync 在 worker 线程
    调用。httpx 同步拉取 timeout 5s，留在事件循环上会把未登录请求变成
    最长 ~10s 的阻塞源（审计 F-d62c4146b3）。
    """
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise
    kid = header.get("kid")
    alg = header.get("alg")

    # 负缓存键：非字符串 kid 一律不登记（只缓存「刷新过仍找不到」的非空 kid）。
    kid_key = kid if isinstance(kid, str) else ""

    now = time.time()

    def _pick(k: str | None):
        if k and k in _JWK_CACHE and now - _JWK_CACHE[k]["fetched"] < _JWK_TTL:
            return _JWK_CACHE[k]["key"]
        return None

    pyjwk = _pick(kid)
    if pyjwk is None and settings.tiangong_jwks_url:
        # 负缓存命中（TTL 内已确认该 kid 不在 JWKS 中）→ 跳过刷新直接拒。
        if not (kid_key and _UNKNOWN_KIDS.get(kid_key, 0.0) > now):
            _refresh_jwks(now)
            pyjwk = _pick(kid)
            if pyjwk is None and kid_key:
                _remember_unknown_kid(kid_key, now)

    if pyjwk is None:
        raise jwt.InvalidKeyError("kid not found in JWKS")

    if alg != "EdDSA":
        raise jwt.InvalidAlgorithmError(f"unexpected alg {alg}")

    return jwt.decode(token, pyjwk.key, algorithms=["EdDSA"])


def _cleanup_expired_jtis(now: int) -> None:
    """移除已过期（exp <= now）的 jti 记录。"""
    for jti in [j for j, exp in _USED_JTIS.items() if exp <= now]:
        _USED_JTIS.pop(jti, None)


async def _resolve_or_create_user(db: AsyncSession, payload: dict) -> User:
    """按外部稳定标识 sub 绑定本地用户；不存在则自动建档（SSO 免密）。

    绑定规则（t2-sso-sub-binding，防撞名接管/串户）：
    1. 先按 sso_sub == sub 查：命中即用（同外部身份复登）。
    2. 未命中按 username 查：
       - 已有账号且 sso_sub 非空且 ≠ 本次 sub → 401 拒绝（username 撞名但
         属于另一外部身份，绝不允许共享本地账号）；
       - 已有账号且 sso_sub 为空（存量老用户首次 SSO 登录）→ 回填
         sso_sub 完成绑定后使用。
    3. 两者皆无 → 建新号：sso_sub=sub；role 仅在建号时采信 payload（v1
       不做角色同步，已存在用户不更新角色）。
    """
    sub = str(payload.get("sub")).strip()
    # 类型防御：username 可为任意 JSON 类型（如 int/None），统一转 str 后
    # 再规整，避免非字符串调用 .strip() 触发 AttributeError → 500。
    username = str(payload.get("username") or sub).strip()[:64]

    # 1) sub 精确命中（同外部身份复登）
    result = await db.execute(select(User).where(User.sso_sub == sub))
    user = result.scalar_one_or_none()
    if user is not None:
        return user

    # 2) username 命中：撞名判定 / 老用户回填绑定
    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if user is not None:
        if user.sso_sub and user.sso_sub != sub:
            # 同 username 但另一外部身份已绑定该账号 → 401（防串户）
            raise HTTPException(401, _INVALID_MSG)
        # sso_sub 为空（老用户首登）或恰好相等（并发窗口内已被回填）→ 绑定即用
        user.sso_sub = sub
        await db.commit()
        return user

    # 3) 建新号（sso_sub=sub，role 采信 payload，现状保留）
    role = "admin" if payload.get("role") == "admin" else "author"
    user = User(
        username=username,
        # 占位符：verify_password 拆分失败恒为 False，SSO 用户不能走密码登录
        password_hash="!",
        role=role,
        sso_sub=sub,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # 并发首登竞态：同 username 已被其他请求先建（unique 约束）。
        # 按同样绑定规则回查：先 sub 再 username，撞名同样 401，不再 500。
        await db.rollback()
        result = await db.execute(select(User).where(User.sso_sub == sub))
        existing = result.scalar_one_or_none()
        if existing is None:
            result = await db.execute(select(User).where(User.username == username))
            existing = result.scalar_one_or_none()
            if existing is not None and existing.sso_sub and existing.sso_sub != sub:
                # 竞态窗口内 username 被另一外部身份绑定/建走 → 401（防串户）
                raise HTTPException(401, _INVALID_MSG)
        if existing is None:
            # 防御兜底：IntegrityError 只可能来自 username 冲突，此处理论不可达。
            raise HTTPException(500, "SSO 登录态建立失败，请重试")
        return existing
    await db.refresh(user)
    return user


@router.get("/launch")
async def sso_launch(
    request: Request,
    token: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
):
    # 0) 来源限流：未登录可打的端点先计数，超限统一 429（不泄露票是否有效）
    _check_launch_rate_limit(request)

    # 1) SSO 配置：v2（JWKS）与 v1（共享密钥）都未配置 → 501
    if not settings.tiangong_jwks_url and not settings.tiangong_sso_secret:
        return JSONResponse(status_code=501, content={"detail": "SSO 未配置"})

    # 2) token 存在
    if not token:
        raise HTTPException(401, _INVALID_MSG)

    # 3) 验签 + exp：配置了 JWKS（v2）→ 只认 v2 验签；v2 失败（含 JWKS 拉取
    #    网络故障）一律 401 fail-closed，绝不落 v1 共享密钥回退（审计
    #    X-2a3e02b82b：否则持 v1 密钥的攻击者可伪造 HS256 票——v2 处
    #    InvalidAlgorithmError 被吞后经 v1 通道冒充任意本地用户）。仅当
    #    未配置 JWKS 且配置了共享密钥时才允许走 v1 验签（v1 票线格式不变）。
    payload = None
    if settings.tiangong_jwks_url:
        try:
            # _verify_v2 内含同步 httpx 拉 JWKS（timeout 5s）：必须丢进 worker
            # 线程，不能在事件循环上直接调（审计 F-d62c4146b3：未登录的一个请求
            # 即可阻塞事件循环最长约 10s）。
            payload = await anyio.to_thread.run_sync(_verify_v2, token)
        except jwt.PyJWTError as exc:  # 票本身无效（验签/exp/kid 等失败）
            logger.warning("SSO v2 验签失败（无效票，401）：%s", exc)
            raise HTTPException(401, _INVALID_MSG) from exc
        except Exception as exc:  # noqa: BLE001  JWKS 网络故障等，同样 fail-closed
            logger.warning("SSO JWKS 拉取/解析异常（fail-closed，401）：%s", exc)
            raise HTTPException(401, _INVALID_MSG) from exc
    elif settings.tiangong_sso_secret:
        try:
            payload = jwt.decode(token, settings.tiangong_sso_secret, algorithms=[_SSO_ALGORITHM])
        except jwt.PyJWTError:
            raise HTTPException(401, _INVALID_MSG)
    if payload is None:
        raise HTTPException(401, _INVALID_MSG)

    # 4) typ + app 定向校验
    if payload.get("typ") != "sso-launch" or payload.get("app") != "beidou":
        raise HTTPException(401, _INVALID_MSG)

    # 必填 claims：sub / exp / jti / iat（缺失或类型非法视为无效凭证）
    sub = payload.get("sub")
    if sub is None or not str(sub).strip():
        raise HTTPException(401, _INVALID_MSG)
    exp = payload.get("exp")
    jti = payload.get("jti")
    iat = payload.get("iat")
    if (
        not isinstance(exp, int)
        or not isinstance(jti, str)
        or not jti
        or not isinstance(iat, int)
    ):
        raise HTTPException(401, _INVALID_MSG)

    # 5) jti 一次性：先清理过期项，命中已存在 → 401；否则登记（TTL=各自 exp）
    now = int(time.time())
    _cleanup_expired_jtis(now)
    if jti in _USED_JTIS:
        raise HTTPException(401, _INVALID_MSG)
    _USED_JTIS[jti] = exp

    # 6) 建立北斗本地登录态（与 /api/auth/login 同机制：HS256 本地 token）
    user = await _resolve_or_create_user(db, payload)
    local_token = create_token(user.id, user.username)
    return RedirectResponse(url=f"/?sso_token={local_token}", status_code=302)
