"""Order-backed connector contracts, controlled downloads and buyer receipts."""

import hashlib
import hmac
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import BigInteger, DateTime, ForeignKey, String, Text, select
from sqlalchemy.orm import Mapped, mapped_column

from . import connector_pki
from .ndi_connector import utc
from .order_economics import money

METHOD = "connector_download"
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ResourceBody(BaseModel):
    product_version_id: str = Field(min_length=1, max_length=36)
    resource_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,120}$")
    filename: str = Field(min_length=1, max_length=255)
    sha256: Digest
    size: int = Field(strict=True, gt=0, le=2**63 - 1)
    download_url: str = Field(min_length=1, max_length=500)
    browser_allowed: bool = False


class SignBody(BaseModel):
    contract_sha256: Digest
    password: str = Field(min_length=1, max_length=256, repr=False)


class GrantBody(BaseModel):
    grant: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    sent_at_ms: int = Field(strict=True, gt=0, le=9999999999999)
    signature: str = Field(min_length=1, max_length=1024)


class ReceiptBody(GrantBody):
    sha256: Digest
    size: int = Field(strict=True, gt=0, le=2**63 - 1)


class ConfirmBody(BaseModel):
    receipt_id: Digest


def digest_of(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def download_endpoint(value: str) -> str:
    if any(char.isspace() or ord(char) < 32 for char in value) or "\\" in value:
        raise ValueError("无效连接器地址")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or parts.path != "/download" or parts.port == 0):
        raise ValueError("连接器下载地址须为 HTTPS /download，地址中不得包含凭据或参数")
    return value


