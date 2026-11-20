"""Connector-side CLI for local key enrollment and authenticated heartbeat."""

import argparse
import base64
import os
import ssl
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .connector_pki import heartbeat_payload


def create_request(key_path: Path) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Market Connector")]))
           .sign(key, hashes.SHA256()))
    descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as key_file:
        key_file.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


def heartbeat_request(key_path: Path, connector_id: uuid.UUID, sent_at_ms: int) -> dict:
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("连接器客户端需要本地生成的 P-256 私钥")
    signature = key.sign(heartbeat_payload(str(connector_id), sent_at_ms), ec.ECDSA(hashes.SHA256()))
    return {"sent_at_ms": sent_at_ms, "signature": base64.b64encode(signature).decode("ascii")}


def send_heartbeat(args) -> None:
    parsed = urlsplit(args.node)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise ValueError("节点地址必须是 HTTPS 站点地址，例如 https://market.example.cn")
    context = ssl.create_default_context(cafile=args.tls_ca)
    url = f"{args.node.rstrip('/')}/api/ndi/connectors/{args.connector_id}/heartbeat"
    with httpx.Client(verify=context, trust_env=False, timeout=10.0) as client:
        response = client.post(url, json=heartbeat_request(args.key, args.connector_id, time.time_ns() // 1_000_000))
        response.raise_for_status()
        print(response.json()["received_at"])


def main():
    parser = argparse.ArgumentParser(description="Market 连接器注册与心跳客户端")
    commands = parser.add_subparsers(required=True, dest="command")
    csr = commands.add_parser("csr", help="写入新私钥并向标准输出打印证书签名请求")
    csr.add_argument("--key", type=Path, required=True)
    heartbeat = commands.add_parser("heartbeat", help="向行业节点发送一次签名心跳")
    heartbeat.add_argument("--key", type=Path, required=True)
    heartbeat.add_argument("--node", required=True)
    heartbeat.add_argument("--connector-id", type=uuid.UUID, required=True)
    heartbeat.add_argument("--tls-ca", help="节点 HTTPS 服务器证书使用的私有信任根")
    args = parser.parse_args()
    try:
        if args.command == "csr":
            sys.stdout.write(create_request(args.key))
        else:
            send_heartbeat(args)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        parser.exit(1, f"连接器操作失败：{exc}\n")


if __name__ == "__main__":
    main()
