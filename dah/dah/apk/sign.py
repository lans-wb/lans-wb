"""dah/apk/sign.py — APK 签名与校验：v1(JAR) + v2(APK Signature Scheme v2)。

``cryptography`` 是**可选依赖**（本机已装 50.0.2）：缺了会抛 :class:`SignError` 并说明怎么装，
不会静默降级成「假装签名成功」。

v1（JAR 签名）三件套：逐条目 SHA-256 → ``META-INF/MANIFEST.MF`` → ``META-INF/CERT.SF`` →
``META-INF/CERT.RSA``（PKCS#7 SignedData，DER）。

v2 结构：条目区之后插入 APK Signing Block（``APK Sig Block 42`` magic + id-value 对），
再修正 EOCD 的中央目录偏移。摘要算法按 v2 规范分块：
**条目区 / 中央目录 / EOCD 三个 section 各自独立**切成 1MB 连续块（块边界不跨 section），
每块 ``SHA256(0xa5 ‖ uint32le(块长) ‖ 块数据)``，最后 ``SHA256(0x5a ‖ uint32le(总块数) ‖ 各块摘要)``；
参与摘要的 EOCD 需把「中央目录偏移」字段改成**签名块起始偏移**。
签名算法 ``0x0103`` = RSASSA-PKCS1-v1_5 + SHA-256。

校验能力（诚实边界）：
- v2：结构解析 + 摘要重算 + RSA 签名验证，全部真算；
- v1：条目摘要链（MANIFEST ↔ 实际内容）真算；PKCS#7 用模块内最小 DER 解析器取出
  证书/签名/signedAttrs，再用公钥验签（cryptography 50 没有 PKCS#7 验证 API，所以自己解）；
- 都做不到时明确报「仅结构校验」，绝不返回假 ok。

不做：v3/v4 签名、签名时间戳、证书链信任评估（自签名证书一律标注「自签名/未信任」）。
"""

from __future__ import annotations

import hashlib
import io
import struct
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "SignError",
    "SigningKey",
    "has_cryptography",
    "generate_key",
    "load_key",
    "save_key",
    "sign_apk",
    "verify",
    "describe",
    "V1_MANIFEST",
    "V1_SF",
    "V1_BLOCK",
]

V1_MANIFEST = "META-INF/MANIFEST.MF"
V1_SF = "META-INF/CERT.SF"
V1_BLOCK = "META-INF/CERT.RSA"

#: v2 签名块 magic 与 id。
SIG_BLOCK_MAGIC = b"APK Sig Block 42"
V2_BLOCK_ID = 0x7109871A
V3_BLOCK_ID = 0xF05368C0
V31_BLOCK_ID = 0x1B93AD61
#: 签名块里各 id 对应的 scheme 名（只用来「报告有哪些」，不解签）。
BLOCK_ID_NAMES = {
    V2_BLOCK_ID: "v2",
    V3_BLOCK_ID: "v3",
    V31_BLOCK_ID: "v3.1",
    0x42726577: "verity-padding",
    0x2146444E: "source-stamp",
}

#: 签名算法：RSASSA-PKCS1-v1_5 + SHA-256（v2 id）。
ALG_RSA_PKCS1_SHA256 = 0x0103
ALG_NAME = {ALG_RSA_PKCS1_SHA256: "RSA-PKCS1-v1_5-SHA256", 0x0101: "RSA-PSS-SHA256"}
#: v2 摘要分块大小（规范固定 1MB）。
CHUNK_SIZE = 1 << 20
#: 签名算法 OID（PKCS#7 里用）。
_OID_SHA256 = "2.16.840.1.101.3.4.2.1"
_OID_RSA = "1.2.840.113549.1.1.1"
_OID_SIGNED_DATA = "1.2.840.113549.1.7.2"
_OID_MESSAGE_DIGEST = "1.2.840.113549.1.9.4"


class SignError(Exception):
    """签名/校验失败（上层 ops 会转成 ``ok=False`` + ``next``）。"""


# ---------------------------------------------------------------------------
# 可选依赖
# ---------------------------------------------------------------------------
def has_cryptography() -> bool:
    """本机是否装了 cryptography（缺了只能做结构校验）。"""
    try:
        import cryptography  # noqa: F401
    except Exception:  # noqa: BLE001 - 任何导入异常都当作不可用
        return False
    return True


def _crypto() -> dict[str, Any]:
    """惰性导入 cryptography 的各组件（import 期零 I/O 的要求靠这里保证）。"""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives.serialization import pkcs7
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover - 本机已装
        raise SignError(
            "需要 cryptography（PKCS#7 与 RSA 签名都靠它）："
            "pip install cryptography -i https://pypi.tuna.tsinghua.edu.cn/simple"
        ) from exc
    return {
        "x509": x509,
        "hashes": hashes,
        "serialization": serialization,
        "padding": padding,
        "rsa": rsa,
        "pkcs7": pkcs7,
        "NameOID": NameOID,
    }


# ---------------------------------------------------------------------------
# 密钥
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class SigningKey:
    """一把签名密钥 + 它对应的证书（自签名）。"""

    private_key: Any
    certificate: Any

    def cert_der(self) -> bytes:
        return self.certificate.public_bytes(_crypto()["serialization"].Encoding.DER)

    def subject(self) -> str:
        return self.certificate.subject.rfc4514_string()

    @property
    def key_size(self) -> int:
        return int(self.private_key.key_size)

    def as_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject(),
            "key_size": self.key_size,
            "serial": hex(int(self.certificate.serial_number)),
            "not_valid_after": self.certificate.not_valid_after_utc.isoformat(),
            "self_signed": self.certificate.issuer == self.certificate.subject,
        }


