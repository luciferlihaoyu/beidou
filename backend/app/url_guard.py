"""出站 URL 守卫（SSRF 防护）——服务端对用户可控 URL 发请求前的统一校验。

对应安全审计 5 条 SSRF 发现的共享修复件
（F-b31d5045a9 / F-edba194892 / F-949fb92f63 / X-31d2229198 / F-04dff08c15）：

- ``ensure_public_http_url()``：只允许 http/https；主机名非空；用
  ``socket.getaddrinfo`` 解析出**所有**地址，任意一个是非公网地址即拒绝
  （环回 / 私网 / 链路本地 / 组播 / 未指定 / 保留 / CGNAT / IPv4-mapped IPv6，
  mapped 会先剥成 IPv4 再判）。解析失败一律拒绝（fail-closed）。
- ``guarded_request()``：真正发请求前再跑一遍上面的校验；**逐跳**复核重定向
  （``follow_redirects=False`` 后手动跟随，每一跳都重新校验），并给缓冲进内存的
  响应体设上限，防被用户指定的端点用超大响应拖垮进程。

为什么单独成模块：审计要求「保存时校验 + 每次抓取前复核 + 所有路由共用同一份判据」。
判据复制多份就是下一个漏洞（见 docs 里 u0a 的教训）。

设计取舍：
- 解析失败 = 拒绝：解析不了的域名本来也连不上，但若放行则给了「检查时解析失败、
  连接时重新解析成功」的 TOCTOU 口子，所以这里 fail-closed；
- 校验要解析 DNS（阻塞），异步路径统一走 ``ensure_public_http_url_async``，
  丢线程池做，不占事件循环；
- 只用标准库 + 现有 httpx，不引入新三方依赖。
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "MAX_DOWNLOAD_BYTES",
    "ResponseTooLargeError",
    "UrlGuardError",
    "ensure_public_http_url",
    "ensure_public_http_url_async",
    "guarded_request",
    "is_public_address",
]

#: 文本/JSON 类接口的默认响应缓冲上限（字节）。这些接口的正常响应都是小 JSON。
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
#: 用户配置的网盘（AList）文件下载上限：单个用户备份 zip 的合理上界。
#: 超过即报错而不是把整个响应读进内存（审计 F-04dff08c15：响应体无上限）。
MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024

#: 共享地址空间 100.64.0.0/10（RFC 6598，运营商级 NAT）：不是公网地址，
#: 但不同 Python 版本的 is_private/is_global 口径有差异，显式再判一次。
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")

#: 明显的本机别名（RFC 6761 等）。解析也会把它们指到环回，这里先挡一道，
#: 连 DNS 都不必问。
_BLOCKED_HOST_ALIASES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "localhost4",
        "localhost4.localdomain4",
        "localhost6",
        "localhost6.localdomain6",
        "ip6-localhost",
        "ip6-loopback",
    }
)


class UrlGuardError(ValueError):
    """URL 未通过出站守卫（scheme/主机名/解析到非公网地址/响应超限）。"""


class ResponseTooLargeError(UrlGuardError):
    """上游响应体超过缓冲上限（拒绝继续读，避免拖垮进程内存）。"""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """单个地址是否为「公网可路由」地址。

    判据不是只靠 ``is_global``（某些版本对组播返回 True），而是显式排除
    环回 / 私网 / 链路本地 / 组播 / 未指定 / 保留 / 站点本地 / CGNAT，
    最后仍要求 ``is_global``。IPv6 的 IPv4-mapped / 6to4 会先剥出内嵌的
    IPv4 再递归判断（否则 ``::ffff:127.0.0.1`` 会被当成普通 IPv6 漏过）。
    """
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:
            return _is_public_ip(mapped)
        embedded = ip.sixtofour
        if embedded is not None and not _is_public_ip(embedded):
            return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
    ):
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_V4:
        return False
    return bool(ip.is_global)


def is_public_address(address: str) -> bool:
    """字符串形式的地址是否公网可路由（解析失败返回 False）。"""
    try:
        return _is_public_ip(ipaddress.ip_address(str(address).strip()))
    except ValueError:
        return False


def ensure_public_http_url(url: str) -> str:
    """校验 ``url`` 可以安全地让服务端去请求；通过则原样返回（strip 后）。

    拒绝：非 http/https、空地址/空主机名、端口非法、localhost 类别名、
    带作用域的 IPv6、解析失败、解析出的**任意**地址不是公网地址。
    """
    raw = str(url or "").strip()
    if not raw:
        raise UrlGuardError("接口地址为空")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise UrlGuardError("接口地址格式无效") from exc
    if parsed.scheme.lower() not in ("http", "https"):
        raise UrlGuardError("接口地址仅支持 http/https")
    host = (parsed.hostname or "").strip()
    if not host:
        raise UrlGuardError("接口地址缺少主机名")
    try:
        parsed.port
    except ValueError as exc:
        raise UrlGuardError("接口地址端口无效") from exc
    host_l = host.lower().rstrip(".")
    if host_l in _BLOCKED_HOST_ALIASES or host_l.endswith(".localhost"):
        raise UrlGuardError(f"不允许访问本机或内网地址：{host}")
    if "%" in host:
        raise UrlGuardError(f"不允许带作用域的地址：{host}")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_ip(literal):
            raise UrlGuardError(f"不允许访问本机或内网地址：{host}")
        return raw
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UrlGuardError(f"接口地址的主机名无法解析：{host}") from exc
    if not infos:
        raise UrlGuardError(f"接口地址的主机名无法解析：{host}")
    for info in infos:
        sockaddr = info[4]
        addr = sockaddr[0] if sockaddr else ""
        try:
            resolved = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise UrlGuardError(f"接口地址的解析结果无效：{host}") from exc
        if not _is_public_ip(resolved):
            raise UrlGuardError(f"不允许访问本机或内网地址：{host}")
    return raw


async def ensure_public_http_url_async(url: str) -> str:
    """``ensure_public_http_url`` 的异步版本：DNS 解析丢线程池，不阻塞事件循环。"""
    return await asyncio.to_thread(ensure_public_http_url, url)


def _redirect_method(status_code: int, method: str) -> str:
    """重定向后的方法：与浏览器/httpx 默认近似——303 一律 GET；301/302 的非 GET/HEAD 降为 GET。"""
    if status_code == 303 or (status_code in (301, 302) and method not in ("GET", "HEAD")):
        return "GET"
    return method


def _drop_body_kwargs(kwargs: dict) -> None:
    """方法降级为 GET 时去掉请求体与相关头。"""
    for key in ("content", "data", "json", "files"):
        kwargs.pop(key, None)
    headers = kwargs.get("headers")
    if headers:
        cleaned = {
            k: v for k, v in dict(headers).items() if k.lower() not in ("content-length", "content-type")
        }
        kwargs["headers"] = cleaned


async def _read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """把响应体读进内存，超过上限立即中止。

    🔴 历史缺陷（前任半成品，本轮修正）：content-length 预检的 raise 原先写在
    ``try: int(declared) … / except ValueError: pass`` 里——而 UrlGuardError 就是
    ValueError 子类，自己的 raise 会被自己的 except 吞掉，预检沦为死代码。
    现把转换与判断拆开：int() 失败才忽略，超限的 raise 不再可能被吞。
    """
    declared = response.headers.get("content-length")
    if declared:
        try:
            declared_bytes = int(declared)
        except ValueError:
            declared_bytes = None
        if declared_bytes is not None and declared_bytes > max_bytes:
            raise ResponseTooLargeError(f"上游响应超过 {max_bytes} 字节上限，已拒绝")
    buf = bytearray()
    async for chunk in response.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ResponseTooLargeError(f"上游响应超过 {max_bytes} 字节上限，已拒绝")
    return bytes(buf)


async def guarded_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    max_redirects: int = 3,
    **kwargs,
) -> httpx.Response:
    """带守卫的请求：逐跳校验 URL、关闭自动重定向、限制响应体大小。

    - 每次发送都用 ``follow_redirects=False`` 单跳发出；3xx 由本函数手动跟随，
      **每一跳都重新跑 ensure_public_http_url**（校验失败抛 UrlGuardError）；
    - 响应体流式读取并计数，超过 ``max_bytes`` 抛 ResponseTooLargeError；
    - kwargs 里允许传 ``timeout``（httpx 的 build_request 不收它，这里转成
      per-request ``extensions["timeout"]``，语义与 ``client.request(timeout=…)`` 一致）；
    - 返回的 Response 已把（受限的）正文读入内存，调用方照旧 .json()/.text。
    """
    current_url = url
    current_method = method.upper()
    current_kwargs = dict(kwargs)
    timeout = current_kwargs.pop("timeout", None)
    extensions = dict(current_kwargs.pop("extensions", None) or {})
    if timeout is not None:
        extensions["timeout"] = httpx.Timeout(timeout)
    response: httpx.Response | None = None
    for hop in range(max_redirects + 1):
        await ensure_public_http_url_async(current_url)
        request = client.build_request(current_method, current_url, extensions=extensions, **current_kwargs)
        response = await client.send(request, stream=True, follow_redirects=False)
        if response.is_redirect and hop < max_redirects:
            location = response.headers.get("location")
            status_code = response.status_code
            await response.aclose()
            if not location:
                raise UrlGuardError("重定向缺少跳转地址")
            try:
                next_url = str(request.url.join(location))
            except Exception as exc:  # noqa: BLE001  非法 Location
                raise UrlGuardError("重定向地址无效") from exc
            next_method = _redirect_method(status_code, current_method)
            if next_method != current_method:
                current_method = next_method
                _drop_body_kwargs(current_kwargs)
            current_url = next_url
            continue
        try:
            body = await _read_capped(response, max_bytes)
        finally:
            await response.aclose()
        headers = {
            k: v
            for k, v in response.headers.items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        }
        return httpx.Response(
            response.status_code,
            headers=headers,
            content=body,
            request=request,
        )
    if response is not None:
        await response.aclose()
    raise UrlGuardError("重定向次数过多")
