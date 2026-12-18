"""t1-ssrf-guard：出站 URL 守卫（SSRF 审计 5 条共享修复件的判据钉）。

对应 backend/app/url_guard.py（``ensure_public_http_url`` / ``guarded_request``）
与全部用户可控 URL 的接入点（ai / ai_factory / batch / relations / library /
integrations / alist）。

钉死的行为（变异靶点：任何人放松任何一条判据，本文件必红）：

- 判据一（地址判据）：非公网地址一律拒绝——环回 127/8 与 ::1、私网
  10/8·172.16/12·192.168/16·fc00::/7、链路本地 169.254/16·fe80::/10
  （含云元数据端点 169.254.169.254）、组播、未指定、保留、CGNAT 100.64/10、
  IPv4-mapped IPv6（``::ffff:127.0.0.1`` 必须先剥成 IPv4 再判）；
- 判据二（入口判据）：scheme 仅 http/https、主机名非空、localhost 类别名
  （含 ``*.localhost``）拒绝、解析失败 fail-closed；
- 判据三（DNS 判据）：域名解析结果里**任意一条**非公网即拒绝（不能只看第一条）；
- 判据四（重定向判据）：``guarded_request`` 重定向不自动跟随，每一跳重新校验
  （302 → 内网 必须在第二跳发出**前**被拒，只允许第一跳一次外呼）；
- 判据五（缓冲判据）：响应体超过上限拒绝读入（ResponseTooLargeError）；
- 判据六（路由判据）：真实路由在 base_url 非法时返回 400 且**零上游调用**
  （httpx 换成一构造就炸的替身）；保存入口（POST /api/ai/configs、
  PUT /api/integrations）同样拒绝内网/元数据地址，公网地址正常保存；
- 判据七（错误信息卫生）：上游 body 绝不出现在错误文案里——
  deai_signals 只报状态码、_chat_text 的非 200 形状保留状态码前缀。

⏱ 零网络纪律：DNS 一律 monkeypatch ``socket.getaddrinfo``（IP 字面量用例本就
不经过 DNS）；HTTP 一律 httpx.MockTransport。绝不真打外网/内网。
conftest.py 另有一把 autouse 的公网解析桩兜底，本文件所有域名类用例都会
显式再打桩（后打的覆盖先打的），不依赖那把桩的行为。

⚠️ 本容器（dsh-lingxiao）无 fastapi/jwt/pytest：本文件**留待 beidou 镜像内
验证**（``pytest backend/tests/test_outbound_guard.py`` 单文件即可跑）。
"""

import asyncio
import socket
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.url_guard import (
    DEFAULT_MAX_RESPONSE_BYTES,
    MAX_DOWNLOAD_BYTES,
    ResponseTooLargeError,
    UrlGuardError,
    ensure_public_http_url,
    guarded_request,
)

# 期望值硬编码在本文件（本项目铁律：不从实现 import 常量当基准）
_REJECT_PREFIX = "Base URL 校验失败"