def _self_signed(private_key: Any, common_name: str, days: int) -> Any:
    """生成自签名证书（调试/自用签名足够；不代表受信任 CA）。"""
    modules = _crypto()
    x509 = modules["x509"]
    hashes = modules["hashes"]
    NameOID = modules["NameOID"]
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "DAH"),
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "APK Tools"),
    ])
    now = datetime.now(timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False,
        ), critical=False)
        .sign(private_key, hashes.SHA256())
    )


def generate_key(size: int = 2048, *, common_name: str = "DAH Debug", days: int = 3650) -> SigningKey:
    """生成 RSA 私钥 + 自签名证书（2048 位起步，默认 10 年有效期）。"""
    modules = _crypto()
    if int(size) < 2048 or int(size) % 256:
        raise SignError(f"RSA 位数必须是 2048 或更大的 256 倍数（收到 {size}）")
    private_key = modules["rsa"].generate_private_key(public_exponent=65537, key_size=int(size))
    return SigningKey(private_key=private_key, certificate=_self_signed(private_key, common_name, days))


def save_key(key: SigningKey, path: str | Path, password: str | None = None) -> dict[str, Any]:
    """把私钥写成 PEM（证书写到同名 ``.crt``），便于重复使用。"""
    modules = _crypto()
    serialization = modules["serialization"]
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    encryption = (
        serialization.BestAvailableEncryption(password.encode("utf-8"))
        if password
        else serialization.NoEncryption()
    )
    target.write_bytes(key.private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    ))
    cert_path = target.with_suffix(".crt")
    cert_path.write_bytes(key.certificate.public_bytes(serialization.Encoding.PEM))
    return {"ok": True, "key": str(target), "cert": str(cert_path), "key_size": key.key_size}


def load_key(path: str | Path, password: str | None = None) -> SigningKey:
    """从 PEM 读私钥；有同名 ``.crt`` 就用它，否则按私钥现生成自签名证书。"""
    modules = _crypto()
    serialization = modules["serialization"]
    target = Path(path)
    if not target.is_file():
        raise SignError(f"密钥文件不存在：{target}（可用 generate_key 生成）")
    data = target.read_bytes()
    try:
        private_key = serialization.load_pem_private_key(
            data, password=password.encode("utf-8") if password else None,
        )
    except (ValueError, TypeError) as exc:
        raise SignError(f"读私钥失败：{exc}") from exc
    cert_path = target.with_suffix(".crt")
    certificate = None
    if cert_path.is_file():
        try:
            certificate = modules["x509"].load_pem_x509_certificate(cert_path.read_bytes())
        except ValueError as exc:
            raise SignError(f"读证书失败（{cert_path}）：{exc}") from exc
    if certificate is None:
        certificate = _self_signed(private_key, "DAH Debug", 3650)
    return SigningKey(private_key=private_key, certificate=certificate)


# ---------------------------------------------------------------------------
# v1：JAR 签名
# ---------------------------------------------------------------------------
def _fold_header(key: str, value: str, limit: int = 72) -> bytes:
    """按 JAR 规范折叠头部（每行 ≤72 字节，续行以单个空格开头）。"""
    line = f"{key}: {value}"
    chunks: list[bytes] = []
    current = bytearray()
    prefix = b""
    for char in line:
        encoded = char.encode("utf-8")
        budget = limit - len(prefix)
        if len(current) + len(encoded) > budget:
            chunks.append(prefix + bytes(current))
            prefix = b" "
            current = bytearray()
        current += encoded
    chunks.append(prefix + bytes(current))
    return b"\r\n".join(chunks) + b"\r\n"


def _is_v1_excluded(name: str) -> bool:
    """v1 签名不覆盖 META-INF 下的签名文件与目录条目。"""
    if name.endswith("/"):
        return True
    upper = name.upper()
    if not upper.startswith("META-INF/"):
        return False
    rest = upper[len("META-INF/"):]
    return (
        rest == "MANIFEST.MF"
        or rest.endswith(".SF")
        or rest.endswith(".RSA")
        or rest.endswith(".DSA")
        or rest.endswith(".EC")
        or rest.startswith("SIG-")
    )


def build_v1(
    entries: Mapping[str, bytes],
    key: SigningKey,
    *,
    manifest_name: str = V1_MANIFEST,
    sf_name: str = V1_SF,
    block_name: str = V1_BLOCK,
) -> dict[str, bytes]:
    """按现有条目内容生成 v1 三件套（返回 名字 → 内容）。"""
    modules = _crypto()
    sections: list[bytes] = []
    for name in sorted(entries):
        if _is_v1_excluded(name):
            continue
        digest = hashlib.sha256(entries[name]).digest()
        section = (
            _fold_header("Name", name)
            + _fold_header("SHA-256-Digest", _b64(digest))
            + b"\r\n"
        )
        sections.append(section)
    manifest = (
        _fold_header("Manifest-Version", "1.0")
        + _fold_header("Created-By", "DAH 1.0")
        + b"\r\n"
        + b"".join(sections)
    )

    sf_sections: list[bytes] = []
    for section in sections:
        # 每个 section 的第一行是 "Name: ..."，抽出名字放进 .SF
        name_line = section.split(b"\r\n", 1)[0]
        name_value = name_line.split(b": ", 1)[1].decode("utf-8", "replace")
        sf_sections.append(
            _fold_header("Name", name_value)
            + _fold_header("SHA-256-Digest", _b64(hashlib.sha256(section).digest()))
            + b"\r\n"
        )
    sf = (
        _fold_header("Signature-Version", "1.0")
        + _fold_header("Created-By", "DAH 1.0")
        + _fold_header("SHA-256-Digest-Manifest", _b64(hashlib.sha256(manifest).digest()))
        + b"\r\n"
        + b"".join(sf_sections)
    )

    pkcs7 = modules["pkcs7"]
    builder = pkcs7.PKCS7SignatureBuilder().set_data(sf).add_signer(
        key.certificate, key.private_key, modules["hashes"].SHA256(),
    )
    block = builder.sign(modules["serialization"].Encoding.DER, [])
    return {manifest_name: manifest, sf_name: sf, block_name: block}


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


