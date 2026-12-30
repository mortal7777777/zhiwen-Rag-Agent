"""扩展目录（catalog）Ed25519 签名工具（可选，开发/发布用）。

用法（在 backend 目录）：
    python scripts/dev/sign_extension_catalog.py generate-key
        打印 base64 原始私钥/公钥；公钥填到设置页「扩展目录验签公钥」
        或环境变量 ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY。
    python scripts/dev/sign_extension_catalog.py sign catalog.json --key <私钥base64或文件> --output catalog.signed.json
        对 catalog JSON 写入 signature 字段（去掉 signature 后规范 JSON 的 Ed25519 签名）。
    python scripts/dev/sign_extension_catalog.py verify catalog.signed.json --public-key <公钥base64或文件>

规范载荷 = 去掉顶层 ``signature`` 字段后：
    json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path


def _load_private_key(raw: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    text = str(raw or "").strip()
    if not text:
        raise ValueError("私钥为空")
    candidate = Path(text)
    if candidate.is_file():
        text = candidate.read_text(encoding="utf-8").strip()
    if text.startswith("-----BEGIN"):
        return load_pem_private_key(text.encode("utf-8"), password=None)
    compact = "".join(text.split())
    blob = base64.b64decode(compact, validate=True)
    if blob.startswith(b"-----BEGIN"):
        return load_pem_private_key(blob, password=None)
    if len(blob) == 32:
        return Ed25519PrivateKey.from_private_bytes(blob)
    raise ValueError("私钥解码后不是 32 字节 Ed25519 原始私钥")


def _load_public_key(raw: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    text = str(raw or "").strip()
    if not text:
        raise ValueError("公钥为空")
    candidate = Path(text)
    if candidate.is_file():
        text = candidate.read_text(encoding="utf-8").strip()
    if text.startswith("-----BEGIN"):
        return load_pem_public_key(text.encode("utf-8"))
    compact = "".join(text.split())
    blob = base64.b64decode(compact, validate=True)
    if blob.startswith(b"-----BEGIN"):
        return load_pem_public_key(blob)
    if len(blob) == 32:
        return Ed25519PublicKey.from_public_bytes(blob)
    raise ValueError("公钥解码后不是 32 字节 Ed25519 原始公钥")


def generate_keypair() -> tuple[str, str]:
    """返回 (私钥 base64, 公钥 base64)，均为 32 字节原始 Ed25519 密钥。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, NoEncryption

    private_key = Ed25519PrivateKey.generate()
    private_b64 = base64.b64encode(
        private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    ).decode("ascii")
    public_b64 = base64.b64encode(
        private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    return private_b64, public_b64


def catalog_payload(data: dict) -> bytes:
    unsigned = {k: v for k, v in data.items() if k != "signature"}
    return json.dumps(
        unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sign_catalog(data: dict, private_key: str) -> dict:
    if not isinstance(data, dict):
        raise ValueError("catalog 必须是 JSON 对象")
    key = _load_private_key(private_key)
    signature = key.sign(catalog_payload(data))
    signed = {k: v for k, v in data.items() if k != "signature"}
    signed["signature"] = base64.b64encode(signature).decode("ascii")
    return signed


def verify_catalog(data: dict, public_key: str) -> bool:
    from cryptography.exceptions import InvalidSignature

    if not isinstance(data, dict):
        return False
    signature = data.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        return False
    try:
        key = _load_public_key(public_key)
        key.verify(base64.b64decode("".join(signature.split())), catalog_payload(data))
        return True
    except (InvalidSignature, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识库扩展目录 Ed25519 签名工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("generate-key", help="生成 Ed25519 密钥对（base64 原始密钥）")

    sign_parser = sub.add_parser("sign", help="对 catalog JSON 签名并写入 signature 字段")
    sign_parser.add_argument("catalog", help="catalog JSON 文件路径")
    sign_parser.add_argument("--key", required=True, help="私钥 base64 / 密钥文件 / PEM 文件")
    sign_parser.add_argument("--output", default="", help="输出路径（默认覆盖输入）")

    verify_parser = sub.add_parser("verify", help="校验 catalog 签名")
    verify_parser.add_argument("catalog", help="catalog JSON 文件路径")
    verify_parser.add_argument("--public-key", required=True, help="公钥 base64 / 文件 / PEM 文件")

    args = parser.parse_args(argv)
    if args.command == "generate-key":
        private_b64, public_b64 = generate_keypair()
        print(f"PRIVATE_KEY={private_b64}")
        print(f"PUBLIC_KEY={public_b64}")
        return 0
    if args.command == "sign":
        path = Path(args.catalog)
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        signed = sign_catalog(data, args.key)
        out = Path(args.output) if args.output else path
        out.write_text(
            json.dumps(signed, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        print(f"已签名：{out}")
        return 0
    if args.command == "verify":
        path = Path(args.catalog)
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        ok = verify_catalog(data, args.public_key)
        print("验签通过" if ok else "验签失败")
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