# ---------------------------------------------------------------- 判据一/二：字面量判据


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/v1",  # 环回 IPv4
        "http://127.245.12.3/",  # 127/8 高位边界仍在环回段
        "http://10.0.0.5/",  # 私网 A 类
        "http://172.16.0.9/",  # 私网 B 类下界
        "http://172.31.255.254/",  # 私网 B 类上界
        "http://192.168.1.1/",  # 私网 C 类
        "http://169.254.169.254/latest/meta-data/",  # 云元数据端点（链路本地）
        "http://100.64.1.1/",  # CGNAT 共享地址段（RFC 6598）
        "http://0.0.0.0/",  # 未指定地址
        "http://224.0.0.1/",  # 组播
        "http://240.0.0.1/",  # 保留段
        "http://[::1]/",  # 环回 IPv6
        "http://[::ffff:127.0.0.1]/",  # IPv4-mapped IPv6 包着环回
        "http://[::ffff:10.0.0.7]/",  # IPv4-mapped IPv6 包着私网
        "http://[fd00::1]/",  # fc00::/7 唯一本地地址
        "http://[fe80::1]/",  # 链路本地 IPv6
        "http://localhost/",  # localhost 别名（RFC 6761）
        "http://foo.localhost/",  # *.localhost 同理（真实系统解析到环回）
        "ftp://example.com/",  # 非 http/https scheme
        "file:///etc/passwd",  # 本地文件协议
        "javascript:alert(1)",  # 伪协议
        "",  # 空地址
        "    ",  # 全空白
        "http://",  # 缺主机名
        "http://user@127.0.0.1/",  # userinfo 伪装，hostname 仍是环回
        "https://example.com:99999/",  # 端口越界
    ],
)
def test_non_public_or_invalid_urls_are_rejected(url):
    """IP 字面量/别名/协议判据：不经 DNS 就能判的负例，一个都不许放行。"""
    with pytest.raises(UrlGuardError):
        ensure_public_http_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.deepseek.com/v1",
        "http://93.184.216.34/x",  # 公网 IPv4 字面量（不经 DNS，测试零网络）
        "https://[2606:4700:4700::1111]/",  # 公网 IPv6 字面量
        "HTTP://EXAMPLE.COM/",  # 大小写不敏感
    ],
)
def test_public_urls_pass(url, monkeypatch):
    _dns(monkeypatch, "93.184.216.34")  # 域名类用例打桩公网解析
    assert ensure_public_http_url(url)


# ---------------------------------------------------------------- 判据三：DNS 判据


def _dns(monkeypatch, *addresses, exc: Exception | None = None) -> None:
    """把 socket.getaddrinfo 桩成返回 addresses（覆盖 conftest 的公网兜底桩）。"""

    def _fake(host, port, *args, **kwargs):
        if exc is not None:
            raise exc
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, int(port or 0)))
            for addr in addresses
        ]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)


def test_hostname_resolving_to_private_is_rejected(monkeypatch):
    """无辜域名解析到私网地址 → 拒绝（SSRF 经典跳板：DNS 只认名字会漏掉这条）。"""
    _dns(monkeypatch, "192.168.0.7")
    with pytest.raises(UrlGuardError):
        ensure_public_http_url("https://innocent.example/v1")


def test_hostname_with_any_private_record_is_rejected(monkeypatch):
    """公网+私网混合解析结果：任意一条非公网即拒绝，不能只看第一条。"""
    _dns(monkeypatch, "93.184.216.34", "10.9.8.7")
    with pytest.raises(UrlGuardError):
        ensure_public_http_url("https://rebind.example/")


def test_dns_failure_fails_closed(monkeypatch):
    """解析失败一律拒绝（防「检查时解析失败、连接时重新解析成功」的 TOCTOU）。"""
    _dns(monkeypatch, exc=OSError("nameserver down"))
    with pytest.raises(UrlGuardError):
        ensure_public_http_url("https://dns-down.example/")


# ---------------------------------------------------------------- 判据四/五：guarded_request


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_guarded_request_rejects_redirect_to_private_before_second_hop(monkeypatch):
    """302 → 内网：第二跳必须在发出前被拒；全程只允许第一跳一次外呼。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": "http://127.0.0.1/steal"})
        return httpx.Response(200, content=b"stolen-secret-upstream-body")

    with pytest.raises(UrlGuardError) as ei:
        asyncio.run(
            guarded_request(_client(handler), "GET", "http://93.184.216.34/redirect")
        )
    assert len(calls) == 1, "重定向第二跳绝不允许真的发出去"
    assert "stolen-secret-upstream-body" not in str(ei.value), "错误信息不得带上游内容"


def test_guarded_request_follows_redirect_within_public_hosts(monkeypatch):
    """反向对照：公网站点之间的重定向照常手动跟随（不破坏对端正常调用）。"""
    _dns(monkeypatch, "93.184.216.34")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": "/next"})
        return httpx.Response(200, json={"ok": True})

    resp = asyncio.run(guarded_request(_client(handler), "GET", "https://hop.example/start"))
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert len(calls) == 2


def test_guarded_request_caps_response_body(monkeypatch):
    """响应体超过上限拒绝读入——用户指定端点不得用超大响应拖垮进程内存。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 64)

    with pytest.raises(ResponseTooLargeError):
        asyncio.run(
            guarded_request(_client(handler), "GET", "http://93.184.216.34/big", max_bytes=8)
        )


