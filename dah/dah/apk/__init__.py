"""dah/apk — 纯 Python 的 Android APK 处理内核（解包 / 二进制 XML / 重打包 / 签名）。

四个层次，每层都能单独用：

- :mod:`dah.apk.zip`：ZIP 结构读写、**无损重建**（未变更条目复用原始压缩字节）、
  strip_sig（去 v1 签名 + APK Signing Block）、zipalign 页对齐；
- :mod:`dah.apk.axml`：Android 二进制 XML（AXML）解码与**编码**（真实可用，可打回 APK）；
- :mod:`dah.apk.sign`：v1(JAR) 与 v2(APK Signature Scheme) 签名与校验；
- :mod:`dah.apk.ops`：高层操作，统一返回 ``{"ok", "summary", "data", "next"}``。

设计约束：核心纯 stdlib（``zipfile``/``struct``/``zlib``/``hashlib``/``xml.etree``）；
``cryptography`` 只在 :mod:`dah.apk.sign` 里作为**可选**依赖；import 期零 I/O、零网络。

诚实边界：不支持 ZIP64、加密条目、ARSC 资源表完整解析、APK v3/v4 签名；
签名只做结构与密码学自校验，不等价于 Play 商店或手机安装器的完整校验。
"""

from __future__ import annotations

from typing import Any

from . import axml, ops, sign, zip
from .zip import (
    DEFAULT_PAGE_SIZE,
    METHOD_DEFLATE,
    METHOD_STORE,
    ApkError,
    Archive,
    EntryNotFound,
    NotAnApkError,
    ZipEntry,
    compare_archives,
    entry_crc_map,
    extract,
    is_signature_entry,
    open_apk,
    read_archive,
    read_entry,
    replace,
)

__all__ = [
    # 子模块
    "zip",
    "axml",
    "sign",
    "ops",
    # 高层操作（ops）
    "manifest",
    "list_entries",
    "read_app_entry",
    "extract",
    "replace_files",
    "repack",
    "sign_apk",
    "verify_apk",
    "diff",
    # ZIP 层
    "open_apk",
    "read_archive",
    "read_entry",
    "replace",
    "compare_archives",
    "entry_crc_map",
    "is_signature_entry",
    "Archive",
    "ZipEntry",
    "ApkError",
    "NotAnApkError",
    "EntryNotFound",
    "METHOD_STORE",
    "METHOD_DEFLATE",
    "DEFAULT_PAGE_SIZE",
    # 元信息
    "capabilities",
]

#: ops 的高层入口（与 ZIP 层同名函数区分：读条目统一走 ops.read_entry 的智能分派）
manifest = ops.manifest
list_entries = ops.list_entries
read_app_entry = ops.read_entry
replace_files = ops.replace_files
repack = ops.repack
sign_apk = ops.sign_apk
verify_apk = ops.verify_apk
diff = ops.diff


def capabilities() -> dict[str, Any]:
    """列出能做的事与诚实边界（供 dah_help / capability 报告）。"""
    return ops.capabilities()