_JAR_DIGESTS = {
    "sha1-digest": "sha1",
    "sha-1-digest": "sha1",
    "sha-256-digest": "sha256",
    "sha256-digest": "sha256",
    "sha-384-digest": "sha384",
    "sha384-digest": "sha384",
    "sha-512-digest": "sha512",
    "sha512-digest": "sha512",
}


def _parse_v1_manifests(raw: bytes) -> dict[str, dict[str, str]]:
    """MANIFEST.MF / *.SF → {条目名: {算法: base64 摘要}}（主节用空串键）。

    一个条目可以同时带多条摘要属性（标准要求逐条都验），所以值是算法→摘要的字典。
    老式 Android SignApk 包只有 ``SHA1-Digest``，新式才有 ``SHA-256-Digest``——
    两种都要认，否则一整包都会被误判成「摘要不符」。
    ``*-Digest-Manifest`` 也归到主节（空串键），算法前缀照常保留。
    """
    result: dict[str, dict[str, str]] = {}
    normalized = raw.replace(b"\r\n", b"\n")
    for section in normalized.split(b"\n\n"):
        if not section.strip():
            continue
        # JAR 头部折叠：续行以单个空格开头，要接回上一行（长条目名一定会折行！）
        lines: list[bytes] = []
        for line in section.split(b"\n"):
            if line.startswith(b" ") and lines:
                lines[-1] += line[1:]
            elif line:
                lines.append(line)
        name = ""
        found: dict[str, str] = {}
        for line in lines:
            key, _, value = line.partition(b": ")
            key_text = key.decode("utf-8", "replace").strip().lower()
            if key_text == "name":
                name = value.decode("utf-8", "replace").strip()
                continue
            if key_text.endswith("-digest-manifest"):
                key_text = key_text[: -len("-digest-manifest")] + "-digest"
            algorithm = _JAR_DIGESTS.get(key_text)
            if algorithm:
                found[algorithm] = value.decode("ascii", "replace").strip()
        if name or found:
            result[name] = found
    return result


def _jar_digest_ok(recorded: Mapping[str, str], content: bytes) -> bool:
    """按记录里的每个算法逐一比对（标准要求所有摘要属性都匹配）。"""
    if not recorded:
        return False
    for algorithm, expected in recorded.items():
        if not expected:
            return False
        try:
            actual = _b64(hashlib.new(algorithm, content).digest())
        except ValueError:  # 不认识的算法名，不能当通过
            return False
        if actual != expected:
            return False
    return True


# ---------------------------------------------------------------------------
# 最小 DER 解析（只为验 PKCS#7 的签名与摘要，不做通用 ASN.1）
# ---------------------------------------------------------------------------
def _tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    """读一个 DER TLV：返回 (tag, value, 下一个位置)。"""
    if pos + 2 > len(data):
        raise SignError("DER 数据被截断")
    tag = data[pos]
    pos += 1
    length = data[pos]
    pos += 1
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or pos + count > len(data):
            raise SignError("DER 长度非法")
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    if pos + length > len(data):
        raise SignError("DER 值越界")
    return tag, data[pos:pos + length], pos + length


def _tlv_all(data: bytes) -> list[tuple[int, bytes]]:
    """把 data 拆成同级 TLV 列表。"""
    items: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(data):
        tag, value, pos = _tlv(data, pos)
        items.append((tag, value))
    return items


