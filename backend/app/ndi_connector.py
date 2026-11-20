"""Enterprise enrollment and certificate-backed heartbeat for the local Market pilot."""

import uuid
from datetime import datetime, timezone
from typing import Annotated

from cryptography.hazmat.primitives import hashes, serialization
from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, Field, StrictBool, StringConstraints
from sqlalchemy import BigInteger, DateTime, Integer, String, Text, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from . import connector_pki

OPERATORS = {"super_admin", "platform_operator"}
TrimmedName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
ReviewReason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Enrollment(BaseModel):
    enterprise_id: str = Field(min_length=1, max_length=36)
    name: TrimmedName
    csr_pem: str = Field(min_length=1, max_length=8192)
    heartbeat_interval_seconds: int = Field(default=15, ge=5, le=60)
    missed_heartbeat_limit: int = Field(default=3, ge=3, le=6)
    prior_registration_cleared: StrictBool


class Reason(BaseModel):
    reason: ReviewReason


class Heartbeat(BaseModel):
    sent_at_ms: int = Field(strict=True, gt=0, le=9999999999999)
    signature: str = Field(min_length=1, max_length=1024)


def utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def install(ns):
    app, Base = ns["app"], ns["Base"]
    current_user, db_session = ns["current_user"], ns["db_session"]
    now, audit = ns["now"], ns["audit"]

    def require_enterprise_scope(db, user, enterprise_id):
        if user.platform_role or user.verified_status != "verified":
            raise HTTPException(403, "连接器须由已实名的企业管理人员办理")
        if not enterprise_id.strip():
            raise HTTPException(400, "必须明确指定所属企业")
        enterprise = ns["enterprise_management_scope"](db, user, enterprise_id)
        if enterprise.verification_status != "verified":
            raise HTTPException(403, "请先完成企业实名认证")

    class Connector(Base):
        __tablename__ = "ndi_connectors"
        id: Mapped[str] = mapped_column(String(36), primary_key=True)
        enterprise_id: Mapped[str] = mapped_column(String(36), index=True)
        name: Mapped[str] = mapped_column(String(160))
        csr_pem: Mapped[str] = mapped_column(Text)
        public_key_hash: Mapped[str] = mapped_column(String(64), unique=True)
        status: Mapped[str] = mapped_column(String(24))
        heartbeat_interval_seconds: Mapped[int] = mapped_column(Integer)
        missed_heartbeat_limit: Mapped[int] = mapped_column(Integer)
        last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        last_sent_at_ms: Mapped[int | None] = mapped_column(BigInteger)
        certificate_pem: Mapped[str | None] = mapped_column(Text)
        issuer_fingerprint: Mapped[str | None] = mapped_column(String(64), index=True)
        certificate_serial: Mapped[str | None] = mapped_column(String(40))
        certificate_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
        decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
        decision_reason: Mapped[str | None] = mapped_column(Text)

    def require_operator(user) -> None:
        if user.platform_role not in OPERATORS:
            raise HTTPException(403, "仅平台管理员和平台运营人员可办理连接器审核")

    def record(db, connector_id, *, enterprise_id=None):
        row = db.get(Connector, str(connector_id))
        if not row or (enterprise_id is not None and row.enterprise_id != enterprise_id):
            raise HTTPException(404, "连接器不存在")
        return row

    def view(row):
        at = now()
        online = (
            row.status == "approved"
            and row.certificate_expires_at is not None
            and at < utc(row.certificate_expires_at)
            and row.last_seen_at is not None
            and (at - utc(row.last_seen_at)).total_seconds()
                < row.heartbeat_interval_seconds * row.missed_heartbeat_limit
        )
        return {
            "id": row.id, "enterprise_id": row.enterprise_id, "name": row.name,
            "status": row.status, "online": online,
            "heartbeat_interval_seconds": row.heartbeat_interval_seconds,
            "missed_heartbeat_limit": row.missed_heartbeat_limit,
            "last_seen_at": row.last_seen_at, "created_at": row.created_at,
            "decided_at": row.decided_at, "revoked_at": row.revoked_at,
            "decision_reason": row.decision_reason,
            "certificate_expires_at": row.certificate_expires_at,
        }

    def issuer_at(at):
        try:
            return connector_pki.load_issuer(at)
        except connector_pki.IssuerUnavailable as exc:
            raise HTTPException(503, "未配置有效的连接器签发机构") from exc

    def transition(db, row, previous, **values):
        changed = db.execute(update(Connector).where(
            Connector.id == row.id, Connector.status == previous,
        ).values(**values)).rowcount
        if changed != 1:
            raise HTTPException(409, "连接器状态已改变，请刷新后重试")

    @app.post("/api/ndi/connectors", status_code=201)
    def enroll(body: Enrollment, user=Depends(current_user), db=Depends(db_session)):
        require_enterprise_scope(db, user, body.enterprise_id)
        if not body.prior_registration_cleared:
            raise HTTPException(409, "请先完成原注册地的注销")
        try:
            _, fingerprint = connector_pki.read_request(body.csr_pem)
        except ValueError as exc:
            raise HTTPException(422, "请提交有效的连接器证书签名请求") from exc
        row = Connector(
            id=str(uuid.uuid4()), enterprise_id=body.enterprise_id, name=body.name,
            csr_pem=body.csr_pem, public_key_hash=fingerprint, status="pending_review",
            heartbeat_interval_seconds=body.heartbeat_interval_seconds,
            missed_heartbeat_limit=body.missed_heartbeat_limit, created_at=now(),
        )
        db.add(row)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "该公钥已提交，请使用本连接器的现有申请") from exc
        audit(db, user.id, "ndi_connector_enroll", "ndi_connector", row.id, category="ops",
              tenant_id=row.enterprise_id,
              after={"status": row.status, "prior_registration_cleared_declared": True})
        ns["notify_business_event"](
            db, "接入连接器待审核", f"连接器“{row.name}”已提交审批。",
            "ndi_connector", row.id, event_key=f"ndi:connector-enroll:{row.id}",
            category="review", tenant_id=row.enterprise_id, platform_roles=("super_admin", "platform_operator"),
        )
        db.commit()
        return view(row)

    @app.get("/api/ndi/connectors")
    def list_connectors(enterprise_id: str = "", limit: int = 50, offset: int = 0,
                        user=Depends(current_user), db=Depends(db_session)):
        query = select(Connector)
        if user.platform_role not in OPERATORS | {"delivery_monitor"} or enterprise_id:
            if user.platform_role not in OPERATORS | {"delivery_monitor"}:
                require_enterprise_scope(db, user, enterprise_id)
            query = query.where(Connector.enterprise_id == enterprise_id)
        rows = db.scalars(query.order_by(Connector.created_at.desc(), Connector.id).offset(
            max(0, offset)).limit(max(1, min(limit, 100)))).all()
        return {"items": [view(row) for row in rows]}

    @app.post("/api/ndi/connectors/{connector_id}/approve")
    def approve(connector_id: uuid.UUID, user=Depends(current_user), db=Depends(db_session)):
        require_operator(user)
        row = record(db, connector_id)
        if row.status != "pending_review":
            raise HTTPException(409, "仅待审核的连接器可签发证书")
        at = now()
        issuer = issuer_at(at)
        csr, _ = connector_pki.read_request(row.csr_pem)
        try:
            cert = connector_pki.issue_certificate(issuer, csr, row.id, at)
        except connector_pki.IssuerUnavailable as exc:
            raise HTTPException(503, "连接器签名密钥不可用") from exc
        transition(db, row, "pending_review", status="approved", decided_at=at,
                   certificate_pem=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
                   certificate_serial=format(cert.serial_number, "x"),
                   certificate_expires_at=cert.not_valid_after_utc,
                   issuer_fingerprint=issuer.fingerprint(hashes.SHA256()).hex())
        audit(db, user.id, "ndi_connector_approve", "ndi_connector", row.id, category="ops",
              tenant_id=row.enterprise_id, before={"status": "pending_review"}, after={"status": "approved"})
        db.commit()
        return view(row)

    @app.post("/api/ndi/connectors/{connector_id}/reject")
    def reject(connector_id: uuid.UUID, body: Reason, user=Depends(current_user), db=Depends(db_session)):
        require_operator(user)
        row = record(db, connector_id)
        transition(db, row, "pending_review", status="rejected", decided_at=now(), decision_reason=body.reason)
        audit(db, user.id, "ndi_connector_reject", "ndi_connector", row.id, detail=body.reason, category="ops",
              tenant_id=row.enterprise_id, before={"status": "pending_review"}, after={"status": "rejected"})
        db.commit()
        return view(row)

    @app.get("/api/ndi/connectors/{connector_id}/certificate")
    def certificate(connector_id: uuid.UUID, enterprise_id: str,
                    user=Depends(current_user), db=Depends(db_session)):
        require_enterprise_scope(db, user, enterprise_id)
        row = record(db, connector_id, enterprise_id=enterprise_id)
        if row.status != "approved" or not row.certificate_pem or not row.certificate_expires_at:
            raise HTTPException(409, "连接器没有可下载的有效证书")
        at = now()
        if (at >= utc(row.certificate_expires_at)
                or row.issuer_fingerprint != issuer_at(at).fingerprint(hashes.SHA256()).hex()):
            raise HTTPException(409, "连接器证书已失效")
        return Response(row.certificate_pem, media_type="application/x-pem-file",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="{row.id}.pem"'})

    @app.post("/api/ndi/connectors/{connector_id}/emergency-block")
    def emergency_block(connector_id: uuid.UUID, body: Reason, user=Depends(current_user), db=Depends(db_session)):
        require_operator(user)
        row = record(db, connector_id)
        transition(db, row, "approved", status="blocked", revoked_at=now(), decision_reason=body.reason)
        audit(db, user.id, "ndi_connector_emergency_block", "ndi_connector", row.id, detail=body.reason,
              category="ops", tenant_id=row.enterprise_id, risk_level="high",
              before={"status": "approved"}, after={"status": "blocked"})
        ns["notify_business_event"](
            db, "接入连接器已紧急阻断", f"连接器“{row.name}”已阻断，请跟进后续处置。",
            "ndi_connector", row.id, event_key=f"ndi:connector-blocked:{row.id}",
            category="system", tenant_id=row.enterprise_id, enterprise_ids=(row.enterprise_id,),
            platform_roles=("super_admin", "delivery_monitor"), severity="urgent",
        )
        db.commit()
        return view(row)

    @app.post("/api/ndi/connectors/{connector_id}/heartbeat")
    def heartbeat(connector_id: uuid.UUID, body: Heartbeat, db=Depends(db_session)):
        row = db.get(Connector, str(connector_id))
        if not row or row.status != "approved" or not row.certificate_pem:
            raise HTTPException(403, "未获授权的连接器")
        at = now()
        if abs(int(at.timestamp() * 1000) - body.sent_at_ms) > 30000:
            raise HTTPException(401, "心跳时间超过允许偏差")
        issuer = issuer_at(at)
        if row.issuer_fingerprint != issuer.fingerprint(hashes.SHA256()).hex():
            raise HTTPException(403, "连接器证书签发方已变更")
        try:
            connector_pki.verify_heartbeat(issuer, row.certificate_pem, row.id,
                                           body.sent_at_ms, body.signature, at)
        except ValueError as exc:
            raise HTTPException(401, "连接器心跳认证失败") from exc
        changed = db.execute(update(Connector).where(
            Connector.id == row.id, Connector.status == "approved",
            (Connector.last_sent_at_ms.is_(None) | (Connector.last_sent_at_ms < body.sent_at_ms)),
        ).values(last_seen_at=at, last_sent_at_ms=body.sent_at_ms)).rowcount
        if changed != 1:
            raise HTTPException(409, "心跳已接收或连接器已阻断")
        db.commit()
        return {"received_at": at}

    @app.get("/api/ndi/connector-crl")
    def crl(user=Depends(current_user), db=Depends(db_session)):
        require_operator(user)
        at = now()
        issuer = issuer_at(at)
        fingerprint = issuer.fingerprint(hashes.SHA256()).hex()
        revoked = db.execute(select(Connector.certificate_serial, Connector.revoked_at).where(
            Connector.issuer_fingerprint == fingerprint, Connector.revoked_at.is_not(None),
        )).all()
        try:
            encoded = connector_pki.create_crl(issuer, [(int(serial, 16), utc(stamp)) for serial, stamp in revoked], at)
        except connector_pki.IssuerUnavailable as exc:
            raise HTTPException(503, "连接器签名密钥不可用") from exc
        return Response(encoded, media_type="application/pkix-crl", headers={"Cache-Control": "no-store"})

    return {"model": Connector}
