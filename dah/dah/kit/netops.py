"""dah/kit/netops.py — 网络家族：HTTP 请求 / 网页正文 / 链接 / 下载 / 接口探活 / 联网检索。

契约：`docs/KIT_CONTRACT.md` §5.4；联网检索的实现与实测见 `dah/search/`（`__init__` 文档）。

边界（硬约束）：
- 只允许 http/https（`safety.check_url` 拒云 metadata/保留地址/内网可选）；
- 超时默认 15s，上限 60s；响应体全部按 8MB 上限分块读取并截断；
- 请求头默认用**真实浏览器**（旧版固定 `DAH/1.0`，实测被若干站直接 403）；
- 抓取失败按 `readpage.request_plan` 的次序做确定性兜底（换 UA → 移动端 → 主机名/协议变体），
  每次尝试记进 `tried`，成功时 `via` 说明是谁救的（详见 `_fetch_chain`）；
- `html` 遇到非 HTML 响应（PDF/图片/压缩包）**提前收手**并指向 `download`
  （旧版会把 2MB PDF 当 HTML 解出 204 万"字符"，实测耗时 92 秒；
  新版实测 0.9s、`bytes=0`、`reason=binary-not-html`）；
- 响应体读取有**墙钟预算**：默认 `timeout × 3`（上限 120s），`html` 子命令收紧到
  `本次尝试超时 + 4s`——慢速分块的响应不能把一次调用拖成几十秒；
- 兜底链有**总时长预算**（`max(2s, min(3s, timeout))`）：403 站秒回就能多试几条，
  慢站一次就收手；网络层失败（dns/conn/timeout/tls）不重试；
- 失败必须结构化：`reason`（机器可读短标签）+ `next`（可执行下一步）+ `tried`；
- 自动 gzip/deflate 解码（自己发 `Accept-Encoding`，不依赖 urllib 透明解压）；
- 重定向目标逐跳重新过 `check_url`（防 SSRF 跳转）；
- `download` 只能写 `safety.resolve_write` 允许根；失败清理半成品文件；
- `search` 只读（SearXNG 本机端点 + 官方 API，见 `dah/search/apis.py` 的端点白名单）；
- import 期零 I/O、零网络；所有网络动作都在 handler 内完成。
"""

from __future__ import annotations

import gzip
import html as html_lib
import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from . import readpage
from . import result as R
from . import safety
from .spec import Spec, Sub

#: 旧的固定 UA。**不再作为默认值**（实测 `DAH/1.0` 被多个站直接 403），
#: 保留常量只为兼容引用；需要显式标识 DAH 时用 `params.headers={"User-Agent": DAH_UA}`。
DAH_UA = "DAH/1.0"

#: 默认请求头：真实浏览器指纹。中文站/Cloudflare 类 WAF 对非浏览器 UA 判 403 很激进。
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BASE_HEADERS: dict[str, str] = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "close",
    "Upgrade-Insecure-Requests": "1",
}

#: `html` 子命令的最小正文字数（低于此值不判成功；与 readpage.MIN_ARTICLE_CHARS 对齐）。
MIN_HTML_CHARS = 200
#: 单次响应体读取的墙钟预算上限（秒）：慢速大文件不许无限拖住调用。
MAX_READ_BUDGET = 120
#: 默认/最大超时（秒）。
DEFAULT_TIMEOUT = 15
MAX_TIMEOUT = 60
#: `html` 默认返回给调用方的正文字符数（为省模型上下文；契约 §3.2 的 3000 不许动）。
DEFAULT_TEXT_CHARS = 3000
#: `html` + `full=true` 时的正文字符上限（provider 要完整正文，但也不能无上限吃内存）。
MAX_FULL_TEXT_CHARS = 200_000
#: `search` 的 `queries` 数组最多几组（与 DSH `web_search` 的 4 组对齐；再多并发收益递减）。
MAX_QUERIES = 4
#: 单次响应体上限（契约：8MB）。
MAX_BYTES = safety.MAX_NET_BYTES
#: 最多跟随重定向次数。
MAX_REDIRECTS = 5
#: api 探活最多 URL 数。
MAX_API_URLS = 10
#: 响应头最多展示条数。
MAX_HEADERS = 20

#: 错误类别 → 下一步建议（失败必须给可执行下一步）。
_NEXT_BY_KIND: dict[str, str] = {
    "dns": "确认域名拼写与 DNS 解析（可换 IP/检查网络代理）；域名正确后再试",
    "timeout": "调大 params.timeout（≤60s），或确认目标服务是否可达/过慢",
    "tls": "证书/协议失败：确认 https 证书链有效，或显式改用 http（仅可信内网）",
    "conn": "目标端口未监听或被防火墙拒绝：确认服务已启动、地址与端口正确",
    "http": "检查 url 路径/鉴权头（params.headers）；4xx 改路径，5xx 稍后重试",
    "protocol": "目标返回了非 HTTP 规范响应：确认 url 是否指向代理/错误端口",
    "decode": "响应压缩解码失败：可加 params.raw=true 取原始字节，或换端点",
    "policy": "按提示修正 url（仅 http/https；禁止云 metadata 与保留地址）",
    "download": "确认目标路径在允许根内、磁盘可写，并检查网络",
    "other": "确认 url 可达；持续失败用 sys(info) 检查网络后重试",
}


def _spec() -> Spec:
    return Spec(
        name="net",
        subs=(
            Sub("get", "发 GET 请求，返回状态/响应头/正文预览", "url, headers?, timeout?"),
            Sub("post", "发 POST 请求（form/json/raw 三种 body）", "url, body?, json?, form?, headers?"),
            Sub("head", "只取状态码与响应头（不下正文）", "url, headers?, timeout?"),
            Sub("download", "下载 URL 到文件（必须落在允许根内）", "url, out, timeout?"),
            Sub("html", "抓网页并转纯文本（去标签/实体解码/压空白）", "url, full?, timeout?, limit?"),
            Sub("links", "提取网页标题/链接/表格行", "url, timeout?, limit?"),
            Sub("api", "多 URL 顺序探活并断言期望状态码", "urls, expect?, timeout?"),
            Sub(
                "search",
                "联网检索：多源并发融合，返回带来源的排序候选；queries 数组一次多组并发",
                "query?, queries?, limit?, engines?, apis?",
            ),
        ),
        when="联网搜索/HTTP/网页正文/接口/下载（仅 http/https）",
        # ≤90 字是 kit 契约：这里只放"最常用参数面"，out?/expect? 等细节留在各 Sub 声明里
        args="url|urls?, query?, queries?, engines?, body|json|form?, headers?, timeout?, limit?, full?",
        example='{"action":"net","params":{"sub":"get","url":"https://example.com"}}',
        keywords={
            "发请求": 3,
            "http请求": 3,
            "https": 3,
            "get请求": 3,
            "post请求": 3,
            "调接口": 3,
            "接口测试": 3,
            "下载文件": 3,
            "抓取网页": 3,
            "网页正文": 3,
            "html转文本": 3,
            "提取链接": 3,
            "解析html": 3,
            "状态码": 3,
            "请求头": 3,
            "探活": 3,
            "联网搜索": 3,
            "联网检索": 3,
            "网络搜索": 3,
            "web搜索": 3,
            "搜索网页": 3,
            "搜一下": 3,
            "websearch": 3,
        },
        module=__name__,
        cost="medium",
        safety=("net:http",),
    )


SPEC = _spec()


# ---------------------------------------------------------------------------
# URL / 重定向安全
# ---------------------------------------------------------------------------
def _checked_url(raw: Any, params: dict[str, Any]) -> tuple[str | None, str]:
    """规范化并校验 URL（无 scheme 默认 https；ssrf 防护交给 safety.check_url）。"""

    text = str(raw or "").strip()
    if not text:
        return None, "缺少 url（要请求哪个地址？）"
    if "://" not in text:
        text = "https://" + text
    checked, why = safety.check_url(text, allow_private=bool((params or {}).get("allow_private")))
    return checked, why