def contract_seal(document_hash: str, user, tenant: str, side: str, at: datetime) -> str:
    """Seal the reauthenticated approval as pilot evidence, including the exact statement."""
    try:
        cert_pem = Path(os.environ["MARKET_NDI_CONTRACT_CERT_FILE"]).read_bytes()
        key = serialization.load_pem_private_key(
            Path(os.environ["MARKET_NDI_CONTRACT_KEY_FILE"]).read_bytes(), password=None,
        )
        cert = x509.load_pem_x509_certificate(cert_pem)
        if (not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1)
                or key.public_key() != cert.public_key() or not cert.not_valid_before_utc <= at < cert.not_valid_after_utc
                or not cert.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature):
            raise ValueError("Configured certificate cannot seal pilot contract approval")
    except (OSError, KeyError, ValueError, TypeError, x509.ExtensionNotFound) as exc:
        raise HTTPException(503, "连接器合约测试签章服务不可用") from exc
    statement = {"profile": "market_pilot_platform_attestation_v1", "contract_sha256": document_hash,
                 "user_id": user.id, "enterprise_id": tenant, "side": side, "signed_at": at.isoformat()}
    signature = key.sign(canonical(statement).encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    return canonical({"statement": statement, "signature_hex": signature.hex(), "certificate_pem": cert_pem.decode("ascii")})


def install(ns):
    app, Base = ns["app"], ns["Base"]
    Connector = ns["ndi_connector"]["model"]
    Product, Version, Order, Task, Enterprise, Membership = (
        ns[name] for name in ("Product", "ProductReleaseVersion", "Order", "DeliveryTask", "Enterprise", "Membership"))
    now, audit, notify = (ns[name] for name in ("now", "audit", "notify_business_event"))
    current_user, db_session = ns["current_user"], ns["db_session"]

    class Resource(Base):
        __tablename__ = "ndi_delivery_resources"
        version_id: Mapped[str] = mapped_column(ForeignKey("product_release_versions.id", ondelete="CASCADE"), primary_key=True)
        connector_id: Mapped[str] = mapped_column(ForeignKey("ndi_connectors.id"), index=True)
        resource_id: Mapped[str] = mapped_column(String(120))
        filename: Mapped[str] = mapped_column(String(255))
        sha256: Mapped[str] = mapped_column(String(64))
        size: Mapped[int] = mapped_column(BigInteger)
        download_url: Mapped[str] = mapped_column(String(500))
        browser_allowed: Mapped[bool]

    class Contract(Base):
        __tablename__ = "ndi_delivery_contracts"
        order_id: Mapped[str] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
        document_json: Mapped[str] = mapped_column(Text)
        sha256: Mapped[str] = mapped_column(String(64))
        buyer_connector_id: Mapped[str | None] = mapped_column(String(36))
        buyer_actor: Mapped[str | None] = mapped_column(String(36))
        provider_actor: Mapped[str | None] = mapped_column(String(36))
        buyer_evidence: Mapped[str | None] = mapped_column(Text)
        provider_evidence: Mapped[str | None] = mapped_column(Text)
        effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        receipt_id: Mapped[str | None] = mapped_column(String(64))
        confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    class Grant(Base):
        __tablename__ = "ndi_delivery_grants"
        id: Mapped[str] = mapped_column(String(64), primary_key=True)
        order_id: Mapped[str] = mapped_column(ForeignKey("ndi_delivery_contracts.order_id", ondelete="CASCADE"), index=True)
        issued_by: Mapped[str] = mapped_column(String(36))
        expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
        claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        receipt_signature: Mapped[str | None] = mapped_column(Text)

    def usable(connector, *, online=False):
        if (not connector or connector.status != "approved" or not connector.certificate_expires_at
                or utc(connector.certificate_expires_at) <= now()):
            return False
        try:
            issuer = connector_pki.load_issuer(now())
        except connector_pki.IssuerUnavailable:
            return False
        if connector.issuer_fingerprint != issuer.fingerprint(hashes.SHA256()).hex():
            return False
        if online:
            return bool(connector.last_seen_at and (now() - utc(connector.last_seen_at)).total_seconds()
                        < connector.heartbeat_interval_seconds * connector.missed_heartbeat_limit)
        return True

    def resource_for(db, product, version_id, *, online=False):
        resource = db.get(Resource, version_id)
        connector = db.get(Connector, resource.connector_id) if resource else None
        return (resource if connector and connector.enterprise_id == product.enterprise_id
                and usable(connector, online=online) else None)

    def snapshot(db, product, version, buyer_id):
        resource = resource_for(db, product, version.id, online=True)
        if not resource:
            raise HTTPException(409, "提供方连接器离线或交付资源不可用")
        buyer_connector = db.scalar(select(Connector.id).where(
            Connector.enterprise_id == buyer_id, Connector.status == "approved")
            .order_by(Connector.created_at, Connector.id).limit(1))
        if buyer_id == product.enterprise_id:
            raise HTTPException(409, "连接器交易须由不同的企业签署")
        if buyer_connector:
            raise HTTPException(409, "买方连接器点对点交付尚未启用")
        if not resource.browser_allowed:
            raise HTTPException(409, "此数据版本的合约仅允许通过买方连接器接收")
        return {key: getattr(resource, key) for key in (
            "connector_id", "resource_id", "filename", "sha256", "size", "download_url", "browser_allowed"
        )} | {"buyer_connector_id": buyer_connector}

    def initialize(db, order, quote):
        if order.delivery_method_snapshot != METHOD:
            return
        delivery = quote["delivery"]["connector_resource"]
        product = quote["product"]
        document = {
            "profile": "market_connector_contract_v1", "order_no": order.order_no,
            "buyer_enterprise_id": order.buyer_enterprise_id,
            "buyer_enterprise_name": order.buyer_name,
            "provider_enterprise_id": product.enterprise_id,
            "provider_enterprise_name": db.get(Enterprise, product.enterprise_id).name,
            "product_id": product.id, "product_name": product.name,
            "product_version_id": order.product_version_id, "product_version_code": order.product_version_code,
            "resource_id": delivery["resource_id"], "file_name": delivery["filename"],
            "sha256": delivery["sha256"], "size_bytes": delivery["size"],
            "amount": str(money(order.amount)), "currency": product.currency,
            "authorization_conditions": product.authorization_conditions,
            "delivery_mode": "connector" if delivery["buyer_connector_id"] else "browser",
        }
        data = canonical(document)
        db.add(Contract(order_id=order.id, document_json=data, sha256=digest_of(data),
                        buyer_connector_id=delivery["buyer_connector_id"]))

    def parties(db, user, order):
        if user.platform_role or user.verified_status != "verified":
            return {}
        ids = {order.buyer_enterprise_id, order.provider_enterprise_id}
        authorized = set(db.scalars(select(Membership.enterprise_id).join(
            Enterprise, Enterprise.id == Membership.enterprise_id).where(
            Membership.user_id == user.id, Membership.enterprise_id.in_(ids),
            Membership.status == "active", Membership.role.in_(("super_admin", "enterprise_admin")),
            Enterprise.verification_status == "verified",
        )).all())
        return {side: tenant for side, tenant in (
            ("buyer", order.buyer_enterprise_id), ("provider", order.provider_enterprise_id),
        ) if tenant in authorized}

    def order_record(db, oid, for_update=False):
        stmt = select(Order).where(Order.id == oid)
        order = db.scalar(stmt.with_for_update().execution_options(populate_existing=True) if for_update else stmt)
        contract = db.get(Contract, oid) if order and order.delivery_method_snapshot == METHOD else None
        if not contract:
            raise HTTPException(404, "连接器交付订单不存在")
        return order, contract

    def ensure_parties(db, user, order, request):
        roles = parties(db, user, order)
        selected = request.headers.get("X-Enterprise-Id", "")
        if selected:
            roles = {side: tenant for side, tenant in roles.items() if tenant == selected}
        if not roles:
            raise HTTPException(404, "连接器交付订单不存在")
        return roles

    def valid_order(db, order):
        product = db.get(Product, order.product_id)
        return (product and product.status != "security_unpublished" and order.main_status not in {"cancelled", "closed"}
                and order.payment_status not in {"refunded", "refunding"} and money(order.refunded_amount) == 0)

    def ready(db, order, contract):
        return (valid_order(db, order) and contract.effective_at and order.payment_status == "paid"
                and money(order.paid_amount) == money(order.amount))

    def require_contract_proof(order, contract):
        if digest_of(contract.document_json) != contract.sha256:
            raise HTTPException(409, "合约原文完整性校验失败")
        try:
            trusted = x509.load_pem_x509_certificate(Path(os.environ["MARKET_NDI_CONTRACT_CERT_FILE"]).read_bytes())
            for side in ("buyer", "provider"):
                proof = json.loads(getattr(contract, side + "_evidence"))
                statement = proof["statement"]
                certificate = x509.load_pem_x509_certificate(proof["certificate_pem"].encode("ascii"))
                signed = datetime.fromisoformat(statement["signed_at"])
                if (certificate.fingerprint(hashes.SHA256()) != trusted.fingerprint(hashes.SHA256())
                        or statement["profile"] != "market_pilot_platform_attestation_v1"
                        or statement["contract_sha256"] != contract.sha256 or statement["side"] != side
                        or statement["user_id"] != getattr(contract, side + "_actor")
                        or statement["enterprise_id"] != getattr(order, side + "_enterprise_id")
                        or not certificate.not_valid_before_utc <= signed < certificate.not_valid_after_utc):
                    raise ValueError("Invalid contract evidence")
                certificate.public_key().verify(bytes.fromhex(proof["signature_hex"]),
                                                canonical(statement).encode("utf-8"), ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, OSError, KeyError, ValueError, TypeError) as exc:
            raise HTTPException(409, "合约签署证据验证失败") from exc

    def frozen(order):
        return ns["order_economics"]["delivery_snapshot"](order)["connector_resource"]

    def task_for(db, order):
        task = db.scalar(select(Task).where(Task.order_id == order.id, Task.method == METHOD).with_for_update())
        if task is None:
            raise HTTPException(409, "未生成连接器交付任务")
        return task

    def summarize(db, order, contract, roles, actor):
        resource = frozen(order)
        receipt = db.get(Grant, contract.receipt_id) if contract.receipt_id else None
        connector = db.get(Connector, resource["connector_id"])
        is_ready = bool(ready(db, order, contract))
        if contract.confirmed_at:
            stage = "completed"
        elif not valid_order(db, order):
            stage = "unavailable"
        elif not contract.effective_at:
            stage = "awaiting_contract"
        elif not is_ready:
            stage = "awaiting_payment"
        elif receipt:
            stage = "manual_followup" if now() - utc(receipt.reported_at) >= timedelta(hours=24) else "awaiting_receipt"
        else:
            stage = "awaiting_transfer"
        document = json.loads(contract.document_json)
        text = "\n".join((
            f"订单号：{document['order_no']}",
            f"提供方：{document['provider_enterprise_name']}",
            f"购买方：{document['buyer_enterprise_name']}",
            f"数据产品：{document['product_name']}（{document['product_version_code']}）",
            f"交付文件：{document['file_name']}（{document['size_bytes']} 字节）",
            f"文件 SHA-256：{document['sha256']}",
            f"订单金额：{document['amount']} {document['currency']}",
            f"使用与授权条件：{document['authorization_conditions']}",
            "双方签署并确认付款后发放交付授权。供方上报签名传输回执后，由买方确认收货。",
            "本合约使用测试签章证书记录经办人签署。",
        ))
        return {
            "contract": {"sha256": contract.sha256, "text": text,
                         "buyer_signed": bool(contract.buyer_evidence), "provider_signed": bool(contract.provider_evidence),
                         "effective": bool(contract.effective_at)},
            "mode": "connector" if contract.buyer_connector_id else "browser", "status": stage,
            "receipt": {"id": receipt.id, "sha256": resource["sha256"], "size": resource["size"],
                        "reported_at": utc(receipt.reported_at)} if receipt else None,
            "can_sign": valid_order(db, order) and len(roles) == 1 and any(
                not getattr(contract, side + "_actor") and actor != getattr(
                    contract, ("provider" if side == "buyer" else "buyer") + "_actor") for side in roles),
            "can_download": bool("buyer" in roles and is_ready and not contract.buyer_connector_id
                                 and resource["browser_allowed"] and not receipt and usable(connector, online=True)),
            "can_confirm": bool("buyer" in roles and is_ready and receipt and not contract.confirmed_at),
        }

    @app.put("/api/ndi/connectors/{connector_id}/resources")
    def bind_resource(connector_id: uuid.UUID, body: ResourceBody,
                      user=Depends(current_user), db=Depends(db_session)):
        connector = db.get(Connector, str(connector_id))
        if user.platform_role or not connector:
            raise HTTPException(404, "连接器不存在")
        ns["trading_policy"]["require_buyer"](db, user, connector.enterprise_id)
        version = db.get(Version, body.product_version_id)
        product = db.scalar(select(Product).where(Product.id == version.product_id).with_for_update()) if version else None
        if not product or product.enterprise_id != connector.enterprise_id:
            raise HTTPException(404, "数据集版本不存在")
        if (product.product_type != "dataset" or product.status not in {"draft", "rejected"}
                or not usable(connector) or db.scalar(select(Order.id).where(Order.product_id == product.id).limit(1))):
            raise HTTPException(409, "仅未产生订单的草稿或驳回数据集可绑定已认证连接器")
        try:
            url = download_endpoint(body.download_url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if any(char in body.filename for char in "/\\") or any(ord(char) < 32 for char in body.filename):
            raise HTTPException(422, "文件名不能含有路径或控制字符")
        if db.scalar(select(ns["FileObject"].id).where(
            ns["FileObject"].product_id == product.id, ns["FileObject"].file_role == "product_data",
            ns["FileObject"].status != "deleted").limit(1)):
            raise HTTPException(409, "已有平台交付文件的数据集请另外创建连接器交付产品")
        db.merge(Resource(version_id=version.id, connector_id=connector.id, resource_id=body.resource_id,
                          filename=body.filename, sha256=body.sha256, size=body.size,
                          download_url=url, browser_allowed=body.browser_allowed))
        product.delivery_method = METHOD
        audit(db, user.id, "ndi_resource_bound", "product", product.id, category="product",
              tenant_id=product.enterprise_id, after={"version_id": version.id, "sha256": body.sha256})
        db.commit()
        return {"product_id": product.id, "product_version_id": version.id, "delivery_method": METHOD}

    @app.get("/api/products/{product_id}/connector-resources")
    def product_resources(product_id: str, request: Request,
                          user=Depends(current_user), db=Depends(db_session)):
        product = db.get(Product, product_id)
        if not product or user.platform_role or product.enterprise_id != request.headers.get("X-Enterprise-Id", product.enterprise_id):
            raise HTTPException(404, "产品不存在")
        ns["trading_policy"]["require_buyer"](db, user, product.enterprise_id)
        rows = db.scalars(select(Resource).join(Version, Version.id == Resource.version_id)
                          .where(Version.product_id == product.id).order_by(Version.created_at)).all()
        return {"items": [{key: getattr(row, key) for key in (
            "version_id", "connector_id", "resource_id", "filename", "sha256", "size",
            "download_url", "browser_allowed")} for row in rows]}

    @app.get("/api/orders/{order_id}/connector-delivery")
    def delivery(order_id: str, request: Request, response: Response,
                 user=Depends(current_user), db=Depends(db_session)):
        order, contract = order_record(db, order_id)
        roles = {} if user.platform_role in {"super_admin", "platform_operator", "delivery_monitor"} else ensure_parties(db, user, order, request)
        response.headers["Cache-Control"] = "no-store"
        return summarize(db, order, contract, roles, user.id)

    @app.post("/api/orders/{order_id}/connector-contract/sign")
    def sign(order_id: str, body: SignBody, request: Request,
             user=Depends(current_user), db=Depends(db_session)):
        order, contract = order_record(db, order_id, True)
        roles = ensure_parties(db, user, order, request)
        if len(roles) != 1:
            raise HTTPException(409, "请选择实际签署企业")
        side, tenant = next(iter(roles.items()))
        opposite = "provider" if side == "buyer" else "buyer"
        if not valid_order(db, order) or getattr(contract, opposite + "_actor") == user.id:
            raise HTTPException(409, "订单不可签署，或该经办人已代表另一方签署")
        if not hmac.compare_digest(body.contract_sha256, contract.sha256):
            raise HTTPException(409, "合约摘要不一致，请刷新核对后签署")
        if getattr(contract, side + "_actor"):
            return summarize(db, order, contract, roles, user.id)
        if not ns["verify_password"](body.password, user.password_hash):
            raise HTTPException(403, "当前登录密码错误")
        at = now()
        evidence = contract_seal(contract.sha256, user, tenant, side, at)
        setattr(contract, side + "_actor", user.id)
        setattr(contract, side + "_evidence", evidence)
        if getattr(contract, opposite + "_evidence"):
            contract.effective_at = at
        audit(db, user.id, "ndi_contract_sign", "order", order.id, category="delivery", order_id=order.id,
              tenant_id=tenant, after={"side": side, "sha256": contract.sha256,
                                       "effective": bool(contract.effective_at)})
        db.commit()
        return summarize(db, order, contract, roles, user.id)

    @app.post("/api/orders/{order_id}/connector-delivery/grant")
    def issue_grant(order_id: str, request: Request, response: Response,
                    user=Depends(current_user), db=Depends(db_session)):
        order, contract = order_record(db, order_id, True)
        roles = ensure_parties(db, user, order, request)
        if "buyer" not in roles:
            raise HTTPException(403, "仅买方企业管理员可获取下载凭证")
        if not summarize(db, order, contract, roles, user.id)["can_download"]:
            raise HTTPException(409, "未达到授权下载条件")
        require_contract_proof(order, contract)
        at = now()
        # Invalidate earlier unclaimed credentials when issuing a fresh one.
        for old in db.scalars(select(Grant).where(Grant.order_id == order.id,
                                                  Grant.expires_at > at, Grant.claimed_at.is_(None))):
            old.expires_at = at
        token = secrets.token_urlsafe(32)
        expires = at + timedelta(minutes=5)
        db.add(Grant(id=digest_of(token), order_id=order.id, issued_by=user.id, expires_at=expires))
        audit(db, user.id, "ndi_download_grant", "order", order.id, category="delivery", order_id=order.id,
              tenant_id=order.buyer_enterprise_id, after={"expires_at": expires.isoformat()})
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        return {"download_url": frozen(order)["download_url"], "grant": token, "expires_at": expires}

    def authorize_connector(db, connector_id, body, operation):
        at = now()
        grant_id = digest_of(body.grant)
        ref = db.get(Grant, grant_id)
        if not ref:
            raise HTTPException(404, "下载凭证无效")
        order, contract = order_record(db, ref.order_id, True)
        grant = db.scalar(select(Grant).where(Grant.id == grant_id).with_for_update()
                          .execution_options(populate_existing=True))
        resource = frozen(order)
        connector = db.scalar(select(Connector).where(Connector.id == str(connector_id)).with_for_update())
        if (resource["connector_id"] != str(connector_id) or contract.buyer_connector_id
                or not resource["browser_allowed"] or not ready(db, order, contract)
                or not usable(connector)):
            raise HTTPException(403, "当前连接器未获准交付该订单资源")
        require_contract_proof(order, contract)
        if abs(int(at.timestamp() * 1000) - body.sent_at_ms) > 30000:
            raise HTTPException(401, "连接器请求时间偏差过大")
        content_hash, size = (body.sha256, body.size) if operation == "receipt" else ("", 0)
        message = f"market-connector-download-v1\n{operation}\n{connector_id}\n{grant_id}\n{body.sent_at_ms}\n{content_hash}\n{size}\n"
        try:
            connector_pki.verify_signature(connector_pki.load_issuer(at), connector.certificate_pem,
                                           str(connector_id), message.encode("ascii"), body.signature, at)
        except (ValueError, connector_pki.IssuerUnavailable) as exc:
            raise HTTPException(401, "连接器签名验证失败") from exc
        return order, contract, grant, resource, at

    @app.post("/api/ndi/connectors/{connector_id}/download-grants/claim")
    def claim(connector_id: uuid.UUID, body: GrantBody, response: Response, db=Depends(db_session)):
        order, contract, grant, resource, at = authorize_connector(db, connector_id, body, "claim")
        if contract.receipt_id or grant.claimed_at or at >= utc(grant.expires_at):
            raise HTTPException(409, "下载凭证已使用或已过期")
        grant.claimed_at = at
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        return {key: resource[key] for key in ("resource_id", "sha256", "size", "filename")}

    @app.post("/api/ndi/connectors/{connector_id}/download-grants/receipt")
    def report(connector_id: uuid.UUID, body: ReceiptBody, db=Depends(db_session)):
        order, contract, grant, resource, at = authorize_connector(db, connector_id, body, "receipt")
        if (not grant.claimed_at or at - utc(grant.claimed_at) > timedelta(hours=24)
                or body.sha256 != resource["sha256"] or body.size != resource["size"]):
            raise HTTPException(409, "交付证据与已授权资源不一致或已过期")
        if contract.receipt_id:
            if contract.receipt_id == grant.id:
                return {"receipt_id": grant.id}
            raise HTTPException(409, "已存在该订单的交付记录")
        task = task_for(db, order)
        before = {"main_status": order.main_status, "delivery_status": order.delivery_status}
        grant.reported_at = at
        grant.receipt_signature = canonical({"sent_at_ms": body.sent_at_ms, "signature": body.signature,
            "certificate_pem": db.get(Connector, str(connector_id)).certificate_pem})
        contract.receipt_id = grant.id
        task.status, task.note, task.sla_due_at = "pending_acceptance", "等待买方确认连接器交付", at + timedelta(hours=24)
        task.next_retry_at = None
        order.main_status, order.delivery_status = "pending_confirmation", "pending_acceptance"
        for field, target in (("main", order.main_status), ("delivery", order.delivery_status)):
            db.add(ns["OrderStateLog"](order_id=order.id, domain=field, from_status=before[field + "_status"],
                to_status=target, action="ndi_connector_receipt", operator=str(connector_id), reason="供方签名传输回执"))
        audit(db, str(connector_id), "ndi_connector_receipt", "order", order.id, category="delivery", order_id=order.id,
              before=before, after={"receipt_id": grant.id, "sha256": body.sha256, "size": body.size})
        notify(db, "连接器交付待确认", f"订单 {order.order_no} 已收到供方签名传输回执，请确认收货。",
               "order", order.id, event_key=f"ndi:receipt:{order.id}", category="delivery",
               tenant_id=order.buyer_enterprise_id, enterprise_ids=(order.buyer_enterprise_id,))
        db.commit()
        return {"receipt_id": grant.id}

    @app.post("/api/orders/{order_id}/connector-delivery/confirm")
    def confirm(order_id: str, body: ConfirmBody, request: Request,
                user=Depends(current_user), db=Depends(db_session)):
        order, contract = order_record(db, order_id, True)
        roles = ensure_parties(db, user, order, request)
        if "buyer" not in roles:
            raise HTTPException(403, "仅买方企业管理员可确认收货")
        if not ready(db, order, contract) or body.receipt_id != contract.receipt_id:
            raise HTTPException(409, "未找到此订单的有效传输证据")
        receipt = db.get(Grant, contract.receipt_id)
        require_contract_proof(order, contract)
        if not receipt or not receipt.reported_at or not receipt.receipt_signature:
            raise HTTPException(409, "供方传输证据不存在")
        if not contract.confirmed_at:
            task = task_for(db, order)
            for domain, target in (("main", "completed"), ("delivery", "accepted")):
                attribute = domain + "_status"
                ns["log_state"](db, order, domain, getattr(order, attribute), target, "ndi_confirm_delivery", user, "买方确认收货")
                setattr(order, attribute, target)
            task.status, task.note = "completed", "买方确认收货，供方传输证据已备案"
            contract.confirmed_at = now()
            audit(db, user.id, "ndi_confirm_delivery", "order", order.id, category="delivery", order_id=order.id,
                  tenant_id=order.buyer_enterprise_id, after={"receipt_id": receipt.id, "delivery_status": "accepted"})
            ns["notify_order_event"](db, order, "delivery_succeeded", receipt.id, target_type="delivery_task", target_id=task.id)
            db.commit()
        return summarize(db, order, contract, roles, user.id)

    def guard(order, action=None):
        if order.delivery_method_snapshot == METHOD and (action is None or action in {
            "create_task", "start_delivery", "submit_delivery", "accept_delivery", "reject_delivery",
            "confirm_order", "close_order", "mark_exception", "retry_delivery",
        }):
            raise HTTPException(409, "连接器交付必须通过验签和收货确认流程")

    return {"Resource": Resource, "Contract": Contract, "Grant": Grant, "resource_for": resource_for,
            "snapshot": snapshot, "initialize": initialize, "guard": guard}