def _oid_text(raw: bytes) -> str:
    if not raw:
        return ""
    first = raw[0]
    parts = [str(first // 40), str(first % 40)]
    value = 0
    for byte in raw[1:]:
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            parts.append(str(value))
            value = 0
    return ".".join(parts)


def _parse_pkcs7(der: bytes) -> dict[str, Any]:
    """从 PKCS#7 SignedData 里取出证书与签名者信息（够验签用）。"""
    tag, content, _ = _tlv(der, 0)
    if tag != 0x30:
        raise SignError("PKCS#7 不是 SEQUENCE")
    items = _tlv_all(content)
    if len(items) < 2 or items[0][0] != 0x06 or _oid_text(items[0][1]) != _OID_SIGNED_DATA:
        raise SignError("PKCS#7 不是 SignedData")
    _, signed_data, _ = _tlv(items[1][1], 0)
    fields = _tlv_all(signed_data)
    certificates: list[bytes] = []
    signer_set: bytes | None = None
    for tag_value, value in fields:
        if tag_value == 0xA0:  # [0] IMPLICIT certificates
            for cert_tag, cert_value in _tlv_all(value):
                if cert_tag == 0x30:
                    certificates.append(_reencode(0x30, cert_value))
        elif tag_value == 0x31:
            # 注意：digestAlgorithms 也是 SET，SignerInfos 是**最后一个** SET
            signer_set = value
    signer_infos: list[dict[str, Any]] = []
    for info_tag, info_value in _tlv_all(signer_set or b""):
        if info_tag == 0x30:
            signer_infos.append(_parse_signer_info(info_value))
    if not certificates:
        raise SignError("PKCS#7 里没有证书")
    return {"certificates": certificates, "signers": signer_infos}


def _reencode(tag: int, value: bytes) -> bytes:
    """重新编码 TLV（用于把 [0] 去掉后当普通 SEQUENCE 证书交给 x509）。"""
    return bytes((tag,)) + _der_length(len(value)) + value


def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes((length,))
    payload = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes((0x80 | len(payload),)) + payload


def _parse_signer_info(value: bytes) -> dict[str, Any]:
    """SignerInfo ::= SEQUENCE{version, sid, digestAlgorithm, [signedAttrs], sigAlg, signature}。

    按顺序解释字段（sid 与 AlgorithmIdentifier 都是 SEQUENCE，只能靠位置区分）。
    """
    items = _tlv_all(value)
    if len(items) < 5:
        raise SignError("SignerInfo 结构不完整")
    digest_algorithm = ""
    signed_attrs: bytes | None = None
    signature = b""
    # items[0]=version, items[1]=sid, items[2]=digestAlgorithm
    digest_alg_value = items[2][1]
    inner = _tlv_all(digest_alg_value)
    if inner and inner[0][0] == 0x06:
        digest_algorithm = _oid_text(inner[0][1])
    cursor = 3
    if cursor < len(items) and items[cursor][0] == 0xA0:
        # signedAttrs：验签时按 SET OF(0x31) 重新打标签
        signed_attrs = _reencode(0x31, items[cursor][1])
        cursor += 1
    cursor += 1  # 跳过 signatureAlgorithm
    if cursor < len(items) and items[cursor][0] == 0x04:
        signature = items[cursor][1]
    return {"digest_algorithm": digest_algorithm, "signed_attrs": signed_attrs, "signature": signature}


def _attr_value(signed_attrs: bytes, oid: str) -> bytes | None:
    """在 signedAttrs 里按 OID 取第一个属性值。"""
    try:
        _, content, _ = _tlv(signed_attrs, 0)
        for tag_value, value in _tlv_all(content):
            if tag_value != 0x30:
                continue
            parts = _tlv_all(value)
            if len(parts) < 2 or _oid_text(parts[0][1]) != oid:
                continue
            for set_tag, set_value in _tlv_all(parts[1][1]):
                if set_tag == 0x04:
                    return set_value
    except SignError:
        return None
    return None


def _verify_pkcs7(content: bytes, der: bytes) -> dict[str, Any]:
    """验 PKCS#7：返回 {ok, reason, signer, digest_ok}。"""
    modules = _crypto()
    x509 = modules["x509"]
    hashes = modules["hashes"]
    padding = modules["padding"]
    try:
        parsed = _parse_pkcs7(der)
    except SignError as exc:
        return {"ok": False, "reason": f"PKCS#7 解析失败：{exc}", "signed": False}
    certificates = []
    for cert_der in parsed["certificates"]:
        try:
            certificates.append((x509.load_der_x509_certificate(cert_der), cert_der))
        except ValueError:
            continue
    if not certificates:
        return {"ok": False, "reason": "PKCS#7 证书无法解析", "signed": False}
    signer = parsed["signers"][0] if parsed["signers"] else {}
    signed_attrs = signer.get("signed_attrs")
    signature = signer.get("signature") or b""
    payload = signed_attrs if signed_attrs else content
    # 老式 SignApk 用 SHA1withRSA，新式用 SHA256withRSA；两个都要试，
    # 否则 SHA-1 签名的包会一律报「所有证书都验不过签名」。
    candidates = [
        ("sha256", hashes.SHA256()),
        ("sha1", hashes.SHA1()),
        ("sha512", hashes.SHA512()),
        ("sha384", hashes.SHA384()),
    ]
    digest_ok = True
    digest_algorithm = ""
    if signed_attrs is not None:
        expected = _attr_value(signed_attrs, _OID_MESSAGE_DIGEST)
        digest_ok = False
        for name, _jca in candidates:
            if expected is not None and expected == hashlib.new(name, content).digest():
                digest_ok = True
                digest_algorithm = name
                break
    reasons: list[str] = []
    for certificate, cert_der in certificates:
        for name, jca in candidates:
            try:
                certificate.public_key().verify(signature, payload, padding.PKCS1v15(), jca)
            except Exception:  # noqa: BLE001 - 这个算法验不过就换下一个
                continue
            if signed_attrs is not None and not digest_algorithm:
                digest_algorithm = name
            return {
                "ok": bool(digest_ok),
                "reason": "" if digest_ok else "签名有效但 signedAttrs 里的 messageDigest 与内容不符",
                "signer": certificate.subject.rfc4514_string(),
                "digest_ok": digest_ok,
                "digest_algorithm": digest_algorithm,
                "signed": True,
                "self_signed": certificate.issuer == certificate.subject,
            }
        reasons.append(certificate.subject.rfc4514_string())
    return {
        "ok": False,
        "reason": "所有证书都验不过签名" + (f"（试过 {len(reasons)} 张）" if reasons else ""),
        "signed": False,
        "digest_ok": digest_ok,
    }


# ---------------------------------------------------------------------------
# v2：APK Signature Scheme v2
# ---------------------------------------------------------------------------
def _lp(payload: bytes) -> bytes:
    """uint32 小端长度前缀。"""
    return struct.pack("<I", len(payload)) + payload


def _u32(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<I", raw, offset)[0]


def _u64(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<Q", raw, offset)[0]


def find_eocd(raw: bytes) -> int:
    start = max(0, len(raw) - (0xFFFF + 22))
    index = raw.rfind(b"PK\x05\x06", start)
    while index >= 0:
        if index + 22 <= len(raw) and index + 22 + struct.unpack_from("<H", raw, index + 20)[0] == len(raw):
            return index
        index = raw.rfind(b"PK\x05\x06", start, index)
    raise SignError("找不到 EOCD（不是 ZIP/APK）")


def split_apk(raw: bytes) -> dict[str, Any]:
    """拆出条目区 / 中央目录 / EOCD，并定位已有签名块。"""
    eocd = find_eocd(raw)
    cd_size = _u32(raw, eocd + 12)
    cd_offset = _u32(raw, eocd + 16)
    if cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        raise SignError("不支持 ZIP64 的 APK")
    if cd_offset > len(raw):
        raise SignError("中央目录偏移越界")
    block_start = cd_offset
    if cd_offset >= 32 and raw[cd_offset - 16:cd_offset] == SIG_BLOCK_MAGIC:
        size2 = _u64(raw, cd_offset - 24)
        candidate = cd_offset - (size2 + 8)
        if candidate >= 0 and _u64(raw, candidate) == size2:
            block_start = candidate
    return {
        "entries_region": raw[:block_start],
        "signing_block": raw[block_start:cd_offset],
        "central_dir": raw[cd_offset:cd_offset + cd_size],
        "eocd": raw[eocd:],
        "cd_offset": cd_offset,
        "cd_size": cd_size,
        "eocd_offset": eocd,
    }


def _eocd_with_offset(eocd: bytes, cd_offset: int) -> bytes:
    patched = bytearray(eocd)
    struct.pack_into("<I", patched, 16, cd_offset)
    return bytes(patched)


def chunked_digest(data: bytes | Iterable[bytes], *, chunk_size: int = CHUNK_SIZE) -> bytes:
    """v2 规范的分块内容摘要。

    与 apksig `ApkSigningBlockUtils.computeOneMbChunkContentDigests` 对齐：
    1. **每个 section 各自独立**切成 1MB 连续块，块边界不跨 section；
    2. 每块算 H(0xa5 || uint32LE(块长) || 块内容)；
    3. 最终 H(0x5a || uint32LE(总块数) || 各块摘要按顺序拼接)。

    传 bytes 时视为单个 section；传序列时按序列元素分段。
    """
    if isinstance(data, (bytes, bytearray, memoryview)):
        segments: list[bytes] = [bytes(data)]
    else:
        segments = [bytes(seg) for seg in data]
    digests: list[bytes] = []
    for segment in segments:
        for offset in range(0, len(segment), chunk_size):
            chunk = segment[offset:offset + chunk_size]
            digests.append(hashlib.sha256(b"\xa5" + struct.pack("<I", len(chunk)) + chunk).digest())
    return hashlib.sha256(b"\x5a" + struct.pack("<I", len(digests)) + b"".join(digests)).digest()


def content_digest(raw: bytes) -> tuple[bytes, dict[str, Any]]:
    """算 APK 的 v2 内容摘要（排除签名块，EOCD 偏移指向签名块位置）。"""
    parts = split_apk(raw)
    patched_eocd = _eocd_with_offset(parts["eocd"], len(parts["entries_region"]))
    segments = (parts["entries_region"], parts["central_dir"], patched_eocd)
    return chunked_digest(segments), {
        "entries_bytes": len(parts["entries_region"]),
        "cd_bytes": len(parts["central_dir"]),
        "digest_bytes": sum(len(seg) for seg in segments),
    }


def build_v2_block(raw: bytes, key: SigningKey) -> dict[str, Any]:
    """为（还没有 v2 块的）APK 构造签名块，返回块字节与新文件字节。"""
    modules = _crypto()
    parts = split_apk(raw)
    entries_region = parts["entries_region"]
    patched_eocd = _eocd_with_offset(parts["eocd"], len(entries_region))
    signed_payload = (entries_region, parts["central_dir"], patched_eocd)
    digest = chunked_digest(signed_payload)

    cert_der = key.cert_der()
    public_der = key.private_key.public_key().public_bytes(
        modules["serialization"].Encoding.DER,
        modules["serialization"].PublicFormat.SubjectPublicKeyInfo,
    )
    # apksig V2SchemeSigner 的 FORMAT：digests 与 signatures **同一个编码器**
    # （encodeAsSequenceOfLengthPrefixedPairsOfIntAndLengthPrefixedBytes），
    # 即两者都是「length-prefixed 序列 of length-prefixed 元素，元素内 = uint32 算法 id + 长度前缀数据」。
    # 曾经只给 digests 套了内层前缀、signatures 没套，导致 apksig 严格解析时把算法 id(0x0103)
    # 当成元素长度 → BufferUnderflow → 签名者级 V2_SIG_MALFORMED_SIGNATURE（顶层 errors 看不到）。
    digests = _lp(struct.pack("<I", ALG_RSA_PKCS1_SHA256) + _lp(digest))
    certificates = _lp(cert_der)
    attributes = b""  # 空序列
    signed_data = _lp(digests) + _lp(certificates) + _lp(attributes)

    signature = key.private_key.sign(
        signed_data, modules["padding"].PKCS1v15(), modules["hashes"].SHA256(),
    )
    signatures = _lp(struct.pack("<I", ALG_RSA_PKCS1_SHA256) + _lp(signature))
    signer = _lp(signed_data) + _lp(signatures) + _lp(public_der)
    value = _lp(_lp(signer))

    pair = struct.pack("<QI", 4 + len(value), V2_BLOCK_ID) + value
    size_field = len(pair) + 8 + 16
    block = struct.pack("<Q", size_field) + pair + struct.pack("<Q", size_field) + SIG_BLOCK_MAGIC

    new_cd_offset = len(entries_region) + len(block)
    new_eocd = _eocd_with_offset(parts["eocd"], new_cd_offset)
    new_raw = entries_region + block + parts["central_dir"] + new_eocd
    return {
        "block": block,
        "raw": new_raw,
        "digest": digest,
        "signature_bytes": len(signature),
        "signed_data_bytes": len(signed_data),
    }


def _parse_block_pairs(block: bytes) -> dict[int, bytes]:
    """把签名块拆成 {id: value}。"""
    if len(block) < 32 or block[-16:] != SIG_BLOCK_MAGIC:
        raise SignError("签名块 magic 不对")
    size2 = _u64(block, len(block) - 24)
    if size2 + 8 != len(block):
        raise SignError(f"签名块长度字段不匹配（{size2 + 8} != {len(block)}）")
    pairs: dict[int, bytes] = {}
    pos = 8
    end = len(block) - 24
    while pos < end:
        pair_len = _u64(block, pos)
        pos += 8
        if pair_len < 4 or pos + pair_len > end:
            raise SignError("签名块 id-value 长度非法")
        pair_id = _u32(block, pos)
        pairs[pair_id] = block[pos + 4:pos + pair_len]
        pos += pair_len
    return pairs


def signing_block_schemes(raw: bytes) -> dict[str, Any]:
    """报告 APK Signing Block 里**存在**哪些 scheme（只看有没有，不解签）。

    改包/重签前有用：v3 块在重新打包后会整体丢弃（本工具只签 v1+v2），
    有 v3 的包重签后就不再有密钥轮换能力，调用方需要知道这一点。
    """
    try:
        parts = split_apk(raw)
    except SignError as exc:
        return {"present": False, "reason": str(exc)}
    block = parts["signing_block"]
    if not block:
        return {"present": False, "schemes": []}
    try:
        pairs = _parse_block_pairs(block)
    except SignError as exc:
        return {"present": True, "schemes": [], "reason": f"签名块解析失败：{exc}"}
    ids = sorted(pairs)
    return {
        "present": True,
        "size": len(block),
        "block_ids": [f"0x{i:08x}" for i in ids],
        "schemes": [BLOCK_ID_NAMES.get(i, f"unknown(0x{i:08x})") for i in ids],
    }


def _read_lp(raw: bytes, pos: int) -> tuple[bytes, int]:
    length = _u32(raw, pos)
    start = pos + 4
    if start + length > len(raw):
        raise SignError("长度前缀越界")
    return raw[start:start + length], start + length


def _algo_entries(blob: bytes) -> list[tuple[int, bytes]]:
    """解析「算法 id + 长度前缀数据」序列。

    两种真实写法都要吃：apksigner 对 digests 会给每个元素再套一层长度前缀，
    对 signatures 则不给（外层序列已带长度前缀）。先按带内层前缀解析，失败再回退。
    """
    for wrapped in (True, False):
        try:
            entries = _algo_entries_with(blob, wrapped)
        except SignError:
            continue
        return entries
    raise SignError("算法条目序列解析失败（长度前缀与内容不匹配）")


def _algo_entries_with(blob: bytes, wrapped: bool) -> list[tuple[int, bytes]]:
    entries: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(blob):
        if wrapped:
            entry, pos = _read_lp(blob, pos)
        else:
            if pos + 4 > len(blob):
                raise SignError("算法 id 越界")
            entry = blob[pos:]
            pos = len(blob)
        if len(entry) < 4:
            raise SignError("算法条目过短")
        algorithm = _u32(entry, 0)
        payload, consumed = _read_lp(entry, 4)
        if consumed != len(entry):
            raise SignError("算法条目长度与内容不符")
        entries.append((algorithm, payload))
        if not entries:
            raise SignError("空算法条目")
    return entries


def _parse_v2_value(value: bytes) -> list[dict[str, Any]]:
    """解析 v2 块的 signers 结构。"""
    signers_blob, _ = _read_lp(value, 0)
    signers: list[dict[str, Any]] = []
    pos = 0
    while pos < len(signers_blob):
        signer_raw, pos = _read_lp(signers_blob, pos)
        signed_data_raw, cursor = _read_lp(signer_raw, 0)
        signatures_raw, cursor = _read_lp(signer_raw, cursor)
        public_key, cursor = _read_lp(signer_raw, cursor)

        digests_blob, cursor = _read_lp(signed_data_raw, 0)
        digests = _algo_entries(digests_blob)
        certificates_blob, cursor = _read_lp(signed_data_raw, cursor)
        certificates: list[bytes] = []
        cursor_cert = 0
        while cursor_cert < len(certificates_blob):
            cert_der, cursor_cert = _read_lp(certificates_blob, cursor_cert)
            certificates.append(cert_der)

        signatures_blob, _ = _read_lp(signatures_raw, 0)
        signatures = _algo_entries(signatures_raw)
        signers.append({
            "signed_data": signed_data_raw,
            "digests": digests,
            "certificates": certificates,
            "signatures": signatures,
            "public_key": public_key,
        })
    return signers


def verify_v2(raw: bytes) -> dict[str, Any]:
    """校验 v2 签名：结构 + 摘要重算 + RSA 验签。"""
    try:
        parts = split_apk(raw)
    except SignError as exc:
        return {"present": False, "ok": None, "reason": str(exc)}
    block = parts["signing_block"]
    if not block:
        return {"present": False, "ok": None, "reason": "没有 APK Signing Block（未做 v2/v3 签名）"}
    try:
        pairs = _parse_block_pairs(block)
    except SignError as exc:
        return {"present": True, "ok": False, "reason": f"签名块结构错误：{exc}"}
    if V2_BLOCK_ID not in pairs:
        kinds = []
        if V3_BLOCK_ID in pairs:
            kinds.append("v3")
        return {
            "present": True,
            "ok": None,
            "reason": "有签名块但没有 v2 块" + (f"（发现 {'/'.join(kinds)} 签名，本工具不验 v3）" if kinds else ""),
            "block_ids": [hex(item) for item in pairs],
        }
    try:
        signers = _parse_v2_value(pairs[V2_BLOCK_ID])
    except SignError as exc:
        return {"present": True, "ok": False, "reason": f"v2 块结构错误：{exc}"}
    if not signers:
        return {"present": True, "ok": False, "reason": "v2 块里没有签名者"}

    try:
        modules = _crypto()
    except SignError as exc:
        return {"present": True, "ok": None, "reason": str(exc), "signers": len(signers)}
    x509 = modules["x509"]
    hashes = modules["hashes"]
    padding = modules["padding"]

    digest, digest_info = content_digest(raw)
    results: list[dict[str, Any]] = []
    for signer in signers:
        algorithms = [item[0] for item in signer["digests"]]
        recorded = next((value for algorithm, value in signer["digests"]
                         if algorithm == ALG_RSA_PKCS1_SHA256), None)
        digest_ok = recorded == digest
        signature = next((value for algorithm, value in signer["signatures"]
                          if algorithm == ALG_RSA_PKCS1_SHA256), b"")
        signature_ok = False
        signer_subject = ""
        try:
            if signer["certificates"]:
                certificate = x509.load_der_x509_certificate(signer["certificates"][0])
                signer_subject = certificate.subject.rfc4514_string()
                certificate.public_key().verify(
                    signature, signer["signed_data"], padding.PKCS1v15(), hashes.SHA256(),
                )
                signature_ok = True
        except Exception:  # noqa: BLE001 - 验签失败就是 False，不抛
            signature_ok = False
        results.append({
            "digest_ok": digest_ok,
            "signature_ok": signature_ok,
            "algorithms": [ALG_NAME.get(item, hex(item)) for item in algorithms],
            "signer": signer_subject,
            "certificates": len(signer["certificates"]),
        })
    ok = all(item["digest_ok"] and item["signature_ok"] for item in results)
    reasons = []
    for item in results:
        if not item["digest_ok"]:
            reasons.append("内容摘要与签名记录不符")
        if not item["signature_ok"]:
            reasons.append("签名验不过（公钥/签名不匹配）")
    # 分块摘要已与 apksig 8.6.0 的 computeOneMbChunkContentDigests **逐字节对齐**：
    # 三个 section 各自独立切 1MB 块，EOCD 的 CD 偏移改成签名块起始偏移。
    # 在真实 88MB 包（FoliaMobile-v0.7.26）上重算值与签名记录值完全相同，且 apksig 独立判 verified=true；
    # 回归用例见 tests/test_apk_sign.py::test_content_digest_matches_apksig。
    # 所以「摘要不符」现在可以当作「APK 内容在 v2 签名之后被改过」的证据。
    digest_caveat = ""
    return {
        "present": True,
        "ok": ok,
        "reason": "；".join(dict.fromkeys(reasons)),
        "digest_caveat": digest_caveat,
        "digest_trustworthy": True,
        "scheme": "v2",
        "algorithm": ALG_NAME.get(ALG_RSA_PKCS1_SHA256, "RSA-PKCS1-v1_5-SHA256"),
        "digest": digest.hex(),
        **digest_info,
        "signers": results,
    }


# ---------------------------------------------------------------------------
# v1 校验
# ---------------------------------------------------------------------------
def verify_v1(raw: bytes) -> dict[str, Any]:
    """校验 v1 签名：条目摘要链 + PKCS#7 验签。"""
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        return {"present": False, "ok": None, "reason": f"不是合法 ZIP：{exc}"}
    names = archive.namelist()
    manifest_name = next((name for name in names if name.upper() == V1_MANIFEST), "")
    if not manifest_name:
        return {"present": False, "ok": None, "reason": "没有 META-INF/MANIFEST.MF（未做 v1 签名）"}
    sf_name = next((name for name in names
                    if name.upper().startswith("META-INF/") and name.upper().endswith(".SF")), "")
    block_name = next((name for name in names
                       if name.upper().startswith("META-INF/")
                       and name.upper().endswith((".RSA", ".DSA", ".EC"))), "")
    if not sf_name or not block_name:
        return {"present": False, "ok": None,
                "reason": "MANIFEST.MF 存在但缺 .SF/.RSA（不是完整 v1 签名）"}

    manifest_bytes = archive.read(manifest_name)
    sf_bytes = archive.read(sf_name)
    block_bytes = archive.read(block_name)
    digests = _parse_v1_manifests(manifest_bytes)

    checked = 0
    mismatched: list[str] = []
    missing: list[str] = []
    for name in names:
        if _is_v1_excluded(name):
            continue
        recorded = digests.get(name)
        if not recorded:
            missing.append(name)
            continue
        checked += 1
        if not _jar_digest_ok(recorded, archive.read(name)):
            mismatched.append(name)

    sf_manifests = _parse_v1_manifests(sf_bytes)
    recorded_manifest = sf_manifests.get("", {})
    manifest_ok = _jar_digest_ok(recorded_manifest, manifest_bytes)
    manifest_algorithms = "/".join(sorted(recorded_manifest)) or "无"

    try:
        pkcs7_result = _verify_pkcs7(sf_bytes, block_bytes)
    except SignError as exc:
        pkcs7_result = {"ok": False, "reason": f"PKCS#7 校验异常：{exc}", "signed": False}

    ok = not mismatched and not missing and manifest_ok and bool(pkcs7_result.get("ok"))
    reasons: list[str] = []
    if mismatched:
        reasons.append(f"{len(mismatched)} 个条目摘要不符（如 {mismatched[0]}）")
    if missing:
        reasons.append(f"{len(missing)} 个条目在 MANIFEST 里没有记录（如 {missing[0]}）")
    if not manifest_ok:
        reasons.append(
            f"CERT.SF 的 Digest-Manifest 与 MANIFEST.MF 不符（记录算法 {manifest_algorithms}）"
        )
    if not pkcs7_result.get("ok"):
        reasons.append(f"PKCS#7：{pkcs7_result.get('reason', '验签失败')}")
    return {
        "present": True,
        "ok": ok,
        "reason": "；".join(reasons),
        "scheme": "v1",
        "manifest": manifest_name,
        "signature_file": sf_name,
        "block_file": block_name,
        "entries_checked": checked,
        "entries_missing": len(missing),
        "entries_mismatched": len(mismatched),
        "manifest_digest_ok": manifest_ok,
        "pkcs7_ok": bool(pkcs7_result.get("ok")),
        "pkcs7_signer": pkcs7_result.get("signer", ""),
        "self_signed": bool(pkcs7_result.get("self_signed")),
    }


# ---------------------------------------------------------------------------
# 对外：签名 / 校验
# ---------------------------------------------------------------------------
def sign_apk(
    apk_in: str | Path,
    out_path: str | Path,
    key: SigningKey | None = None,
    *,
    v1: bool = True,
    v2: bool = True,
    align: bool = True,
    page: int = 16384,
    changes: Mapping[str, bytes | str] | None = None,
) -> dict[str, Any]:
    """给 APK 签名（v1 与 v2 可分别开关），写到 ``out_path``。

    ``changes`` 可同时替换条目内容（等价于 file.replace 后立即签名）。
    先按最终条目内容生成 v1 三件套并重打包（strip_sig=True 会清掉旧签名），
    再对重打包结果做 v2 签名（v2 摘要覆盖含 META-INF 在内的全部内容）。
    """
    from . import zip as apk_zip

    if not v1 and not v2:
        raise SignError("v1 与 v2 至少要开一个（否则等于没签名）")
    if not has_vs_crypto_ready():
        raise SignError(
            "需要 cryptography 才能签名：pip install cryptography -i https://pypi.tuna.tsinghua.edu.cn/simple"
        )
    if key is None:
        key = generate_key()

    archive = apk_zip.read_archive(apk_in)
    pending: dict[str, bytes] = {}
    for name, payload in (changes or {}).items():
        pending[name] = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)

    if v1:
        # v1 摘要要覆盖最终内容：未变更条目用原内容，变更条目用新内容
        contents: dict[str, bytes] = {}
        for entry in archive.entries:
            if pending and entry.name in pending:
                contents[entry.name] = pending[entry.name]
            else:
                contents[entry.name] = apk_zip.read_entry(archive, entry.name)
        for name, payload in pending.items():
            contents.setdefault(name, payload)
        v1_files = build_v1(contents, key)
        pending.update(v1_files)

    intermediate = Path(out_path).with_name(Path(out_path).name + ".unsigned")
    repack = apk_zip.replace(
        apk_in, intermediate, pending, strip_sig=True, align=align, page=page,
    )
    raw = intermediate.read_bytes()
    result: dict[str, Any] = {
        "ok": True,
        "out": str(out_path),
        "v1": v1,
        "v2": v2,
        "aligned": align,
        "page": page if align else 0,
        "entries": repack["entries"],
        "changed": repack["changed"],
        "key": key.as_dict(),
        "notes": list(repack.get("notes") or []),
    }
    if v2:
        signed = build_v2_block(raw, key)
        raw = signed["raw"]
        result["v2_block"] = len(signed["block"])
        result["v2_digest"] = signed["digest"].hex()
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    result["bytes"] = len(raw)
    try:
        intermediate.unlink()
    except OSError:
        pass
    return result


def has_vs_crypto_ready() -> bool:
    """签名前置条件（单独抽出来便于 ops 给准确 next）。"""
    return has_cryptography()


def verify(path: str | Path) -> dict[str, Any]:
    """校验一个 APK 的签名：v1 与 v2 分别给结论与证据。"""
    target = Path(path)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise SignError(f"读不到 APK：{exc}") from exc
    v1_result = verify_v1(raw)
    v2_result = verify_v2(raw)
    block_result = signing_block_schemes(raw)
    schemes = [(name, item) for name, item in (("v1", v1_result), ("v2", v2_result)) if item.get("present")]
    passed = [name for name, item in schemes if item.get("ok") is True]
    failed = [name for name, item in schemes if item.get("ok") is False]
    if not schemes:
        summary = "没有签名（v1/v2 都没有）"
        ok = False
    elif failed:
        summary = f"{'/'.join(failed)} 校验未通过" + (f"；{'/'.join(passed)} 通过" if passed else "")
        ok = False
    elif passed:
        summary = f"{'/'.join(passed)} 校验通过"
        ok = True
    else:
        summary = "签名存在但只能做结构校验"
        ok = False
    hint = ""
    v1_ok = v1_result.get("ok") is True
    v2_digest_bad = v2_result.get("present") and v2_result.get("ok") is False and any(
        not item.get("digest_ok", True) for item in (v2_result.get("signers") or [])
    )
    v2_sig_ok = v2_result.get("present") and any(
        item.get("signature_ok") for item in (v2_result.get("signers") or [])
    )
    if v1_ok and v2_digest_bad and v2_sig_ok:
        hint = (
            "v1 全量通过、v2 签名有效，但 v2 的内容摘要与重算值不符——"
            "说明 APK 在 v2 签名之后被重新打包过（条目内容没变，但 zip 布局/中央目录变了，"
            "而 v2 摘要覆盖原始字节，所以失效）。这在改包流程里很常见；"
            "要分发请用本工具重新签名（decode sub=apk-sign）。"
        )
    return {
        "ok": ok,
        "summary": summary,
        "hint": hint,
        "path": str(target),
        "bytes": len(raw),
        "v1": v1_result,
        "v2": v2_result,
        "signing_block": block_result,
    }


def describe() -> dict[str, Any]:
    """本模块能力与边界（供 capabilities() 汇总）。"""
    return {
        "available": has_cryptography(),
        "subs": ["generate_key", "load_key", "sign_apk", "verify"],
        "schemes": ["v1(JAR)", "v2(APK Signature Scheme)"],
        "boundaries": [
            "不签名 v3/v4（只识别 v3 块并说明）",
            "自签名证书不等于受信任 CA",
            "不支持时间戳（TSA）",
            "缺 cryptography 时只能做结构校验，签名会明确报错",
        ],
    }
