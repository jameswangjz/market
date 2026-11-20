"""Direct-issuer certificate profile for Market's local connector pilot."""

import base64
import os
from binascii import Error as Base64Error
from datetime import datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


class IssuerUnavailable(Exception):
    pass


def connector_uri(connector_id: str) -> str:
    return f"urn:market:connector:{connector_id}"


def heartbeat_payload(connector_id: str, sent_at_ms: int) -> bytes:
    return f"market-connector-heartbeat-v1\n{connector_id}\n{sent_at_ms}\n".encode("ascii")


def check_key(key) -> None:
    if isinstance(key, rsa.RSAPublicKey) and 2048 <= key.key_size <= 4096:
        return
    if isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        return
    raise ValueError("连接器证书仅支持 RSA 2048–4096 位或 P-256 公钥")


def read_request(pem: str) -> tuple[x509.CertificateSigningRequest, str]:
    try:
        csr = x509.load_pem_x509_csr(pem.encode("ascii"))
        key = csr.public_key()
        check_key(key)
        if not csr.is_signature_valid:
            raise ValueError("证书签名请求签名无效")
    except (InvalidSignature, UnsupportedAlgorithm, UnicodeError) as exc:
        raise ValueError("证书签名请求无效") from exc
    digest = hashes.Hash(hashes.SHA256())
    digest.update(key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    return csr, digest.finalize().hex()


def load_issuer(at: datetime) -> x509.Certificate:
    try:
        cert = x509.load_pem_x509_certificate(Path(os.environ["MARKET_CONNECTOR_CA_CERT_FILE"]).read_bytes())
        check_key(cert.public_key())
        ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        if not ca.ca or not usage.key_cert_sign or not usage.crl_sign:
            raise ValueError("Issuer requires certificate and CRL signing key usages")
        if not cert.not_valid_before_utc <= at < cert.not_valid_after_utc:
            raise ValueError("Issuer is outside its validity period")
    except (OSError, KeyError, ValueError, x509.ExtensionNotFound, UnsupportedAlgorithm) as exc:
        raise IssuerUnavailable from exc
    return cert


def load_signing_key(issuer: x509.Certificate):
    try:
        key = serialization.load_pem_private_key(
            Path(os.environ["MARKET_CONNECTOR_CA_KEY_FILE"]).read_bytes(), password=None,
        )
        if key.public_key() != issuer.public_key():
            raise ValueError("Issuer certificate does not match signing key")
    except (OSError, KeyError, ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise IssuerUnavailable from exc
    return key


def issue_certificate(
    issuer: x509.Certificate, csr: x509.CertificateSigningRequest, connector_id: str, at: datetime,
) -> x509.Certificate:
    key = load_signing_key(issuer)
    return (x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, connector_id)]))
        .issuer_name(issuer.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(max(at - timedelta(seconds=30), issuer.not_valid_before_utc))
        .not_valid_after(min(at + timedelta(days=90), issuer.not_valid_after_utc))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([
            x509.UniformResourceIdentifier(connector_uri(connector_id)),
        ]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(csr.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()), critical=False)
        .sign(key, hashes.SHA256()))


def verify_heartbeat(
    issuer: x509.Certificate, certificate_pem: str, connector_id: str,
    sent_at_ms: int, signature: str, at: datetime,
) -> None:
    verify_signature(issuer, certificate_pem, connector_id,
                     heartbeat_payload(connector_id, sent_at_ms), signature, at)


def verify_signature(
    issuer: x509.Certificate, certificate_pem: str, connector_id: str,
    payload: bytes, signature: str, at: datetime,
) -> None:
    cert = x509.load_pem_x509_certificate(certificate_pem.encode("ascii"))
    try:
        cert.verify_directly_issued_by(issuer)
        if not cert.not_valid_before_utc <= at < cert.not_valid_after_utc:
            raise ValueError("证书不在有效期内")
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if (san.get_values_for_type(x509.UniformResourceIdentifier) != [connector_uri(connector_id)]
                or ExtendedKeyUsageOID.CLIENT_AUTH not in usage):
            raise ValueError("证书未授权当前连接器")
        verify_key_signature(cert.public_key(), payload, signature)
    except (InvalidSignature, UnsupportedAlgorithm, x509.ExtensionNotFound) as exc:
        raise ValueError("连接器身份或心跳签名不匹配") from exc


def verify_key_signature(key, payload: bytes, signature: str) -> None:
    try:
        raw_signature = base64.b64decode(signature, validate=True)
        check_key(key)
        if isinstance(key, rsa.RSAPublicKey):
            key.verify(raw_signature, payload, padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size,
            ), hashes.SHA256())
        else:
            key.verify(raw_signature, payload, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, UnsupportedAlgorithm, Base64Error) as exc:
        raise ValueError("连接器签名不匹配") from exc


def create_crl(
    issuer: x509.Certificate, revoked: list[tuple[int, datetime]], at: datetime,
) -> bytes:
    builder = (x509.CertificateRevocationListBuilder()
        .issuer_name(issuer.subject)
        .last_update(at)
        .next_update(min(at + timedelta(hours=24), issuer.not_valid_after_utc))
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()), critical=False))
    for serial, revoked_at in revoked:
        entry = (x509.RevokedCertificateBuilder()
            .serial_number(serial)
            .revocation_date(revoked_at)
            .build())
        builder = builder.add_revoked_certificate(entry)
    return builder.sign(load_signing_key(issuer), hashes.SHA256()).public_bytes(serialization.Encoding.DER)