class _CheckedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向每一跳都重新过安全校验（防 302 跳到 metadata/内网）。"""

    max_redirections = MAX_REDIRECTS

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        checked, why = safety.check_url(newurl, allow_private=True)
        if checked is None:
            raise urllib.error.URLError(f"重定向目标被安全策略拒绝：{why}")
        return super().redirect_request(req, fp, code, msg, headers, checked)


_OPENER: urllib.request.OpenerDirector | None = None


def _opener() -> urllib.request.OpenerDirector:
    """惰性构造 opener（import 期零 I/O；进程内复用）。"""

    global _OPENER
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(_CheckedRedirectHandler)
    return _OPENER


# ---------------------------------------------------------------------------
# 错误分类 / 响应解码
# ---------------------------------------------------------------------------
def _error_kind(exc: BaseException) -> tuple[str, str]:
    """把网络异常归类成 dns/timeout/tls/conn/protocol/other，并给可读说明。"""

    reason: Any = getattr(exc, "reason", exc)
    text = str(reason or exc)
    if isinstance(reason, socket.gaierror) or "getaddrinfo" in text or "Name or service not known" in text:
        return "dns", f"DNS 解析失败：{text}"
    if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in text.lower():
        return "timeout", f"请求超时：{text}"
    if isinstance(reason, ssl.SSLError) or "SSL" in text or "CERTIFICATE" in text:
        return "tls", f"TLS 失败：{text}"
    if isinstance(reason, (ConnectionError, OSError)) or "Connection refused" in text:
        return "conn", f"连接失败：{text}"
    return "other", f"请求异常（{type(exc).__name__}）：{text}"


def _decode_content(raw: bytes, headers: dict[str, str]) -> tuple[bytes, str]:
    """按 Content-Encoding 解 gzip/deflate；失败返回原文并说明。"""

    encoding = str(headers.get("content-encoding") or "").lower().strip()
    if not encoding or encoding == "identity" or not raw:
        return raw, ""
    try:
        if encoding == "gzip":
            return gzip.decompress(raw), ""
        if encoding == "deflate":
            try:
                return zlib.decompress(raw), ""
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS), ""
        return raw, f"未支持的 Content-Encoding={encoding!r}，返回原始字节"
    except (OSError, zlib.error) as exc:
        return raw, f"解压失败（{type(exc).__name__}: {exc}），返回原始字节"


def _charset(headers: dict[str, str]) -> str:
    content_type = str(headers.get("content-type") or "")
    for part in content_type.split(";"):
        piece = part.strip()
        if piece.lower().startswith("charset="):
            return piece.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _decode_text(raw: bytes, headers: dict[str, str]) -> str:
    charset = _charset(headers)
    candidates = [charset, "utf-8", "gbk", "latin-1"]
    for encoding in candidates:
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


#: 视作「网页/文本」的 content-type 片段；其余（pdf/图片/压缩包/音视频）一律不当 HTML。
_TEXTUAL_TYPES = ("text/", "json", "xml", "javascript", "xhtml")


def _is_textual(content_type: str) -> bool:
    """content-type 是否可能承载网页正文（`html` 子命令的入口守卫判据）。"""

    ctype = str(content_type or "").lower()
    return any(tag in ctype for tag in _TEXTUAL_TYPES)


def _header_pairs(headers: Any) -> dict[str, str]:
    """响应头 → 字典，**键统一小写**。

    为什么必须小写（第 35 轮实测的真 bug）：下游 `_decode_content` / `_charset` / `_get`
    都按 `content-encoding`、`content-type` 这种小写键取值，而原来这里保留了服务端原始大小写
    （`Content-Type`），于是：
    - `net get` 一直显示「类型：未知」；
    - **gzip 响应不会被解压**（真实网站绝大多数发 `Content-Encoding: gzip`），
      工具会静默返回压缩后的二进制垃圾；
    - `_charset` 永远取不到 charset，只能靠猜。
    小写化是 HTTP 头处理的通行做法（大小写不敏感）。
    """
    out: dict[str, str] = {}
    try:
        for key, value in dict(headers or {}).items():
            out[str(key).strip().lower()] = str(value)
    except (TypeError, ValueError):
        return {}
    return out


def _body_from_params(params: dict[str, Any]) -> tuple[bytes | None, dict[str, str], str]:
    """post 的 body 解析：json / form / raw 三种，返回 (bytes, 额外头, 错误)。"""

    headers: dict[str, str] = {}
    payload = params.get("json")
    if payload is not None:
        try:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            return None, {}, f"params.json 不能序列化：{exc}"
        headers["Content-Type"] = "application/json; charset=utf-8"
        return data, headers, ""
    form = params.get("form")
    if isinstance(form, dict) and form:
        data = urllib.parse.urlencode({str(key): str(value) for key, value in form.items()}).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        return data, headers, ""
    body = params.get("body", params.get("data"))
    if body is None:
        return b"", headers, ""
    if isinstance(body, bytes):
        return body, {"Content-Type": "application/octet-stream"}, ""
    data = str(body).encode("utf-8")
    headers["Content-Type"] = "text/plain; charset=utf-8"
    return data, headers, ""


# ---------------------------------------------------------------------------
# 底层请求
# ---------------------------------------------------------------------------
def _fetch(
    url: Any,
    params: dict[str, Any],
    *,
    method: str = "GET",
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
    head_only: bool = False,
    html_only: bool = False,
) -> dict[str, Any]:
    """一次 HTTP 请求（含大小/超时/重定向/解码/错误分类），永不抛。

    `html_only=True` 时：响应类型不是 HTML/文本/JSON 就**不读响应体**，直接如实失败
    （`error_kind="content-type"`）——这是 `html` 子命令的入口守卫，避免把 PDF/图片
    当网页解析（实测：2MB PDF 被当 HTML 解出 204 万字符、单次 92 秒）。
    """

    checked, why = _checked_url(url, params)
    if checked is None:
        return {"ok": False, "error_kind": "policy", "error": why, "status": 0, "headers": {},
                "body": b"", "text": "", "bytes": 0, "truncated": False, "final_url": "",
                "elapsed_ms": 0.0, "skipped_body": False, "read_timeout": False}
    timeout = safety.clamp_int(params.get("timeout"), DEFAULT_TIMEOUT, minimum=1, maximum=MAX_TIMEOUT)
    max_bytes = safety.clamp_int(params.get("max_bytes"), MAX_BYTES, minimum=1024, maximum=MAX_BYTES)
    budget = safety.clamp_int(
        params.get("read_budget"), timeout * 3, minimum=timeout, maximum=MAX_READ_BUDGET
    )
    headers: dict[str, str] = dict(BASE_HEADERS)
    raw_headers = params.get("headers")
    if isinstance(raw_headers, dict):
        for key, value in raw_headers.items():
            if str(key).strip() and str(key).lower() not in ("host", "content-length"):
                headers[str(key)] = str(value)
    for key, value in (extra_headers or {}).items():
        headers[key] = value
    request = urllib.request.Request(checked, data=body, headers=headers, method=method)
    started = time.perf_counter()
    result: dict[str, Any] = {
        "ok": False,
        "error_kind": "",
        "error": "",
        "status": 0,
        "headers": {},
        "body": b"",
        "text": "",
        "bytes": 0,
        "truncated": False,
        "final_url": checked,
        "elapsed_ms": 0.0,
        "skipped_body": False,
        "read_timeout": False,
    }
    try:
        with _opener().open(request, timeout=timeout) as response:
            result["status"] = int(getattr(response, "status", 0) or 0)
            result["headers"] = _header_pairs(response.headers)
            result["final_url"] = str(response.geturl() or checked)
            ctype = str(result["headers"].get("content-type") or "").lower()
            if html_only and ctype and not _is_textual(ctype):
                # 明确不是网页：不读响应体，直接给出可执行结论
                result["error_kind"] = "content-type"
                result["error"] = f"响应类型 {ctype.split(';')[0]}，不是网页"
                result["skipped_body"] = True
                return result
            if not head_only:
                chunks: list[bytes] = []
                total = 0
                deadline = started + budget
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= max_bytes:
                        result["truncated"] = True
                        break
                    if time.perf_counter() > deadline:
                        # 墙钟预算用完：保留已读部分并如实标记（不假装完整）
                        result["read_timeout"] = True
                        result["truncated"] = True
                        break
                raw = b"".join(chunks)[:max_bytes]
                decoded, decode_note = _decode_content(raw, result["headers"])
                result["body"] = decoded
                result["bytes"] = len(decoded)
                result["text"] = _decode_text(decoded, result["headers"])
                if decode_note:
                    result["decode_note"] = decode_note
            result["ok"] = result["status"] < 400
    except urllib.error.HTTPError as exc:
        result["status"] = int(exc.code or 0)
        result["headers"] = _header_pairs(exc.headers)
        result["error_kind"] = "http"
        result["error"] = f"HTTP {exc.code} {exc.reason}"
        try:
            raw = exc.read(max_bytes) if not head_only else b""
            decoded, _note = _decode_content(raw, result["headers"])
            result["body"] = decoded
            result["bytes"] = len(decoded)
            result["text"] = _decode_text(decoded, result["headers"])
            if len(raw) >= max_bytes:
                result["truncated"] = True
        except (OSError, ValueError):
            pass
    except ValueError as exc:  # 非法 URL（scheme/端口等）
        result["error_kind"] = "policy"
        result["error"] = f"URL 非法：{exc}"
    except (TimeoutError, socket.timeout) as exc:
        kind, note = _error_kind(exc)
        result["error_kind"] = kind
        result["error"] = note
    except urllib.error.URLError as exc:
        kind, note = _error_kind(exc)
        result["error_kind"] = kind
        result["error"] = note
    except ssl.SSLError as exc:
        kind, note = _error_kind(exc)
        result["error_kind"] = kind
        result["error"] = note
    except (OSError, ValueError) as exc:
        kind, note = _error_kind(exc)
        result["error_kind"] = kind
        result["error"] = note
    finally:
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def _html_usable(fetch: dict[str, Any]) -> bool:
    """`html` 视角下这次抓取算不算「有正文」。

    空壳页（只是 `<div id=app>` + JS）要继续换策略；**短但有真实正文的小页面不换**
    （否则会把正常的小文档页判成失败）。
    """

    text = str(fetch.get("text") or "")
    if not fetch.get("ok") or not text:
        return False
    chars = readpage.visible_chars(text)
    if chars >= MIN_HTML_CHARS:
        return True
    return chars > 0 and not readpage.looks_like_shell(text)


def _fetch_chain(
    url: Any,
    params: dict[str, Any],
    *,
    html_only: bool = False,
    validate: Any = None,
    deadline_s: float | None = None,
) -> tuple[dict[str, Any], str, list[str]]:
    """按 :func:`readpage.request_plan` 的次序抓取，返回 `(fetch, via, tried)`。

    - **第一次就成功时与旧版等价**：只发一次请求，`via="direct"`；
    - 失败才换 Firefox UA（带 Referer）→ 移动端 UA，每次尝试记进 `tried`
      （形如 `ua-alt:403`，失败也留下证据，模型据此判断该换来源）；
    - 网络层失败（dns/conn/timeout/tls）与 404/410 **不继续**：实测 6 个难抓站 × 5 条策略
      0 命中，超时重试也是 0 救回，只会把一次调用拖成好几倍超时；
    - 变体尝试受**总时长预算**约束（`max(2s, min(3s, timeout))`），403 站秒回就多试、
      慢站一次就收手；
    - 全失败时回报「响应体最多」的那一次（而不是最后一次，可能是空响应）；
      若中途确认「这不是网页」（content-type 判定），该结论优先。
    """

    checked, why = _checked_url(url, params)
    if checked is None:
        return (
            {"ok": False, "error_kind": "policy", "error": why, "status": 0, "headers": {},
             "body": b"", "text": "", "bytes": 0, "truncated": False, "final_url": "",
             "elapsed_ms": 0.0, "skipped_body": False, "read_timeout": False},
            "",
            [],
        )
    plan = readpage.request_plan(checked)
    timeout = safety.clamp_int(params.get("timeout"), DEFAULT_TIMEOUT, minimum=1, maximum=MAX_TIMEOUT)
    # 兜底链的**总时长预算**（不是"试几次"）：403 站有的秒回、有的每次耗 3 秒，
    # 按时间收口才能既覆盖廉价失败、又不让一次调用被拖成 3×timeout。
    variant_budget = max(2.0, min(3.0, float(timeout)))
    if deadline_s is None:
        deadline_s = max(6.0, min(90.0, float(timeout) * 3.0))
    deadline = time.perf_counter() + float(deadline_s)
    tried: list[str] = []
    best: tuple[int, dict[str, Any]] | None = None
    last: dict[str, Any] = {}
    typed: dict[str, Any] = {}  # 命中「不是网页」的确定性结论：优先级高于按字节挑的失败
    started_chain = time.perf_counter()
    for label, target, extra in plan:
        remaining = deadline - time.perf_counter()
        if remaining <= 1.0:
            tried.append(f"{label}:deadline")
            break
        params_i = dict(params)
        attempt = int(max(2, min(timeout, int(remaining))))
        params_i["timeout"] = attempt
        if html_only:
            # 读网页不该被慢速分块的响应拖死：读预算贴住本次尝试的超时（+4s 余量）。
            # 下载大文件不受这条约束（走默认 timeout×3）。
            params_i.setdefault("read_budget", attempt + 4)
        fetch = _fetch(target, params_i, extra_headers=extra or None, html_only=html_only)
        last = fetch
        tried.append(f"{label}:{fetch.get('status') or fetch.get('error_kind') or 'error'}")
        score = len(fetch.get("body") or b"")
        if best is None or score > best[0]:
            best = (score, fetch)
        if bool(fetch.get("ok")) and (validate is None or validate(fetch)):
            return fetch, label, tried
        kind = str(fetch.get("error_kind") or "")
        code = int(fetch.get("status") or 0)
        if kind == "content-type":
            # 「这不是网页」是确定性结论：必须压过前面那次 403 的错误页
            # （否则 ua-alt 已经拿到 application/pdf，却回报「被 WAF 拦」）
            typed = fetch
            break
        if kind == "dns" or code in (404, 410):
            break
        if kind in ("conn", "timeout", "tls"):
            # 网络层失败：换 UA/换主机名都不可能救回来（实测 6 个难抓站 × 5 策略 = 0 命中，
            # 三轮 A/B 里超时重试也是 0 救回却每次多花 6s），所以直接如实失败。
            break
        if time.perf_counter() - started_chain >= variant_budget:
            # 变体试到预算上限就收手：不让"换 UA 兜底"变成主要耗时
            tried.append("variant:budget")
            break
    if typed:
        return typed, "", tried
    return (best[1] if best else last), "", tried


def _fmt_headers(headers: dict[str, str], limit: int = MAX_HEADERS) -> list[str]:
    lines = [f"{key}: {R.clip(value, 80)}" for key, value in list(headers.items())[:limit]]
    if len(headers) > limit:
        lines.append(f"…另有 {len(headers) - limit} 个响应头")
    return lines


def _status_line(fetch: dict[str, Any]) -> str:
    if fetch.get("error_kind") == "http":
        return f"{fetch.get('error')}（响应体 {R.size(fetch.get('bytes', 0))}）"
    if fetch.get("error"):
        return f"失败（{fetch.get('error_kind')}）：{fetch.get('error')}"
    return f"HTTP {fetch.get('status')} {R.size(fetch.get('bytes', 0))} {R.duration(fetch.get('elapsed_ms', 0))}"


def _fail_from_fetch(
    fetch: dict[str, Any],
    *,
    reason: str = "",
    next_: str = "",
    tried: list[str] | None = None,
    body_text: str = "",
) -> dict[str, Any]:
    """把一次失败的抓取渲染成**结构化**失败：`reason` + `next` + `tried` 一个都不能少。

    旧版只按 `error_kind`/状态码给下一步，实测给出的指引是错的：知乎 403 被通知
    「补 Authorization/Cookie」，Sound on Sound 403 也一样——真实原因是 WAF 拦非浏览器流量。
    现在原因走 :func:`readpage.explain_failure`（认 WAF/robots/付费墙/JS 壳），
    下一步是「换快照/找 PDF/试 API」这类真能走通的动作。
    """

    kind = str(fetch.get("error_kind") or "")
    preview_text = str(body_text or fetch.get("text") or "")
    status = int(fetch.get("status") or 0) or None
    auto_reason, auto_next = readpage.explain_failure(
        status=status,
        text=preview_text,
        headers=fetch.get("headers") or {},
        info={"error_kind": kind},
    )
    final_reason = reason or auto_reason
    final_next = next_ or (
        readpage.FAILURE_NEXT.get(final_reason, auto_next) if reason else auto_next
    ) or _NEXT_BY_KIND.get(kind, _NEXT_BY_KIND["other"])

    key = [f"状态：{fetch.get('status') or '无'}（kind={kind or 'unknown'}）", f"原因：{final_reason}"]
    preview = R.one_line(preview_text, 160)
    if preview:
        key.append(f"响应预览：{preview}")
    attempts = list(tried or [])
    if attempts:
        key.append("已试：" + " → ".join(attempts))
    evidence = []
    if fetch.get("final_url"):
        evidence.append(f"请求：{R.clip(fetch.get('final_url'), 120)}")
    data = {key_: value for key_, value in fetch.items() if key_ not in ("body", "text")}
    data.update(
        {
            "reason": final_reason,
            "next": final_next,
            "tried": attempts,
            "content_type": str((fetch.get("headers") or {}).get("content-type") or ""),
            # 注意：这是**错误页预览**的长度，不是目标页正文长度（别混用）
            "preview_chars": len(preview_text),
        }
    )
    return R.fail(
        f"请求失败：{R.clip(fetch.get('error') or '未知网络错误', 120)}",
        next_=final_next,
        key=key,
        evidence=evidence,
        data=data,
    )


# ---------------------------------------------------------------------------
# HTML 解析
# ---------------------------------------------------------------------------
#: 需要在正文里"换行"的块级标签（闭标签处插换行标记）
_BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
    "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "hr", "blockquote",
    "pre", "table", "ul", "ol", "dl", "dt", "dd", "figcaption", "form", "td", "th",
})


class _PageParser(HTMLParser):
    """收集标题/正文/链接/表格行（script/style 跳过，实体自动解码）。

    正文按**块级结构**保留换行（第 35 轮修正）：原来把所有文本用空格拼成一行，
    于是两个列表项会粘成「项一项二」、段落边界全丢，表格内容还完全不在正文里。
    """

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[dict[str, str]] = []
        self.rows: list[list[str]] = []
        self._skip_depth = 0
        self._in_title = False
        self._in_cell = False
        self._cell_parts: list[str] = []
        self._row_cells: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_text: list[str] = []

    def _break(self) -> None:
        """插一个换行标记（幂等：连续块边界只留一个）。"""
        if self.text_parts and self.text_parts[-1] == "\n":
            return
        self.text_parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.lower(): (value or "") for key, value in attrs}
        if tag in ("script", "style", "noscript", "template"):
            self._skip_depth += 1
            return
        if tag in ("br", "hr"):
            self._break()
            return
        if tag in _BLOCK_TAGS and tag not in ("td", "th"):
            self._break()
        if tag == "title":
            self._in_title = True
        elif tag == "a":
            href = attributes.get("href", "").strip()
            if href and href.lower().startswith(("javascript:", "mailto:", "#")):
                href = ""
            self._anchor_href = urllib.parse.urljoin(self.base_url, href) if href else None
            self._anchor_text = []
        elif tag in ("td", "th"):
            self._in_cell = True
            self._cell_parts = []
        elif tag == "tr":
            self._row_cells = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "template"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "title":
            self._in_title = False
        elif tag == "a":
            if self._anchor_href:
                self.links.append(
                    {"href": self._anchor_href, "text": " ".join("".join(self._anchor_text).split())}
                )
            self._anchor_href = None
            self._anchor_text = []
        elif tag in ("td", "th"):
            self._in_cell = False
            cell = " ".join("".join(self._cell_parts).split())
            self._row_cells.append(cell)
            self._cell_parts = []
            if cell:
                self.text_parts.append(cell + " | ")  # 单元格之间用 ` | ` 分隔，信息不丢
        elif tag == "tr":
            if any(cell for cell in self._row_cells):
                self.rows.append(list(self._row_cells))
            self._row_cells = []
            self._break()
        elif tag in _BLOCK_TAGS:
            self._break()

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._anchor_href:
            self._anchor_text.append(data)
        if self._in_cell:
            self._cell_parts.append(data)  # 单元格文本在 </td> 处统一入正文
        else:
            self.text_parts.append(data)


def _normalize_body(parts: list[str]) -> str:
    """把带换行标记的正文块整理成"每行一个块"的文本。

    - 行内多余空白压成一个空格；
    - 去掉空行（HTML 里大量排版空行对正文没意义）；
    - 去掉行尾多余的 ` | `（表格行末尾）。
    """
    raw = "".join(parts)
    lines: list[str] = []
    for line in raw.split("\n"):
        cleaned = " ".join(line.split())
        cleaned = cleaned.rstrip("|").strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _parse_html(text: str, base_url: str, *, limit: int = 20) -> dict[str, Any]:
    parser = _PageParser(base_url)
    try:
        parser.feed(str(text or ""))
        parser.close()
    except Exception:  # noqa: BLE001 - 坏 HTML 也要给出已解析部分
        pass
    body = _normalize_body(parser.text_parts)
    title = " ".join("".join(parser.title_parts).split())
    links = [item for item in parser.links if item.get("href")][: max(1, limit * 5)]
    return {
        "title": title,
        "text": body,
        "links": links,
        "rows": parser.rows[: max(1, limit)],
        "row_count": len(parser.rows),
    }


# ---------------------------------------------------------------------------
# 子命令实现
# ---------------------------------------------------------------------------
def _arg_url(params: dict[str, Any], task: str) -> str:
    value = R.env_text(params, "url", "target", "link", "href")
    if value:
        return value
    stripped = str(task or "").strip()
    return stripped if stripped.lower().startswith(("http://", "https://")) else ""


def _get(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    url = _arg_url(params, task)
    if not url:
        return R.fail("缺少 url", next_='如 {"action":"net","params":{"sub":"get","url":"https://example.com"}}')
    fetch, via, tried = _fetch_chain(url, params)
    if not fetch["ok"]:
        return _fail_from_fetch(fetch, tried=tried)
    text = str(fetch.get("text") or "")
    key = [f"状态：HTTP {fetch['status']}；类型：{fetch.get('headers', {}).get('content-type', '未知')}；大小：{R.size(fetch['bytes'])}"]
    if via and via != "direct":
        key.append(f"策略：{via}（直连失败后兜底成功；已试 {' → '.join(tried)}）")
    lines = R.block(text, limit=min(10, 4 + budget // 200), width=100)
    key.extend(lines or ["（空响应体）"])
    if fetch.get("truncated"):
        note = "读预算用尽" if fetch.get("read_timeout") else "达到大小上限"
        key.append(f"响应已截断（{note}；可加 params.max_bytes / read_budget）")
    return R.ok(
        f"GET 成功：HTTP {fetch['status']}，{R.size(fetch['bytes'])}，{R.duration(fetch['elapsed_ms'])}",
        key=key,
        evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
        next_="需要正文可用 sub=html，需要链接/表格用 sub=links",
        data={
            "status": fetch["status"],
            "headers": fetch["headers"],
            "content_type": fetch.get("headers", {}).get("content-type", ""),
            "text": text[:2000],
            "bytes": fetch["bytes"],
            "chars": len(text),
            "truncated": fetch["truncated"],
            "final_url": fetch["final_url"],
            "elapsed_ms": fetch["elapsed_ms"],
            "via": via,
            "tried": tried,
        },
    )


def _post(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    url = _arg_url(params, task)
    if not url:
        return R.fail("缺少 url", next_='如 {"sub":"post","url":"https://httpbin.org/post","json":{"a":1}}')
    body, extra_headers, why = _body_from_params(params)
    if why:
        return R.fail(why, next_="params.json 传对象/数组，或 params.form 传键值对")
    fetch = _fetch(url, params, method="POST", body=body or b"", extra_headers=extra_headers)
    if not fetch["ok"]:
        return _fail_from_fetch(fetch)
    text = str(fetch.get("text") or "")
    key = [f"状态：HTTP {fetch['status']}；请求体：{R.size(len(body or b''))}；响应：{R.size(fetch['bytes'])}"]
    key.extend(R.block(text, limit=min(8, 3 + budget // 250), width=100) or ["（空响应体）"])
    return R.ok(
        f"POST 成功：HTTP {fetch['status']}，响应 {R.size(fetch['bytes'])}，{R.duration(fetch['elapsed_ms'])}",
        key=key,
        evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
        next_="需要提取字段可用 data(action=json)；接口批量探活用 sub=api",
        data={
            "status": fetch["status"],
            "headers": fetch["headers"],
            "text": text[:2000],
            "bytes": fetch["bytes"],
            "truncated": fetch["truncated"],
            "elapsed_ms": fetch["elapsed_ms"],
        },
    )


def _head(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    url = _arg_url(params, task)
    if not url:
        return R.fail("缺少 url", next_='如 {"sub":"head","url":"https://example.com"}')
    fetch = _fetch(url, params, method="HEAD", head_only=True)
    if not fetch["ok"]:
        return _fail_from_fetch(fetch)
    key = [f"状态：HTTP {fetch['status']}", *_fmt_headers(fetch["headers"])]
    return R.ok(
        f"HEAD 成功：HTTP {fetch['status']}，{len(fetch['headers'])} 个响应头，{R.duration(fetch['elapsed_ms'])}",
        key=key,
        evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
        next_="需要正文用 sub=get/html；只需要状态码可批量用 sub=api",
        data={"status": fetch["status"], "headers": fetch["headers"], "elapsed_ms": fetch["elapsed_ms"]},
    )


def _download(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    url = _arg_url(params, task)
    if not url:
        return R.fail("缺少 url", next_='如 {"sub":"download","url":"https://example.com/x.bin","out":"x.bin"}')
    out = R.env_text(params, "out", "path", "dest")
    if not out:
        return R.fail("缺少 out（下载到哪个文件？）", next_='如 {"sub":"download","url":"...","out":"tmp/x.bin"}')
    target, why = safety.resolve_write(out, params)
    if target is None:
        return R.fail(f"写入被拒绝：{why}", next_="把 out 改到 CWD/params.workspace 内，如 tmp/x.bin")
    fetch, via, tried = _fetch_chain(url, params)
    if not fetch["ok"]:
        return _fail_from_fetch(fetch, tried=tried)
    payload = fetch.get("body") or b""
    try:
        target.write_bytes(payload)
    except OSError as exc:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return R.fail(f"写文件失败：{exc}", next_="确认磁盘可写/空间足够，或换 out 路径")
    key = [f"保存到：{R.rel(target)}", f"大小：{R.size(len(payload))}", f"类型：{fetch.get('headers', {}).get('content-type', '未知')}"]
    if via and via != "direct":
        key.append(f"策略：{via}（直连失败后兜底成功）")
    if fetch.get("truncated"):
        note = "读预算用尽" if fetch.get("read_timeout") else "达到 8MB 上限"
        key.append(f"响应被截断（{note}）：文件可能不完整，可加 params.read_budget")
    return R.ok(
        f"下载完成：{R.size(len(payload))} → {R.rel(target)}（HTTP {fetch['status']}）",
        key=key,
        evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
        next_="需要校验内容/哈希用 file(hash)；需要解包用 decode",
        data={
            "path": str(target),
            "bytes": len(payload),
            "status": fetch["status"],
            "truncated": fetch["truncated"],
            "read_timeout": fetch.get("read_timeout", False),
            "headers": fetch["headers"],
            "content_type": fetch.get("headers", {}).get("content-type", ""),
            "via": via,
            "tried": tried,
        },
    )


def _html(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """抓网页并提取纯文本。

    `params.full=true`（契约 `docs/WEB_PROVIDER.md` §3.2）：`data.text` **不切到 3000 字**，
    上限 `MAX_FULL_TEXT_CHARS`（200k），只有超出上限才切并置 `data.truncated=true`。
    默认（不传 `full`）行为与旧版**完全一致**：3000 字、没有 `truncated` 字段——
    这条零回归由 `tests/test_net_multiquery.py` 守着。
    """
    url = _arg_url(params, task)
    if not url:
        return R.fail("缺少 url", next_='如 {"sub":"html","url":"https://example.com"}')
    fetch, via, tried = _fetch_chain(url, params, html_only=True, validate=_html_usable)
    if not fetch.get("ok"):
        # 非网页（PDF/图片/压缩包）：提前收手，指向 download，而不是把二进制当 HTML 解析
        reason = "binary-not-html" if fetch.get("error_kind") == "content-type" else ""
        return _fail_from_fetch(fetch, reason=reason, tried=tried)
    limit = safety.clamp_int(params.get("limit"), 8, minimum=1, maximum=30)
    raw_text = str(fetch.get("text") or "")
    page = _parse_html(raw_text, str(fetch.get("final_url") or url), limit=limit)
    title = page["title"] or "（无标题）"
    body = page["text"]
    chars = len(body)
    # 空壳/空正文**不许**算成功（旧版会把 0 字页面报成「提取成功」）
    if chars == 0:
        reason = "empty-body"
    elif chars < MIN_HTML_CHARS and readpage.looks_like_shell(raw_text):
        reason = "js-only"
    else:
        reason = ""
    if reason:
        return R.fail(
            f"网页没有可读正文（{chars} 字符，HTTP {fetch['status']}）：{R.clip(title, 40)}",
            next_=readpage.FAILURE_NEXT[reason],
            key=[
                f"标题：{R.clip(title, 80)}",
                f"原因：{reason}",
                f"状态：HTTP {fetch['status']}；类型：{fetch.get('headers', {}).get('content-type', '未知')}",
                "已试：" + " → ".join(tried),
            ],
            evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
            data={
                "title": title,
                "chars": chars,
                "text": body[:500],
                "status": fetch["status"],
                "content_type": fetch.get("headers", {}).get("content-type", ""),
                "bytes": fetch["bytes"],
                "reason": reason,
                "next": readpage.FAILURE_NEXT[reason],
                "via": via,
                "tried": tried,
                "final_url": fetch.get("final_url", url),
                "elapsed_ms": fetch["elapsed_ms"],
            },
        )
    key = [f"标题：{R.clip(title, 80)}", f"正文：{chars} 字符；链接：{len(page['links'])}；表格行：{page['row_count']}"]
    if via and via != "direct":
        key.append(f"策略：{via}（直连失败后兜底成功；已试 {' → '.join(tried)}）")
    if chars < MIN_HTML_CHARS:
        key.append(f"正文偏短（{chars} 字 < {MIN_HTML_CHARS}）：可能是截断或壳页，关键结论建议二次核对")
    key.extend(R.block(body, limit=min(10, 4 + budget // 200), width=100) or ["（没有可读正文）"])
    # full=true：provider 要完整正文（上游 DSH 自己做截断/转义）；默认仍切 3000 省上下文。
    full = R.env_flag(params, "full", False)
    if full:
        text_out = body[:MAX_FULL_TEXT_CHARS]
        truncated = len(body) > MAX_FULL_TEXT_CHARS
    else:
        text_out = body[:DEFAULT_TEXT_CHARS]
        truncated = False
    return R.ok(
        f"网页正文提取成功：{chars} 字符（{R.clip(title, 40)}）",
        key=key,
        evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
        next_="需要链接/表格用 sub=links；需要原始 HTML 用 sub=get",
        data={
            "title": title,
            "chars": chars,
            "text": text_out,
            "links": page["links"][:30],
            "rows": page["rows"][:10],
            "row_count": page["row_count"],
            "status": fetch["status"],
            "content_type": fetch.get("headers", {}).get("content-type", ""),
            "bytes": fetch["bytes"],
            "via": via,
            "tried": tried,
            "final_url": fetch.get("final_url", url),
            "elapsed_ms": fetch["elapsed_ms"],
            # 只有 full=true 才带这个字段：默认路径的 data 形状保持一字不变
            **({"truncated": truncated} if full else {}),
        },
    )


def _links(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    url = _arg_url(params, task)
    if not url:
        return R.fail("缺少 url", next_='如 {"sub":"links","url":"https://example.com"}')
    fetch = _fetch(url, params)
    if not fetch["ok"]:
        return _fail_from_fetch(fetch)
    limit = safety.clamp_int(params.get("limit"), 12, minimum=1, maximum=50)
    page = _parse_html(str(fetch.get("text") or ""), str(fetch.get("final_url") or url), limit=limit)
    links = page["links"][:limit]
    rows = page["rows"][: min(8, limit)]
    key = [
        f"标题：{R.clip(page['title'] or '（无标题）', 80)}",
        f"链接 {len(page['links'])} 个；表格 {len(rows)} 行（总 {page['row_count']}）",
    ]
    key.extend(
        R.table(
            ["链接文字", "href"],
            [[R.clip(item.get("text") or "（无文字）", 30), R.clip(item.get("href"), 70)] for item in links],
            max_rows=min(limit, 12),
            max_col=70,
        )
    )
    for row in rows[:4]:
        key.append("行：" + R.clip(" | ".join(row), 100))
    return R.ok(
        f"提取完成：标题 1 个、链接 {len(page['links'])} 个、表格行 {page['row_count']} 行",
        key=key,
        evidence=[f"URL：{R.clip(fetch.get('final_url'), 120)}"],
        next_="需要正文用 sub=html；需要下载链接目标用 sub=download",
        data={"title": page["title"], "links": page["links"][:50], "rows": rows, "row_count": page["row_count"]},
    )


def _api_expect(params: dict[str, Any], url: str, index: int) -> int:
    expect = params.get("expect", 200)
    if isinstance(expect, dict):
        value = expect.get(url, expect.get(str(index)))
        try:
            return int(value) if value is not None else 200
        except (TypeError, ValueError):
            return 200
    if isinstance(expect, (list, tuple)):
        try:
            return int(expect[index])
        except (IndexError, TypeError, ValueError):
            return 200
    try:
        return int(expect)
    except (TypeError, ValueError):
        return 200


def _api(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = params.get("urls", params.get("url"))
    if isinstance(raw, (list, tuple)):
        urls = [str(item).strip() for item in raw if str(item).strip()]
    else:
        text = str(raw or task or "").strip()
        urls = [item for item in text.replace(",", " ").split() if item]
    if not urls:
        return R.fail("缺少 urls（要探活哪些地址？）", next_='如 {"sub":"api","urls":["http://127.0.0.1:8080/health"]}')
    if len(urls) > MAX_API_URLS:
        urls = urls[:MAX_API_URLS]
    small_params = dict(params)
    small_params.setdefault("max_bytes", 4096)
    table_rows: list[list[str]] = []
    passed = 0
    details: list[dict[str, Any]] = []
    for index, item in enumerate(urls):
        expect = _api_expect(params, item, index)
        fetch = _fetch(item, small_params)
        status = int(fetch.get("status") or 0)
        hit = bool(fetch.get("ok")) and status == expect
        passed += 1 if hit else 0
        table_rows.append(
            [
                R.clip(item, 60),
                str(status or "-"),
                str(expect),
                R.duration(fetch.get("elapsed_ms", 0)),
                "通过" if hit else f"失败({fetch.get('error_kind') or 'status'})",
            ]
        )
        details.append(
            {
                "url": item,
                "status": status,
                "expect": expect,
                "passed": hit,
                "error_kind": fetch.get("error_kind", ""),
                "error": fetch.get("error", ""),
                "elapsed_ms": fetch.get("elapsed_ms", 0),
            }
        )
    total = len(urls)
    ok = passed == total
    key = R.table(
        ["URL", "状态", "期望", "耗时", "结果"],
        table_rows,
        max_rows=min(total, 6 if budget < 800 else 10),
        max_col=60,
    )
    payload = R.ok(
        f"接口探活：{passed}/{total} 通过",
        key=key,
        evidence=[f"顺序探测 {total} 个 URL（GET，最多 {MAX_API_URLS} 个/次）"],
        next_="" if ok else "看失败项：连接类先确认服务启动，状态码类核对期望/鉴权",
        data={"total": total, "passed": passed, "items": details},
    ) if ok else R.fail(
        f"接口探活：{passed}/{total} 通过（{total - passed} 个失败）",
        next_="看失败项：连接类先确认服务启动；状态码类核对 expect 与鉴权头",
        key=key,
        evidence=[f"顺序探测 {total} 个 URL（GET）"],
        data={"total": total, "passed": passed, "items": details},
    )
    return payload


def _rescue_label(item: str) -> str:
    """把内部自救标签翻成人话：`rescue:locator:x` → `定位词「x」重查`。

    内部标签是给日志/审计用的（够精确），但直接贴到给模型看的 evidence 里没人看得懂
    「rescue:locator:zstandard 是什么意思」——而这一行恰恰是**判断可靠性**的依据。
    """
    if item.startswith("rescue:locator:"):
        return f"定位词「{item.split(':', 2)[2]}」重查"
    if item == "rescue:marginalia":
        return "marginalia 原查询"
    if item.startswith("rescue:"):
        return f"改写「{item.split(':', 1)[1]}」"
    return item


def _engine_list(params: dict[str, Any]) -> list[str]:
    """解析 `engines`（逗号分隔字符串或数组）；两种写法历史上都有人用，保持兼容。"""

    raw = params.get("engines")
    if isinstance(raw, str):
        return [item.strip() for item in raw.replace("，", ",").split(",") if item.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _query_list(params: dict[str, Any]) -> list[str]:
    """解析 `queries`（`list[str]`，≤`MAX_QUERIES`）：去空、去重保序。

    **故意不支持 `query` 里用 `|` 分隔**（契约 §3.1 明令）：`sqlite|wal` 是合法检索词，
    分隔符会静默改写用户意图；要并发就显式传数组。
    """

    raw = params.get("queries")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
        if len(out) >= MAX_QUERIES:
            break
    return out


def _search_multi(
    queries: list[str],
    params: dict[str, Any],
    budget: int,
    started: float,
    *,
    ignored_query: str = "",
) -> dict[str, Any]:
    """多 query 并发检索：`ThreadPoolExecutor`(≤4) + round-robin 去重合并（契约 §3.1）。

    每个 query 复用**同一条** `search_all` 路径（不另写引擎逻辑）；合并按 rank 轮转
    （与 DSH `mergeSearchResults` 同语义）：先取各组第 1 条、再第 2 条……同 URL 只留
    首次出现的那条；`limit` 是**总**条数上限（默认 6，最大 15）。

    单组失败不拖垮整次调用：错误记进该组 `per_query[].errors`，其余组结果照常合并；
    但**全部组都空/都失败**时必须 `ok=false`（诚实失败，不许拿空列表冒充成功）。
    """
    from concurrent.futures import ThreadPoolExecutor

    from .. import search as web

    limit = R.env_int(params, "limit", 6, minimum=1, maximum=15)
    endpoint = str(params.get("endpoint") or "") or web.DEFAULT_ENDPOINT
    engines = _engine_list(params)
    web_on = R.env_flag(params, "web", True)
    use_apis = R.env_flag(params, "apis", True)

    def one(question: str) -> dict[str, Any]:
        begin = time.perf_counter()
        try:
            payload = web.search_all(
                question,
                limit=limit,
                endpoint=endpoint,
                engines=engines or None,
                web=web_on,
                use_apis=use_apis,
            )
        except Exception as exc:  # noqa: BLE001 - 单组异常必须如实记，不能吞掉也不能炸整次
            return {
                "query": question,
                "payload": {},
                "results": [],
                "elapsed_ms": round((time.perf_counter() - begin) * 1000, 1),
                "errors": [f"{type(exc).__name__}: {exc}"],
            }
        return {
            "query": question,
            "payload": payload,
            "results": list(payload.get("results") or []),
            "elapsed_ms": round((time.perf_counter() - begin) * 1000, 1),
            "errors": [str(item) for item in (payload.get("errors") or []) if str(item).strip()],
        }

    with ThreadPoolExecutor(
        max_workers=min(MAX_QUERIES, len(queries)), thread_name_prefix="dah-search"
    ) as pool:
        outcomes = list(pool.map(one, queries))

    # round-robin 合并 + URL 去重（只认首次出现；#fragment 与末尾 / 不算新 URL）
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    depth = max((len(outcome["results"]) for outcome in outcomes), default=0)
    for rank in range(depth):
        for outcome in outcomes:
            items = outcome["results"]
            if rank >= len(items):
                continue
            item = items[rank]
            url = str(item.get("url") or "").strip()
            fingerprint = url.split("#", 1)[0].rstrip("/")
            if fingerprint and fingerprint in seen:
                continue
            if fingerprint:
                seen.add(fingerprint)
            merged.append(item)
            if len(merged) >= limit:
                break
        if len(merged) >= limit:
            break

    per_query = [
        {
            "query": outcome["query"],
            "results": len(outcome["results"]),
            "elapsed_ms": outcome["elapsed_ms"],
            "errors": outcome["errors"],
        }
        for outcome in outcomes
    ]
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    pool_counts = {"web": 0, "api": 0}
    engines_hit: list[str] = []
    errors: list[str] = []
    degraded: list[str] = []
    for outcome in outcomes:
        payload = outcome["payload"]
        counts = payload.get("pool")
        if isinstance(counts, dict):
            pool_counts["web"] += int(counts.get("web") or 0)
            pool_counts["api"] += int(counts.get("api") or 0)
        for name in payload.get("engines") or []:
            if str(name) not in engines_hit:
                engines_hit.append(str(name))
        if payload.get("degraded"):
            degraded.append(f"{outcome['query']}: {payload['degraded']}")
        errors.extend(outcome["errors"])

    data: dict[str, Any] = {
        "queries": list(queries),
        "per_query": per_query,
        "results": merged[:limit],
        "pool": pool_counts,
        "route": "multi",
        "engines": engines_hit,
        "errors": errors,
        "degraded": degraded,
        "limit": limit,
        "elapsed_ms": elapsed_ms,
    }
    if not merged:
        why = "；".join(errors[:2]) or "各组上游都为空"
        return R.fail(
            f"联网检索无结果（{len(queries)} 组关键词都没捞到：{why}）",
            next_=(
                "把每组词缩到 2~4 个关键词再试；或先用单 query 验证引擎可用"
                "（切 params.web / params.apis 看是哪一侧挂）"
            ),
            key=[
                f"「{item['query']}」{item['results']} 条 / {R.duration(item['elapsed_ms'])}"
                + (f"（错误：{R.clip('；'.join(item['errors']), 60)}）" if item["errors"] else "")
                for item in per_query
            ],
            data=data,
        )

    with_snippet = R.env_flag(params, "snippets", False)
    key: list[str] = []
    if ignored_query:
        key.append(f"已按 queries 数组检索（{len(queries)} 组并发）；query 参数被忽略")
    if degraded:
        key.append(f"⚠ 部分组跑题：{R.clip('；'.join(degraded[:2]), 100)}——只当线索，别当依据")
    key.append(f"合并 {len(merged[:limit])} 条（去重后；各组原始共 {sum(len(item['results']) for item in outcomes)} 条）")
    # 每组一小节：模型必须能一眼看出「哪组词没捞到」，否则会以为所有词都搜过了
    for index, item in enumerate(per_query, 1):
        if item["results"]:
            tail = f"，错误：{R.clip('；'.join(item['errors']), 60)}" if item["errors"] else ""
            key.append(
                f"· 词 {index}/{len(per_query)}「{R.clip(item['query'], 40)}」{item['results']} 条，"
                f"{R.duration(item['elapsed_ms'])}{tail}"
            )
        else:
            tail = f"（{R.clip('；'.join(item['errors']), 60)}）" if item["errors"] else ""
            key.append(
                f"· 词 {index}/{len(per_query)}「{R.clip(item['query'], 40)}」0 条，"
                f"{R.duration(item['elapsed_ms'])} ⚠ 没捞到{tail}——换词重试，别拿这组当「没资料」"
            )
    for index, item in enumerate(merged[:limit], 1):
        url = str(item.get("url") or "").removeprefix("https://").removeprefix("http://")
        engines_text = ",".join(item.get("engines") or [])
        key.append(f"{index}. {R.clip(item.get('title'), 58)} — {url} [{engines_text}]")
        if with_snippet and item.get("snippet"):
            key.append(f"   {R.clip(item.get('snippet'), 110)}")
    slowest = max((item["elapsed_ms"] for item in per_query), default=0)
    evidence = [
        f"{len(queries)} 组并发：最慢一组 {R.duration(slowest)}，总 {R.duration(elapsed_ms)}；"
        f"web {pool_counts['web']} 条 / api {pool_counts['api']} 条",
        f"命中源：{','.join(engines_hit) or '—'}",
        f"总条数上限 limit={limit}（去重后 {len(merged[:limit])} 条）",
    ]
    if errors:
        evidence.append(f"⚠ 部分组未返回：{R.clip('；'.join(errors[:2]), 120)}")
    return R.ok(
        f"联网检索 {len(merged[:limit])} 条（{len(queries)} 组关键词并发合并，{R.duration(elapsed_ms)}）",
        key=key,
        evidence=evidence,
        next_=(
            "要读正文用 net(sub=html,url=…)；结论需 ≥2 个独立来源一致才写确定，"
            "没读过的页面不许当依据"
        ),
        data=data,
    )


def _search(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """联网检索：SearXNG 多引擎 + 直连引擎（mwmbl / sogou 移动版）+ 官方 API + 规范解析器，并发融合。

    与 `research` 的分工：`research` 给**带引用的研究结论**（本地 RAG + 证据缺口），
    `net search` 给**原始候选列表**（URL + 融合排序 + 来源标签），适合"先看有什么"。
    四个源以上同时命中同一 URL 会被合并并标 `共识`。

    **两个质量信号必须一起看**（2026-11-22 新增，起因是「问技术问题却得到词典释义」）：

    - `degraded`：非空表示整池被判「可能跑题」（如 `rare-token-miss:zstandard`）；
      此时结果可以看，但不能当依据，必须换关键词或换信息源。
    - `quality`：门禁明细（coverage / rare_recall / junk_ratio / verdict）。

    **多 query**（契约 `docs/WEB_PROVIDER.md` §3.1）：`params.queries=[词1, 词2, …]`（≤4）
    一次提交多组不同角度的关键词，内部 `ThreadPoolExecutor` 并发、按 rank 轮转去重合并，
    `data.per_query` 给出每组的条数/耗时/错误，`limit` 是**总**条数上限。与 `query` 同给时
    `queries` 优先（`query` 忽略）。只给一个 `query`（或 `queries` 只有 1 组）走下面这条
    老路径，输出形状与旧版**完全一致**（没有 `per_query`）——零回归。
    """
    from .. import search as web  # 延迟导入：家族模块 import 期保持零 I/O

    started = time.perf_counter()
    queries = _query_list(params)
    legacy_query = R.env_text(params, "query", "q", "text")
    if len(queries) > 1:
        return _search_multi(queries, params, budget, started, ignored_query=legacy_query)
    question = (queries[0] if queries else legacy_query) or str(task or "").strip()
    if not question:
        return R.fail(
            "net search 需要检索内容（query）",
            next_='示例：{"action":"net","params":{"sub":"search","query":"sqlite wal 并发读"}}',
            key=[
                "也接受 task 直接写问题",
                '要多组关键词并发：params.queries=["词1","词2"]（≤4）',
                "只要网页侧就传 web=true,apis=false",
            ],
        )
    limit = R.env_int(params, "limit", 6, minimum=1, maximum=15)
    engines = _engine_list(params)
    payload = web.search_all(
        question,
        limit=limit,
        endpoint=str(params.get("endpoint") or "") or web.DEFAULT_ENDPOINT,
        engines=engines or None,
        web=R.env_flag(params, "web", True),
        use_apis=R.env_flag(params, "apis", True),
    )
    results = payload.get("results") or []
    if not results:
        what = "上游全部为空" if not payload.get("errors") else "；".join(payload["errors"][:2])
        return R.fail(
            f"联网检索无结果（{what}）",
            next_=(
                "把问题缩成 2~4 个关键词重试；通用网页引擎在本机不可靠（Bing 已降级、"
                "其余封禁），换英文关键词或改用垂直源（arxiv/crossref/GitHub）更有效"
            ),
            key=[f"路由：{payload.get('route') or '—'}",
                 f"web pool={payload['pool']['web']} api pool={payload['pool']['api']}"],
            data=payload,
        )
    with_snippet = R.env_flag(params, "snippets", False)
    key: list[str] = []
    # 同给 query 与 queries 时必须说明谁生效：否则模型以为两个条件都检索过了
    if queries and legacy_query:
        key.append("已按 queries 数组检索（queries 优先）；query 参数被忽略")
    # 门禁告警放最前面：模型读结果前先知道「这批可能跑题」。
    quality = payload.get("quality") or {}
    if quality.get("verdict") and quality.get("verdict") != "ok":
        key.append(
            f"⚠ 批量质量：{quality['verdict']}（{quality.get('reason')}；"
            f"coverage={quality.get('coverage')} rare={quality.get('rare_recall')} "
            f"junk={quality.get('junk_ratio')}）—— 只当线索，别当依据"
        )
    rescue = payload.get("rescue") or {}
    if rescue.get("picked"):
        key.append(f"↻ 已自动改写重试：{rescue.get('picked')}"
                   f"（改善={'是' if rescue.get('improved') else '否'}）")
    elif rescue.get("improved"):
        # 定位词自救不走 pick_best 的「择优替换」，而是把补回来的候选**并入**池子重排。
        # 这条必须单独告诉模型：`picked` 为空但结果其实被救回来了，不写的话
        # 模型会以为看到的是原始检索顺序（进而以为那些页面上游就排在前面）。
        labels = [_rescue_label(item) for item in (rescue.get("tried") or [])
                  if str(item).startswith("rescue:locator:")]
        key.append(f"↻ 整池曾跑题，已用{'、'.join(labels) or '定位词'}补回候选并重排（改善=是）")
    for index, item in enumerate(results[:limit], 1):
        # URL 一律不截断：它是"下一步 net(html,url=…)"的输入，截一半就废了
        url = str(item.get("url") or "").removeprefix("https://").removeprefix("http://")
        engines_text = ",".join(item.get("engines") or [])
        key.append(f"{index}. {R.clip(item.get('title'), 58)} — {url} [{engines_text}]")
        if with_snippet and item.get("snippet"):
            key.append(f"   {R.clip(item.get('snippet'), 110)}")
    pool = payload["pool"]
    evidence = [
        f"web {pool['web']} 条 / api {pool['api']} 条，{R.duration(payload.get('elapsed_ms', 0))}",
        f"路由：{payload.get('route') or '—'}"
        + (f"；api 查询：{payload['api_query']}" if payload.get("api_query") else ""),
        f"命中源：{','.join(payload.get('engines') or []) or '—'}",
    ]
    if payload.get("degraded"):
        evidence.append(f"降级：{payload['degraded']}")
    if quality:
        evidence.append(
            f"质量门禁：{quality.get('verdict')}/{quality.get('reason')} "
            f"cov={quality.get('coverage')} rare={quality.get('rare_recall')} "
            f"junk={quality.get('junk_ratio')} domains={quality.get('distinct_domains')}"
        )
    if payload.get("rescue", {}).get("tried"):
        evidence.append("自救尝试："
                        + "、".join(_rescue_label(item) for item in payload["rescue"]["tried"]))
    # 「部分源没返回」必须在结果非空时也说出来：否则模型看到干脆的 ok，
    # 不知道这一轮其实缺了 mdn/mslearn/hn（或某条 API）的结果，会误以为"这就是全部"。
    # 只在全空时才报错（下面那个 what 分支）是不够的——那已经调用失败了。
    leg_errors = [str(item) for item in (payload.get("errors") or []) if str(item).strip()]
    if leg_errors and results:
        shown = "；".join(leg_errors[:2])
        more = f" 等 {len(leg_errors)} 项" if len(leg_errors) > 2 else ""
        evidence.append(f"⚠ 部分源未返回：{R.clip(shown, 120)}{more}")
    if payload.get("throttled"):
        evidence.append("网页侧全空且无报错：上游限流，稍后重试或直接看缓存")
    for name, quota in (payload.get("quota") or {}).items():
        if quota:
            evidence.append(f"{name} 配额：{quota}")
    return R.ok(
        f"联网检索 {len(results)} 条（web {pool['web']} + api {pool['api']}，"
        f"{R.duration(payload.get('elapsed_ms', 0))}）",
        key=key,
        evidence=evidence,
        next_=(
            "要读正文用 net(sub=html,url=…)；结论需 ≥2 个独立来源一致才写确定，"
            "没读过的页面不许当依据"
        ),
        data=payload,
    )


_SUB = {
    "get": _get,
    "post": _post,
    "head": _head,
    "download": _download,
    "html": _html,
    "links": _links,
    "api": _api,
    "search": _search,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """统一入口：按 sub 分发；未知 sub 由 Registry 兜底，这里双保险。"""

    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(
            f"net 不支持子命令 {sub}",
            next_="可用：get/post/head/download/html/links/api/search",
            key=[f"sub 取值：{'/'.join(_SUB)}"],
        )
    return handler(task, params or {}, int(budget or 0))
