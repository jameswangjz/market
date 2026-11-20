"""HTTPS registration endpoint validation and connector key ownership proof."""

import base64
import ipaddress
import json
import os
import secrets
import socket
import ssl
import uuid
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import BaseModel, Field

from .connector_pki import verify_key_signature


class EndpointVerificationError(ValueError):
    pass


class EndpointChallenge(BaseModel):
    connector_id: uuid.UUID
    nonce: str = Field(pattern=r"^[a-f0-9]{64}$")


def normalize_https_url(value: str) -> str:
    if not value or "\\" in value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("地址须为有效的 HTTPS URL")
    try:
        parts = urlsplit(value)
        url = httpx.URL(value)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.port == 0 or "?" in value or "#" in value
                or "%" in parts.netloc or not url.host):
            raise ValueError
    except (ValueError, httpx.InvalidURL) as exc:
        raise ValueError("地址须为 HTTPS URL，且不得包含用户名、密码、查询参数或片段") from exc
    return str(url).rstrip("/")


def challenge_payload(challenge: EndpointChallenge) -> bytes:
    return f"market-connector-enrollment-v1\n{challenge.connector_id}\n{challenge.nonce}\n".encode("ascii")


def sign_challenge(key: ec.EllipticCurvePrivateKey, challenge: EndpointChallenge) -> str:
    signature = key.sign(challenge_payload(challenge), ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(signature).decode("ascii")


def resolved_addresses(host: str, port: int):
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(ipaddress.ip_address(result[4][0]) for result in infos))


def permitted_address(address, private_allowed: bool) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id or address.sixtofour or address.teredo:
            return False
        address = address.ipv4_mapped or address
    if address.is_multicast or address.is_loopback or address.is_link_local or address.is_unspecified or address.is_reserved:
        return False
    return address.is_global or private_allowed


def request_proof(api_url: str, challenge: EndpointChallenge, *, transport=None) -> str:
    """Pin the checked IP while retaining hostname validation, and disable redirects."""
    target = httpx.URL(api_url + "/identity-challenge")
    authority = target.netloc.decode("ascii").lower()
    private_allowlist = {
        value.strip().lower() for value in os.getenv("MARKET_NDI_CONNECTOR_PRIVATE_ENDPOINTS", "").split(",")
        if value.strip()
    }
    try:
        addresses = resolved_addresses(target.host, target.port or 443)
    except (OSError, ValueError) as exc:
        raise EndpointVerificationError("连接器接口地址无法解析") from exc
    if not addresses or any(not permitted_address(address, authority in private_allowlist) for address in addresses):
        raise EndpointVerificationError("连接器地址须可安全访问，私网入口需由部署管理员配置允许清单")
    try:
        tls = ssl.create_default_context()
        if ca_file := os.getenv("MARKET_NDI_CONNECTOR_ENDPOINT_CA_FILE"):
            tls.load_verify_locations(cafile=ca_file)
    except (OSError, ValueError) as exc:
        raise EndpointVerificationError("连接器核验的信任证书配置无效") from exc

    with httpx.Client(verify=tls, trust_env=False, timeout=5, follow_redirects=False, transport=transport) as client:
        for address in addresses[:2]:
            pinned = target.copy_with(host=str(address))
            try:
                with client.stream("POST", pinned, json=challenge.model_dump(mode="json"),
                                   headers={"Host": authority, "Accept-Encoding": "identity"},
                                   extensions={"sni_hostname": target.host}) as response:
                    if response.status_code != 200:
                        raise EndpointVerificationError("连接器核验接口须直接返回成功响应")
                    content = bytearray()
                    for chunk in response.iter_raw(chunk_size=2048):
                        content.extend(chunk)
                        if len(content) > 4096:
                            raise EndpointVerificationError("连接器核验响应超过允许大小")
                    data = json.loads(content)
                    signature = data.get("signature") if isinstance(data, dict) else None
                    if (not isinstance(data, dict) or data.get("connector_id") != str(challenge.connector_id)
                            or not isinstance(signature, str) or not 1 <= len(signature) <= 1024):
                        raise EndpointVerificationError("连接器核验响应格式或身份标识不匹配")
                    return signature
            except httpx.HTTPError:
                continue
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise EndpointVerificationError("连接器核验响应格式无效") from exc
    raise EndpointVerificationError("无法通过 HTTPS 连接核验接口，请检查地址、网络及服务端证书")


def verify_endpoint(api_url: str, connector_id: str, public_key) -> None:
    challenge = EndpointChallenge(connector_id=uuid.UUID(connector_id), nonce=secrets.token_hex(32))
    signature = request_proof(api_url, challenge)
    try:
        verify_key_signature(public_key, challenge_payload(challenge), signature)
    except ValueError as exc:
        raise EndpointVerificationError("接口响应与登记 CSR 公钥不匹配") from exc