def test_guarded_request_rejects_oversized_declared_content_length(monkeypatch):
    """content-length 预检独立于逐块计数：声明超限但正文很小也必须立刻拒。

    🔴 这个形状钉过一次真缺陷：预检的 raise 曾被自己的 ``except ValueError``
    吞掉（UrlGuardError 就是 ValueError 子类），预检沦为死代码——本用例正文
    只有 8 字节（逐块计数拦不住），只有预检能拦，预检失效时它必红。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 8, headers={"content-length": "1024"})

    with pytest.raises(ResponseTooLargeError):
        asyncio.run(
            guarded_request(_client(handler), "GET", "http://93.184.216.34/big", max_bytes=8)
        )


def test_response_limits_are_declared_for_callers():
    """AList 下载走 256MB 上限、文本接口走 8MB 上限——上限存在且量级正确（防误删）。"""
    assert MAX_DOWNLOAD_BYTES > DEFAULT_MAX_RESPONSE_BYTES
    assert DEFAULT_MAX_RESPONSE_BYTES == 8 * 1024 * 1024


# ---------------------------------------------------------------- 判据六：真实路由零外呼


@pytest.fixture(autouse=True)
def _prepare_db():
    """照 test_sso_disarm 夹具惯例：TestClient 不进 with 块 → lifespan 不跑 → 自建表/清表。"""
    from app.db import Base, SessionLocal, engine

    async def _prepare():
        from sqlalchemy import delete

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                await db.execute(delete(table))
            await db.commit()

    asyncio.run(_prepare())
    yield


def _user_and_token() -> str:
    """建探针用户并签真实 JWT（走仓库既有签发链路），返回 Authorization 头。"""
    from app.db import SessionLocal
    from app.models import User
    from app.security import create_token

    async def _create():
        async with SessionLocal() as db:
            user = User(username="ssrf-probe", password_hash="x", role="author")
            db.add(user)
            await db.commit()
            await db.refresh(user)
            return user.id, user.username

    uid, username = asyncio.run(_create())
    return {"Authorization": f"Bearer {create_token(uid, username)}"}


class _NoOutboundHttpx:
    """替身 httpx：AsyncClient 一构造就炸——守卫失效时让测试立刻红，而不是静默外呼。"""

    def __init__(self):
        self.constructions: list = []

        def _forbidden(*args, **kwargs):
            self.constructions.append(kwargs)
            raise AssertionError("base_url 非法时绝不允许构造出站客户端（守卫必须先拦下）")

        self.AsyncClient = _forbidden
        self.HTTPError = httpx.HTTPError
        self.TimeoutException = httpx.TimeoutException


def _api_client() -> TestClient:
    """路由级 TestClient（与上面 guarded_request 用的 httpx `_client` 是两回事——
    历史上两者同名遮蔽过一次，导致 4 个用例 TypeError，已改名区分）。"""
    return TestClient(app, raise_server_exceptions=False)


def test_test_connection_rejects_loopback_and_makes_no_upstream_call(monkeypatch):
    """审计 F-edba194892 主判据：/api/ai/test 拒绝环回 base_url，且一次外呼都不发。"""
    from app.routers import ai as ai_router

    guard_httpx = _NoOutboundHttpx()
    monkeypatch.setattr(ai_router, "httpx", guard_httpx)
    resp = _api_client().post(
        "/api/ai/test",
        json={"base_url": "http://127.0.0.1:8000/v1", "api_key": "sk-x", "model": "m"},
        headers=_user_and_token(),
    )
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert _REJECT_PREFIX in detail
    assert "127.0.0.1" in detail, "错误信息应点明被拒的主机（这是我们自己的话，不是上游 body）"
    assert guard_httpx.constructions == [], "零外呼：httpx 客户端一次都不许构造"


def test_test_connection_rejects_hostname_resolving_to_private(monkeypatch):
    """域名形态的 base_url 解析到私网 → 同样 400 且零外呼（只看「是不是 IP」会漏这条）。"""
    from app.routers import ai as ai_router

    _dns(monkeypatch, "10.1.2.3")
    guard_httpx = _NoOutboundHttpx()
    monkeypatch.setattr(ai_router, "httpx", guard_httpx)
    resp = _api_client().post(
        "/api/ai/test",
        json={"base_url": "https://looks-fine.example/v1", "api_key": "sk-x", "model": "m"},
        headers=_user_and_token(),
    )
    assert resp.status_code == 400, resp.text
    assert _REJECT_PREFIX in resp.json()["detail"]
    assert guard_httpx.constructions == []


def test_create_config_rejects_metadata_ip(monkeypatch):
    """保存入口（POST /api/ai/configs）拒绝元数据地址——不让危险 URL 进库。"""
    guard_httpx = _NoOutboundHttpx()
    monkeypatch.setattr("app.routers.ai.httpx", guard_httpx)
    resp = _api_client().post(
        "/api/ai/configs",
        json={"name": "探针", "base_url": "http://169.254.169.254/", "api_key": "k"},
        headers=_user_and_token(),
    )
    assert resp.status_code == 400, resp.text
    assert _REJECT_PREFIX in resp.json()["detail"]
    assert guard_httpx.constructions == []


def test_create_config_accepts_public_base_url(monkeypatch):
    """反向对照：公网 base_url 照常保存成功（守卫只拦非公网，不误伤正常用户）。"""
    _dns(monkeypatch, "93.184.216.34")
    resp = _api_client().post(
        "/api/ai/configs",
        json={"name": "正常配置", "base_url": "https://good.example", "api_key": "k"},
        headers=_user_and_token(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["base_url"] == "https://good.example"


def test_update_config_rejects_private_base_url(monkeypatch):
    """改配置入口同样过守卫：把已有配置改成 192.168.x 必须被拒。"""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import AIConfig, User

    headers = _user_and_token()  # 先建探针用户，_seed 里 select(User).one() 才有得选

    async def _seed():
        async with SessionLocal() as db:
            user = (await db.execute(select(User))).scalars().one()
            cfg = AIConfig(user_id=user.id, name="旧配置", base_url="https://ok.example", api_key="k", model="m")
            db.add(cfg)
            await db.commit()
            await db.refresh(cfg)
            return cfg.id

    cfg_id = asyncio.run(_seed())
    guard_httpx = _NoOutboundHttpx()
    monkeypatch.setattr("app.routers.ai.httpx", guard_httpx)
    resp = _api_client().put(
        f"/api/ai/configs/{cfg_id}",
        json={"name": "改坏", "base_url": "http://192.168.0.1/", "api_key": "k"},
        headers=headers,  # 复用同一探针用户的头（再调一次会多建一个用户，归属校验就 404 了）
    )
    assert resp.status_code == 400, resp.text
    assert _REJECT_PREFIX in resp.json()["detail"]
    assert guard_httpx.constructions == []


def test_save_integration_rejects_alist_loopback(monkeypatch):
    """保存集成入口（PUT /api/integrations）拒绝环回 AList 地址（审计 F-04dff08c15）。"""
    guard_httpx = _NoOutboundHttpx()
    monkeypatch.setattr("app.routers.integrations.httpx", guard_httpx)
    resp = _api_client().put(
        "/api/integrations",
        json={"alist_url": "http://127.0.0.1:5244", "alist_username": "u", "alist_password": "p"},
        headers=_user_and_token(),
    )
    assert resp.status_code == 400, resp.text
    assert "AList 地址校验失败" in resp.json()["detail"]
    assert guard_httpx.constructions == []


def test_save_integration_rejects_xuanji_private(monkeypatch):
    """璇玑地址同样在保存入口被拒（私网 C 类）。"""
    guard_httpx = _NoOutboundHttpx()
    monkeypatch.setattr("app.routers.integrations.httpx", guard_httpx)
    resp = _api_client().put(
        "/api/integrations",
        json={"xuanji_url": "http://192.168.10.20:8080"},
        headers=_user_and_token(),
    )
    assert resp.status_code == 400, resp.text
    assert "璇玑地址校验失败" in resp.json()["detail"]


def test_save_integration_accepts_public_urls(monkeypatch):
    """反向对照：公网 AList/璇玑地址照常保存（清空字段也不校验，保持「留空=停用」语义）。"""
    _dns(monkeypatch, "93.184.216.34")
    client = _api_client()
    headers = _user_and_token()  # 只建一次：重复建号会撞 users.username 唯一约束
    resp = client.put(
        "/api/integrations",
        json={"alist_url": "https://alist.good.example", "xuanji_url": "https://xj.good.example"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    # 留空 = 清空/停用，不该被守卫拦下
    resp = client.put("/api/integrations", json={"alist_url": "", "xuanji_url": ""}, headers=headers)
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------- 判据七：错误信息卫生 + AList


def test_deai_raw_completion_reports_status_only(monkeypatch):
    """审计 F-b31d5045a9：非 200 的 RuntimeError 只带状态码，上游 body 一个字都不进详情。"""
    from app import deai_signals

    _dns(monkeypatch, "93.184.216.34")

    class _Resp:
        status_code = 503
        text = "SECRET-UPSTREAM-BODY-do-not-echo"

        def json(self):
            raise ValueError("not json")

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(deai_signals.httpx, "AsyncClient", _Client)
    config = SimpleNamespace(base_url="https://upstream.example", api_key="k")
    with pytest.raises(RuntimeError) as ei:
        asyncio.run(deai_signals._raw_completion(config, {"model": "m"}))
    assert str(ei.value) == "AI 接口返回 503"
    assert "SECRET-UPSTREAM-BODY" not in str(ei.value)


def test_alist_client_rejects_private_base_url(monkeypatch):
    """AList 出站守卫：base_url 指向环回时 login 直接被拒（不碰网络）。"""
    from app.alist import AlistClient, AlistError

    c = AlistClient("http://127.0.0.1:5244", "u", "p")
    with pytest.raises(AlistError) as ei:
        asyncio.run(c.login())
    assert "不允许访问本机或内网地址" in str(ei.value)


def test_alist_get_bytes_rejects_raw_url_pointing_intranet(monkeypatch):
    """AList 返回的 raw_url 指向内网 → 下载前被拒（服务端给的链接也不许盲跟）。"""
    from app.alist import AlistClient, AlistError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"code": 200, "message": "ok", "data": {"token": "tok"}})
        if request.url.path == "/api/fs/get":
            return httpx.Response(
                200,
                json={"code": 200, "message": "ok", "data": {"raw_url": "http://169.254.169.254/latest/meta-data/"}},
            )
        raise AssertionError(f"raw_url 指向内网时绝不该发出这个请求：{request.url}")

    c = AlistClient("https://alist.example.com", "u", "p", transport=httpx.MockTransport(handler))
    with pytest.raises(AlistError) as ei:
        asyncio.run(c.get_bytes("/backup/beidou.zip"))
    assert "169.254.169.254" in str(ei.value)
