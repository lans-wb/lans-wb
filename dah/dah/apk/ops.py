"""dah/apk/ops.py — APK 高层操作（MCP 接线由 toolgroup 负责，这里只给确定性函数）。

统一返回 ``{"ok": bool, "summary": str, "data": {...}, "next": str}``：

- 失败一定有可执行的 ``next``（缺什么参数、该换什么子命令）；
- ``summary`` 是一句话结论（带关键数字），细节放 ``data``；
- 不抛异常给调用方（内部各层抛 ``ApkError``/``AxmlError``/``SignError``，这里统一兜住）。

不做的事：不破解、不绕 DRM/授权校验、不改别人的签名证书、不上传任何内容。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import arsc as apk_arsc
from . import axml
from . import dex as apk_dex
from . import sign as apk_sign
from . import zip as apk_zip

__all__ = [
    "manifest",
    "list_entries",
    "read_entry",
    "extract",
    "replace_files",
    "repack",
    "sign_apk",
    "verify_apk",
    "diff",
    "capabilities",
    "list_ops",
]

#: 直接当文本回显的扩展名（其余按 hex/strings 预览）。
_TEXT_SUFFIXES = {
    ".txt", ".json", ".js", ".mjs", ".cjs", ".ts", ".css", ".html", ".htm", ".md",
    ".xml", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".csv", ".properties", ".idl",
    ".java", ".kt", ".sh", ".pro", ".map", ".graphql", ".sql", ".patch", ".bcmap",
}
#: 只给摘要（需要专门解析器）的扩展名。
_SUMMARY_SUFFIXES = {
    ".arsc": "资源表（resources.arsc）需要专门的 ARSC 解析器，本工具只报大小与头部",
    ".dex": "DEX 字节码需要 dexdump/baksmali 等外部工具，本工具只报大小与头部",
    ".odex": "odex/vdex 需要外部工具，本工具只报大小",
    ".vdex": "odex/vdex 需要外部工具，本工具只报大小",
}
_MAX_LIST = 300
_MAX_TEXT = 20_000


def _ok(summary: str, data: dict[str, Any] | None = None, next_: str = "") -> dict[str, Any]:
    return {"ok": True, "summary": summary, "data": data or {}, "next": next_}


def _fail(summary: str, next_: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "summary": summary, "data": data or {}, "next": next_}


def _require_apk(path: str | Path) -> tuple[apk_zip.Archive | None, dict[str, Any] | None]:
    """打开 APK；失败直接返回可读失败的 payload。"""
    target = Path(path)
    if not target.exists():
        return None, _fail(
            f"APK 不存在：{target}",
            "确认路径；需要列目录可用 action=file sub=list",
        )
    try:
        archive = apk_zip.read_archive(target)
    except apk_zip.ApkError as exc:
        return None, _fail(f"不是可解析的 APK/ZIP：{exc}", "确认文件是 .apk/.zip；损坏文件请重新下载")
    return archive, None


# ---------------------------------------------------------------------------
# manifest
# ---------------------------------------------------------------------------
_ANDROID_ATTR = re.compile(r"^android:")


def _attr(element: Any, name: str) -> str:
    """取属性值，按**本地名**匹配。

    ElementTree 解析会把 ``android:versionCode`` 变成
    ``{http://schemas.android.com/apk/res/android}versionCode``，
    所以不能直接按带前缀的键取。
    """
    if element is None:
        return ""
    for key, value in element.attrib.items():
        local = key.rsplit("}", 1)[-1] if "}" in key else key.split(":")[-1]
        if local == name:
            return str(value)
    return ""


def manifest(path: str | Path) -> dict[str, Any]:
    """解出 AndroidManifest 的关键信息：包名/版本/SDK/权限/组件计数与完整 XML。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        raw = apk_zip.read_entry(archive, "AndroidManifest.xml")
    except apk_zip.EntryNotFound:
        return _fail("APK 里没有 AndroidManifest.xml", "确认这是 Android 应用包（不是普通 zip）")
    if not axml.is_axml(raw):
        text = raw.decode("utf-8", "replace")
        return _ok(
            "AndroidManifest.xml 是明文 XML（未编译）",
            {"compiled": False, "xml": text, "bytes": len(raw)},
            "明文 manifest 通常来自测试包；可用 params.text 直接改",
        )
    try:
        xml_text = axml.decode(raw)
    except axml.AxmlError as exc:
        return _fail(f"AXML 解码失败：{exc}", "用 action=decode 先看文件头；或提供原始 aapt2 产物")

    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:  # pragma: no cover - 自己生成的结构一般合法
        return _fail(f"解码后的 XML 无法解析：{exc}", "把 data.xml 贴出来看结构")

    package = root.attrib.get("package", "")
    version_code = _attr(root, "versionCode")
    version_name = _attr(root, "versionName")
    uses_sdk = root.find("uses-sdk")
    min_sdk = _attr(uses_sdk, "minSdkVersion") if uses_sdk is not None else ""
    target_sdk = _attr(uses_sdk, "targetSdkVersion") if uses_sdk is not None else ""

    permissions = [
        _attr(node, "name") for node in root.findall("uses-permission")
        if _attr(node, "name")
    ]
    perm_prefix = "android.permission."
    named = [item for item in permissions if not item.startswith(perm_prefix)]
    simple = [item[len(perm_prefix):] for item in permissions if item.startswith(perm_prefix)]

    application = root.find("application")
    components: dict[str, list[str]] = {}
    for tag in ("activity", "activity-alias", "service", "receiver", "provider"):
        if application is None:
            break
        names = [_attr(node, "name") for node in application.findall(tag) if _attr(node, "name")]
        if names:
            components[tag] = names

    app_label = _attr(application, "label") if application is not None else ""
    app_icon = _attr(application, "icon") if application is not None else ""
    component_total = sum(len(items) for items in components.values())
    data = {
        "compiled": True,
        "package": package,
        "version_code": version_code,
        "version_name": version_name,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "permissions": permissions,
        "permissions_count": len(permissions),
        "components": components,
        "components_count": component_total,
        "application_label": app_label,
        "application_icon": app_icon,
        "manifest_bytes": len(raw),
        "xml": xml_text,
    }
    summary = (
        f"{package or '未知包名'} v{version_name or '?'}({version_code or '?'})，"
        f"minSdk {min_sdk or '?'}/targetSdk {target_sdk or '?'}，"
        f"权限 {len(permissions)} 个，组件 {component_total} 个"
    )
    return _ok(summary, data, "改 manifest 用 replace-files（传 XML 文本会自动编译回二进制）")


# ---------------------------------------------------------------------------
# list / read
# ---------------------------------------------------------------------------
def list_entries(path: str | Path, pattern: str = "", limit: int = _MAX_LIST) -> dict[str, Any]:
    """列出条目（可按 glob/子串过滤），保持原顺序。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    names = archive.names
    matched = names
    if pattern:
        regex = None
        try:
            regex = re.compile(pattern)
        except re.error:
            regex = None
        needle = pattern.replace("*", "")

        def hit(name: str) -> bool:
            path_pattern = pattern
            if any(char in path_pattern for char in "*?[]"):
                import fnmatch

                if fnmatch.fnmatch(name, path_pattern):
                    return True
            if regex is not None and regex.search(name):
                return True
            return bool(needle) and needle in name

        matched = [name for name in names if hit(name)]
    shown = matched[:max(1, int(limit))]
    data = {
        "total": len(names),
        "matched": len(matched),
        "shown": len(shown),
        "truncated": len(matched) > len(shown),
        "entries": [
            entry.as_dict() for entry in archive.entries if entry.name in set(shown)
        ][: len(shown)],
        "names": shown,
    }
    summary = f"APK 共 {len(names)} 个条目" + (f"，匹配 {len(matched)} 个" if pattern else "")
    if len(matched) > len(shown):
        summary += f"（只显示前 {len(shown)}）"
    return _ok(summary, data, "按名字读内容用 read-entry；批量取出用 extract")


def _hexdump(data: bytes, *, limit: int = 256) -> str:
    lines: list[str] = []
    for offset in range(0, min(len(data), limit), 16):
        chunk = data[offset:offset + 16]
        hex_part = " ".join(f"{byte:02x}" for byte in chunk)
        text_part = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in chunk)
        lines.append(f"{offset:08x}  {hex_part:<47}  {text_part}")
    if len(data) > limit:
        lines.append(f"…共 {len(data)} 字节，只显示前 {limit}")
    return "\n".join(lines)


def _strings_preview(data: bytes, *, minimum: int = 4, limit: int = 20) -> list[str]:
    found = re.findall(rb"[\x20-\x7e]{%d,}" % minimum, data[:65536])
    out: list[str] = []
    for item in found:
        text = item.decode("ascii", "replace")
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def read_entry(path: str | Path, name: str, limit: int = 60) -> dict[str, Any]:
    """读单个条目：二进制 XML 解成 XML、文本按文本、其余给 hex/strings 预览。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        raw = apk_zip.read_entry(archive, name)
    except apk_zip.EntryNotFound:
        return _fail(
            f"APK 里没有条目 {name}",
            "用 list-entries 先确认名字（注意大小写与前导斜杠）",
        )
    suffix = Path(name).suffix.lower()
    entry = archive.entry(name)
    base = {
        "name": name,
        "bytes": len(raw),
        "file_size": entry.file_size,
        "compress_size": entry.compress_size,
        "method": entry.method,
        "crc": f"{entry.crc:08x}",
    }
    if suffix == ".xml" and axml.is_axml(raw):
        try:
            text = axml.decode(raw)
        except axml.AxmlError as exc:
            return _fail(f"AXML 解码失败：{exc}", "先 action=decode 看头部；或该 xml 是加密/特殊格式",
                         base)
        return _ok(
            f"{name} 是二进制 XML，已解码成 {len(text)} 字符文本",
            {**base, "kind": "axml", "xml": text},
            "改完可用 replace-files 传 XML 文本自动编译回二进制",
        )
    if suffix in _SUMMARY_SUFFIXES:
        return _ok(
            f"{name}：{len(raw):,} 字节（{_SUMMARY_SUFFIXES[suffix]}）",
            {**base, "kind": "binary-summary", "head_hex": raw[:32].hex(),
             "note": _SUMMARY_SUFFIXES[suffix]},
            "需要深入解析请用对应专业工具；本工具诚实只报头部",
        )
    if suffix in _TEXT_SUFFIXES:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", "replace")
        shown = text[:max(1, int(limit)) * 200]
        return _ok(
            f"{name}：文本 {len(text):,} 字符",
            {**base, "kind": "text", "text": shown[: _MAX_TEXT], "truncated": len(text) > len(shown)},
            "改文本用 replace-files",
        )
    lines = _hexdump(raw)
    return _ok(
        f"{name}：二进制 {len(raw):,} 字节（hex/strings 预览）",
        {**base, "kind": "binary", "hexdump": lines, "strings": _strings_preview(raw)},
        "要完整取出用 extract",
    )


# ---------------------------------------------------------------------------
# extract / replace / repack
# ---------------------------------------------------------------------------
def extract(
    path: str | Path,
    out_dir: str | Path,
    *,
    names: Sequence[str] | None = None,
    pattern: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """按名字或 glob 取出一批条目到 ``out_dir``（保留相对路径）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    targets: list[str]
    if names:
        targets = [str(item) for item in names]
    elif pattern:
        import fnmatch

        targets = [name for name in archive.names if fnmatch.fnmatch(name, pattern)][:limit]
    else:
        return _fail("没有指定要取出的条目", "传 names=[...] 或 pattern=\"assets/*\"（或先用 list-entries 看）")
    if not targets:
        return _fail("没有条目命中", "换 pattern；用 list-entries 先看名字")
    written: list[dict[str, Any]] = []
    for name in targets[:limit]:
        try:
            item = apk_zip.extract(archive, name, out_dir)
        except apk_zip.ApkError as exc:
            written.append({"name": name, "ok": False, "error": str(exc)})
            continue
        written.append({"name": name, "ok": True, "path": item["path"], "bytes": item["bytes"]})
    good = [item for item in written if item.get("ok")]
    return _ok(
        f"取出 {len(good)}/{len(written)} 个条目到 {out_dir}",
        {"out_dir": str(out_dir), "written": written, "total": len(written)},
        "改完用 replace-files 打回去（.xml 会按二进制 XML 自动编译）",
    )


def repack(
    path: str | Path,
    out_path: str | Path,
    *,
    strip_sig: bool = False,
    align: bool = False,
    page: int = apk_zip.DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """原样重打包（可去旧签名 / 做 zipalign）。无变更时默认字节级一致。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    try:
        result = apk_zip.replace(
            path, out_path, {}, strip_sig=strip_sig, align=align, page=page,
        )
    except apk_zip.ApkError as exc:
        return _fail(f"重打包失败：{exc}", "确认输出路径可写；ZIP64/加密包本工具不支持")
    summary = f"重打包 {result['entries']} 个条目 → {out_path}"
    if result.get("identical"):
        summary += "（与原文件字节级一致）"
    if result.get("removed"):
        summary += f"，移除旧签名 {len(result['removed'])} 个文件"
    return _ok(
        summary,
        result,
        "改完要能装回手机必须重新签名：用 sign 子命令",
    )


def _looks_like_axml(payload: bytes) -> bool:
    return len(payload) >= 8 and payload[0] == 0x03 and payload[1] == 0x00


def replace_files(
    path: str | Path,
    out_path: str | Path,
    changes: Mapping[str, str | bytes],
    *,
    strip_sig: bool = True,
    align: bool = True,
    page: int = apk_zip.DEFAULT_PAGE_SIZE,
    key: apk_sign.SigningKey | None = None,
    key_path: str | Path | None = None,
    v1: bool = True,
    v2: bool = True,
) -> dict[str, Any]:
    """替换/新增条目并重打包（可选直接签名）。

    目标条目原本是**二进制 XML** 而传入的是 XML 文本时，自动调用 ``axml.encode``
    并用原文件的资源 id 映射重新编译（这点很关键：丢了资源映射 Android 可能忽略属性）。
    """
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    if not changes:
        return _fail("没有要替换的内容", '传 changes={"assets/a.txt": "新内容"}')

    prepared: dict[str, bytes] = {}
    compiled: list[str] = []
    added: list[str] = []
    for name, payload in changes.items():
        if isinstance(payload, str):
            original: bytes | None = None
            try:
                entry = archive.entry(name)
                original = apk_zip.read_entry(archive, name)
                del entry
            except apk_zip.ApkError:
                original = None
            if original is not None and _looks_like_axml(original):
                try:
                    payload = axml.encode(payload, template=original)
                    compiled.append(name)
                except axml.AxmlError as exc:
                    return _fail(
                        f"{name} 的 XML 编译失败：{exc}",
                        "先 read-entry 看解码结果，改好 XML 语法再提交",
                    )
            else:
                payload = payload.encode("utf-8")
        else:
            payload = bytes(payload)
        if name not in archive.names:
            added.append(name)
        prepared[name] = payload

    signing_key = key
    if signing_key is None and key_path:
        try:
            signing_key = apk_sign.load_key(key_path)
        except apk_sign.SignError as exc:
            return _fail(f"读密钥失败：{exc}", "确认 PEM 路径与密码；没有密钥可先生成（sign 子命令支持自动生成）")

    if signing_key is not None:
        try:
            result = apk_sign.sign_apk(
                path, out_path, signing_key, v1=v1, v2=v2, align=align, page=page, changes=prepared,
            )
        except (apk_sign.SignError, apk_zip.ApkError) as exc:
            return _fail(f"替换后签名失败：{exc}", "先不签名重打包确认内容正确，再单独排查签名")
        return _ok(
            f"替换 {len(prepared)} 个条目并签名 → {out_path}",
            {**result, "compiled_xml": compiled, "added": added},
            "verify 校验签名；装到手机前确认 minSdk 与 targetSdk 匹配设备",
        )

    try:
        result = apk_zip.replace(
            path, out_path, prepared, strip_sig=strip_sig, align=align, page=page,
        )
    except apk_zip.ApkError as exc:
        return _fail(f"重打包失败：{exc}", "确认输出路径可写；条目名要与原 APK 完全一致")
    summary = f"替换 {len(result['changed'])} 个条目/新增 {len(result.get('added') or [])} 个 → {out_path}"
    if compiled:
        summary += f"（其中 {len(compiled)} 个 XML 已重新编译为二进制）"
    return _ok(
        summary,
        {**result, "compiled_xml": compiled, "added": added},
        "签名已被移除（strip_sig 默认开）；要装回手机请用 sign 或传 key_path 直接签",
    )


# ---------------------------------------------------------------------------
# sign / verify / diff
# ---------------------------------------------------------------------------
def sign_apk(
    path: str | Path,
    out_path: str | Path,
    *,
    key_path: str | Path | None = None,
    key_password: str | None = None,
    generate: bool = True,
    common_name: str = "DAH Debug",
    v1: bool = True,
    v2: bool = True,
    align: bool = True,
    page: int = apk_zip.DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """给 APK 签名（v1/v2 可分别开关）；没给密钥且 ``generate`` 为真则现生成自签名密钥。"""
    if not apk_sign.has_cryptography():
        return _fail(
            "签名需要 cryptography（本机未安装）",
            "pip install cryptography -i https://pypi.tuna.tsinghua.edu.cn/simple",
        )
    try:
        if key_path:
            signing_key = apk_sign.load_key(key_path, key_password)
        elif generate:
            signing_key = apk_sign.generate_key(2048, common_name=common_name)
        else:
            return _fail("没有可用的签名密钥", "传 key_path 指向 PEM，或允许自动生成（generate=true）")
    except apk_sign.SignError as exc:
        return _fail(f"准备密钥失败：{exc}", "换一个可读的 PEM 路径；密码错误就传 key_password")
    try:
        result = apk_sign.sign_apk(
            path, out_path, signing_key, v1=v1, v2=v2, align=align, page=page,
        )
    except (apk_sign.SignError, apk_zip.ApkError) as exc:
        return _fail(f"签名失败：{exc}", "确认原 APK 可解析、输出路径可写")
    summary = f"已签名（{'v1+' if v1 else ''}{'v2' if v2 else ''}）→ {out_path}，{result['bytes']:,} 字节"
    return _ok(
        summary,
        {**result, "key_subject": signing_key.subject(), "self_signed": True},
        "自签名证书不等于受信任 CA；装到手机会提示未知来源，属正常",
    )


def arsc_summary(path: str | Path) -> dict[str, Any]:
    """看 APK 里的资源表：包名/类型分布/字符串池/前若干条目（不解包整个 APK）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        data = apk_zip.read_entry(archive, "resources.arsc")
    except (apk_zip.EntryNotFound, apk_zip.ApkError) as exc:
        return _fail(f"读不到 resources.arsc：{exc}",
                     "这个 APK 可能没有资源表（纯 native/静态包）；先 apk-list 确认条目")
    try:
        summary = apk_arsc.summarize(data)
    except apk_arsc.ArscError as exc:
        return _fail(f"资源表解析失败：{exc}", "表结构不常见（可能被加固/混淆）；先用 apk-read 看头部")
    lines = [f"{item['name']}（id=0x{item['id']:02x}，{item['types']} 类 / {item['keys']} 键）"
             for item in summary["packages"]]
    summary.update({"path": str(path), "summary_lines": lines})
    return _ok(
        f"资源表：{summary['entry_count']} 条、{summary['string_count']} 个字符串、"
        f"{len(summary['packages'])} 个包",
        data=summary,
        next_=f"按类型：{summary['by_type']}；改字符串用 apk-arsc-patch（key 传 type/key）",
    )


def _ok_summary(path: str | Path, summary: dict[str, Any]) -> dict[str, Any]:
    return _ok(
        f"资源表：{summary['entry_count']} 条、{summary['string_count']} 个字符串、"
        f"{len(summary['packages'])} 个包",
        "按类型：" + str(summary["by_type"]) + "；改字符串用 apk-arsc-patch",
        {**summary, "path": str(path)},
    )


def _ok_summary(path: str | Path, summary: dict[str, Any]) -> dict[str, Any]:
    return _ok(
        f"资源表：{summary['entry_count']} 条、{summary['string_count']} 个字符串、"
        f"{len(summary['packages'])} 个包",
        "按类型：" + str(summary["by_type"]) + "；改字符串用 apk-arsc-patch",
        {**summary, "path": str(path)},
    )


def arsc_find(path: str | Path, query: str = "", *, type_: str = "",
              limit: int = 40) -> dict[str, Any]:
    """在资源表里搜条目（按 ``type/key`` 与解码值匹配）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        data = apk_zip.read_entry(archive, "resources.arsc")
        result = apk_arsc.find(data, query, type_=type_, limit=limit)
    except (apk_zip.EntryNotFound, apk_zip.ApkError) as exc:
        return _fail(f"读不到 resources.arsc：{exc}", "确认这个 APK 有资源表")
    except apk_arsc.ArscError as exc:
        return _fail(f"资源表解析失败：{exc}", "表结构不常见；先 apk-arsc 看摘要")
    if not result["ok"]:
        return _fail(f"没匹配到资源条目（{query!r}）",
                     "用 apk-arsc 不加 query 先看有哪些 type/key；再按 type 过滤")
    return _ok(
        f"资源条目 {result['total']} 条（共 {result['entry_count']} 条）",
        data=result,
        next_="改字符串值用 apk-arsc-patch（key 传 type/key）",
    )


def arsc_patch(path: str | Path, out_path: str | Path, entry: str, value: str) -> dict[str, Any]:
    """改一个字符串资源的值，并写回 APK（默认去旧签名；要装机得再 apk-sign）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        data = apk_zip.read_entry(archive, "resources.arsc")
        patched = apk_arsc.patch_string(data, entry, value)
    except apk_zip.EntryNotFound as exc:
        return _fail(f"读不到 resources.arsc：{exc}", "确认这个 APK 有资源表")
    except apk_arsc.ArscError as exc:
        return _fail(f"改写失败：{exc}",
                     "先用 apk-arsc 加 query 确认 type/key；非字符串条目（颜色/尺寸/引用）不支持改写")
    try:
        written = apk_zip.replace(Path(path), Path(out_path),
                                  {"resources.arsc": patched["arsc"]},
                                  strip_sig=True, align=True)
    except apk_zip.ApkError as exc:
        return _fail(f"写回 APK 失败：{exc}", "确认 out 路径可写且未被占用")
    except OSError as exc:
        return _fail(f"写文件失败：{exc}", "确认磁盘可写、目标路径在允许根内")
    shared = patched.get("shared") or []
    note = ""
    if len(shared) > 1:
        note = f"同一个字符串被 {len(shared)} 个条目共享，全部一起变了：{shared}"
    return _ok(
        f"已改 {patched['entry']['name']}：{patched['old']!r} → {value!r} → {out_path}",
        data={**patched, "out": str(out_path), "size": getattr(written, "size", None),
              "shared": shared, "note": note},
        next_=(note + "；" if note else "") + "签名已移除，装机前必须 apk-sign",
    )


def _arsc_writeback(path: str | Path, out_path: str | Path, result: dict[str, Any],
                    action: str) -> dict[str, Any]:
    """把 arsc 模块改好的字节写回一个新 APK（去旧签名 + 页对齐）。"""
    if not result.get("ok"):
        return _fail(f"{action}失败：{result.get('error') or '未知原因'}",
                     "先用 apk-arsc-find 确认 type/key 与类型；类型不兼容会被拒绝（不改任何字节）")
    new_bytes = result.get("arsc")
    if result.get("dry_run") or new_bytes is None:
        return _ok(f"{action}预览（未落盘）：{result.get('note') or ''}",
                   data=result, next_="确认后去掉 dry_run 再跑一次")
    try:
        written = apk_zip.replace(Path(path), Path(out_path),
                                  {"resources.arsc": new_bytes},
                                  strip_sig=True, align=True)
    except apk_zip.ApkError as exc:
        return _fail(f"写回 APK 失败：{exc}", "确认 out 路径可写且未被占用")
    except OSError as exc:
        return _fail(f"写文件失败：{exc}", "确认磁盘可写、目标路径在允许根内")
    return _ok(
        f"{action}完成 → {out_path}",
        data={**result, "out": str(out_path), "size": getattr(written, "size", None)},
        next_="签名已移除，装机前必须 apk-sign",
    )


def arsc_set(path: str | Path, out_path: str | Path, key: str, value: Any,
             *, kind: str = "", dry_run: bool = False) -> dict[str, Any]:
    """改**既有**资源条目的值：string / color / integer / bool / dimension，写回 APK。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        data = apk_zip.read_entry(archive, "resources.arsc")
        result = apk_arsc.patch_value(data, key, value, kind=kind or None, dry_run=dry_run)
    except (apk_zip.EntryNotFound, apk_zip.ApkError) as exc:
        return _fail(f"读不到 resources.arsc：{exc}", "确认这个 APK 有资源表")
    except apk_arsc.ArscError as exc:
        return _fail(f"改写失败：{exc}", "先用 apk-arsc-find 确认 type/key")
    return _arsc_writeback(path, out_path, result, "改资源值")


def arsc_add(path: str | Path, out_path: str | Path, value: Any,
             *, name: str = "", dry_run: bool = False) -> dict[str, Any]:
    """在 string 类型下**新增**一条资源条目（重建字符串池 + typeSpec + entryOffsets）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        data = apk_zip.read_entry(archive, "resources.arsc")
        result = apk_arsc.add_string(data, value, name=name or None, dry_run=dry_run)
    except (apk_zip.EntryNotFound, apk_zip.ApkError) as exc:
        return _fail(f"读不到 resources.arsc：{exc}", "确认这个 APK 有资源表")
    except apk_arsc.ArscError as exc:
        return _fail(f"新增条目失败：{exc}", "表结构不常见；先 apk-arsc 看摘要")
    return _arsc_writeback(path, out_path, result, "新增字符串资源")


def arsc_remove(path: str | Path, out_path: str | Path, key: str,
                *, dry_run: bool = False) -> dict[str, Any]:
    """把条目置空（TYPE_NULL 占位，**不压缩条目**，条目数不变）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    try:
        data = apk_zip.read_entry(archive, "resources.arsc")
        result = apk_arsc.remove_string(data, key, dry_run=dry_run)
    except (apk_zip.EntryNotFound, apk_zip.ApkError) as exc:
        return _fail(f"读不到 resources.arsc：{exc}", "确认这个 APK 有资源表")
    except apk_arsc.ArscError as exc:
        return _fail(f"置空条目失败：{exc}", "先用 apk-arsc-find 确认 type/key")
    return _arsc_writeback(path, out_path, result, "置空资源条目")


def dex_summary(path: str | Path, *, dex_name: str = "") -> dict[str, Any]:
    """看 APK 里所有 dex 的结构摘要（类/方法/字符串计数 + 类名列表）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    names = [name for name in archive.names
             if re.fullmatch(r"classes\d*\.dex", name.rsplit("/", 1)[-1])]
    if dex_name:
        names = [name for name in names if name == dex_name]
    if not names:
        return _fail("这个 APK 里没有 classes*.dex",
                     "纯 native/资源包可能没有 dex；先 apk-list 确认条目")
    results: list[dict[str, Any]] = []
    for name in sorted(names):
        try:
            data = apk_zip.read_entry(archive, name)
            summary = apk_dex.summarize(data)
        except (apk_zip.EntryNotFound, apk_zip.ApkError) as exc:
            results.append({"dex": name, "ok": False, "error": str(exc)})
            continue
        except apk_dex.DexError as exc:
            results.append({"dex": name, "ok": False, "error": str(exc)})
            continue
        summary["dex"] = name
        results.append(summary)
    good = [item for item in results if item.get("ok")]
    if not good:
        return _fail("所有 dex 都解析失败", data={"dexes": results},
                     next_="可能是 compact dex(cdex)/加固壳；先 apk-read 看文件头")
    classes = sum(item.get("classes", 0) for item in good)
    methods = sum(item.get("methods", 0) for item in good)
    return _ok(
        f"{len(good)} 个 dex：{classes} 个类、{methods} 个 method_id",
        data={"dexes": results},
        next_="看某个类的全部方法用 apk-dex-methods（class 传类名片段）",
    )


def dex_find(path: str | Path, query: str = "", *, dex_name: str = "",
             limit: int = 30) -> dict[str, Any]:
    """在 dex 里按类名/方法名搜索（不区分大小写，可只给片段）。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    names = [name for name in archive.names
             if re.fullmatch(r"classes\d*\.dex", name.rsplit("/", 1)[-1])]
    if dex_name:
        names = [name for name in names if name == dex_name]
    if not names:
        return _fail("这个 APK 里没有 classes*.dex", "先 apk-list 确认条目")
    hits: list[dict[str, Any]] = []
    for name in sorted(names):
        try:
            data = apk_zip.read_entry(archive, name)
            result = apk_dex.find(data, query, limit=limit)
        except (apk_zip.EntryNotFound, apk_zip.ApkError, apk_dex.DexError):
            continue
        for item in result["results"]:
            item["dex"] = name
            hits.append(item)
        if len(hits) >= limit:
            break
    if not hits:
        return _fail(f"没找到匹配 {query!r} 的类/方法",
                     next_="用 apk-dex 先看类名列表；query 可只给片段（如 MainActivity）")
    return _ok(
        f"命中 {len(hits)} 个类（query={query!r}）",
        data={"results": hits[:limit], "query": query},
        next_="看某个类的全部方法用 apk-dex-methods（含签名与 code_off）",
    )


def dex_methods(path: str | Path, class_query: str, *, dex_name: str = "",
                limit: int = 60) -> dict[str, Any]:
    """列出某类的全部方法与字段（签名 + code_off）——改 smali/dex 前的定位入口。"""
    archive, failure = _require_apk(path)
    if failure is not None:
        return failure
    assert archive is not None
    names = [name for name in archive.names
             if re.fullmatch(r"classes\d*\.dex", name.rsplit("/", 1)[-1])]
    if dex_name:
        names = [name for name in names if name == dex_name]
    if not names:
        return _fail("这个 APK 里没有 classes*.dex", "先 apk-list 确认条目")
    found: list[dict[str, Any]] = []
    for name in sorted(names):
        try:
            data = apk_zip.read_entry(archive, name)
            result = apk_dex.methods_of(data, class_query, limit=limit)
        except (apk_zip.EntryNotFound, apk_zip.ApkError, apk_dex.DexError):
            continue
        for item in result["classes"]:
            item["dex"] = name
            found.append(item)
        if found:
            break
    if not found:
        return _fail(f"没找到类 {class_query!r}",
                     next_="用 apk-dex-find 先搜类名（可只给片段）；类名区分大小写不敏感")
    return _ok(
        f"{found[0]['class']}：{found[0]['method_count']} 个方法、{len(found[0]['fields'])} 个字段"
        f"（dex={found[0]['dex']}）",
        data={"classes": found, "query": class_query},
        next_="code_off 是方法体在 dex 内的偏移；要改 smali 需要外部工具，本工具只做定位",
    )


def verify_apk(path: str | Path) -> dict[str, Any]:
    """校验签名：v1/v2 分别给结论与证据（不假成功）。"""
    try:
        result = apk_sign.verify(path)
    except apk_sign.SignError as exc:
        return _fail(f"校验失败：{exc}", "确认是 APK 文件；损坏文件先重新下载")
    summary = str(result.get("summary") or "")
    # 通用「校验器自身局限」提升机制：sign.verify_* 若在某个 scheme 上声明了 digest_caveat
    # （表示「这台工具的结论不足以判定用户文件」），必须提到 summary 里，
    # 否则模型只会看到「校验未通过」，进而对用户说「你的 APK 被改过」——
    # 那是把工具缺陷讲成对用户文件的断言，属于必须避免的误判。
    # 现状：v2 分块摘要已与 apksig 8.6.0 对齐、v1 已支持 SHA-1，正常路径下 caveat 为空。
    caveat = next(
        (str(result[key].get("digest_caveat") or "") for key in ("v2", "v1")
         if isinstance(result.get(key), dict) and result[key].get("digest_caveat")),
        "",
    )
    if caveat and "摘要" in summary:
        summary = f"{summary}（摘要不符不足以断定被改：{caveat}）"
    next_ = "要重新分发请用 sign 重新签名" if not result["ok"] else "签名有效"
    if result.get("hint"):
        next_ = result["hint"]
    if caveat:
        next_ = caveat
    return _ok(summary, {**result, "digest_caveat": caveat}, next_) if result["ok"] else _fail(
        summary, next_, {**result, "digest_caveat": caveat},
    )


def diff(left: str | Path, right: str | Path) -> dict[str, Any]:
    """逐条目比对两个 APK（新增/缺失/内容变化）。"""
    try:
        result = apk_zip.compare_archives(left, right)
    except apk_zip.ApkError as exc:
        return _fail(f"比对失败：{exc}", "确认两个文件都是可解析的 APK")
    summary = (
        "两个 APK 条目完全一致"
        if result["same"]
        else f"新增 {len(result['added'])}、缺失 {len(result['removed'])}、内容变化 {len(result['changed'])}"
    )
    return _ok(
        summary,
        result,
        "要确认某个条目是不是被替换过，看 changed 列表",
    )


# ---------------------------------------------------------------------------
# 能力清单
# ---------------------------------------------------------------------------
def list_ops() -> list[str]:
    """本模块对外函数名（供 capabilities() 汇总）。"""
    return [
        "manifest", "list-entries", "read-entry", "extract",
        "replace-files", "repack", "sign", "verify", "diff",
        "arsc", "arsc-find", "arsc-patch",
    ]


def capabilities() -> dict[str, Any]:
    """能力 + 诚实边界（供 dah_help / capability 报告）。"""
    return {
        "ops": list_ops(),
        "zip": ["open_apk", "read_entry", "extract", "replace", "compare_archives"],
        "axml": ["decode", "encode", "describe"],
        "sign": apk_sign.describe(),
        "arsc": apk_arsc.describe(),
        "boundaries": [
            "不支持 ZIP64（>65535 条目或 >4GB）与加密条目",
            "resources.arsc 只解析既有条目与字符串值；不新增/删除资源条目，"
            "改色值/尺寸/引用（非字符串）不支持",
            "同一个字符串被多条共享时改动会一起生效（patch 会列出受影响条目）",
            "DEX/ODEX 只报头部，需要 baksmali/dexdump 等外部工具",
            "签名只做 v1/v2；v3/v4 只识别不签",
            "自签名证书不等于受信任 CA",
        ],
    }
