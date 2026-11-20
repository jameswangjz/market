"""Real Market routes and connector data transfer over an isolated database."""

import hashlib
import json
import os
from datetime import timedelta
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import httpx
from fastapi.testclient import TestClient

import test_ndi_connector


class ConnectorDeliveryHTTPTests(test_ndi_connector.ConnectorHTTPTests):
    password = "Connector-fixture-demo"
    contents = bytes(range(256)) * 455

    def setUp(self):
        super().setUp()
        cert, key = self.ca_cert_file.parent / "contract.pem", self.ca_cert_file.parent / "contract.key"
        signing_key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Pilot contract seal")])
        seal = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(signing_key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(self.clock - timedelta(days=1)).not_valid_after(self.clock + timedelta(days=10))
                .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False),
                               critical=True)
                .sign(signing_key, hashes.SHA256()))
        cert.write_bytes(seal.public_bytes(serialization.Encoding.PEM))
        key.write_bytes(signing_key.private_bytes(serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.enterContext(patch.dict(os.environ, {
            "MARKET_NDI_CONTRACT_CERT_FILE": str(cert),
            "MARKET_NDI_CONTRACT_KEY_FILE": str(key),
        }))
        with self.m.SessionLocal() as db:
            db.get(self.m.Enterprise, "buyer_tenant").verification_status = "verified"
            db.get(self.m.Product, "product").status = "draft"
            db.delete(db.get(self.m.FileObject, "product_data"))
            for user in ("buyer", "provider"):
                db.get(self.m.User, user).password_hash = self.m.hash_password(self.password)
            db.commit()
        # Import inside the isolated app's package.
        from app.connector_download_service import create_app, signed_request
        self.create_connector_app = create_app
        self.signed_request = signed_request
        self.sha256 = hashlib.sha256(self.contents).hexdigest()

    def connector_product(self):
        path = self.enroll()
        self.request("POST", path + "/approve", "platform")
        self.assertEqual(self.client.post(path + "/heartbeat", json=self.heartbeat_body(path)).status_code, 200)
        self.binding = dict(product_version_id="version", resource_id="local-dataset-v1",
                            sha256=self.sha256, size=len(self.contents), filename="样本.bin",
                            download_url="https://connector.example.invalid/download", browser_allowed=True)
        self.request("PUT", path + "/resources", "outsider", 403, json=self.binding)
        self.request("PUT", path + "/resources", "provider", 422,
                     json=dict(self.binding, download_url="http://connector.example.invalid/download"))
        self.request("PUT", path + "/resources", "provider", json=self.binding)
        items = self.request("GET", "/api/products/product/connector-resources", "provider")["items"]
        self.assertEqual(items[0]["sha256"], self.sha256)
        self.request("POST", "/api/products/product/submit", "provider")
        self.request("POST", "/api/products/product/review", "platform", json={"decision": "approve"})
        self.request("POST", "/api/products/product/review", "quality", json={"decision": "approve"})
        self.request("POST", "/api/products/product/security-review", "platform", json={"decision": "approve"})
        self.request("POST", "/api/products/product/review", "ops", json={"decision": "approve"})
        return path

    def create_connector_order(self):
        created = self.request("POST", "/api/orders", "buyer", json={
            "product_id": "product", "product_version_id": "version", "buyer_enterprise_id": "buyer_tenant",
        })
        self.assertEqual(created["delivery_method"], "connector_download")
        return "/api/orders/" + created["id"]

    def sign(self, order, actor, expected=200, sha=None, password=None):
        details = self.request("GET", order + "/connector-delivery", actor)
        return self.request("POST", order + "/connector-contract/sign", actor, expected,
                            json={"contract_sha256": sha or details["contract"]["sha256"],
                                  "password": self.password if password is None else password})

    def test_signed_contract_confirmed_payment_and_real_connector_stream(self):
        connector = self.connector_product()
        order = self.create_connector_order()
        self.request("GET", order + "/connector-delivery", "outsider", 404)
        self.sign(order, "buyer", 409, sha="0" * 64)
        self.sign(order, "buyer", 403, password="bad password")
        result = self.sign(order, "buyer")
        self.assertTrue(result["contract"]["buyer_signed"])
        self.assertFalse(result["contract"]["effective"])
        self.request("POST", order + "/transition", "platform", json={"action": "confirm_payment"})
        self.request("POST", order + "/connector-delivery/grant", "buyer", 409)
        result = self.sign(order, "provider")
        self.assertTrue(result["contract"]["effective"])
        self.assertEqual(result["status"], "awaiting_transfer")
        self.request("POST", order + "/connector-delivery/grant", "provider", 403)
        self.request("POST", order + "/connector-delivery/confirm", "buyer", 409, json={"receipt_id": "0" * 64})
        with self.m.SessionLocal() as db:
            task = db.scalar(self.select(self.m.DeliveryTask).where(self.m.DeliveryTask.order_id == order.rsplit("/", 1)[1]))
            task_id = task.id
        self.request("POST", f"/api/delivery-tasks/{task_id}/process", "platform", 409, json={"success": True})
        issued = self.request("POST", order + "/connector-delivery/grant", "buyer")
        token = issued["grant"]
        connector_id = connector.rsplit("/", 1)[1]
        invalid = self.client.post(connector + "/download-grants/claim", json=self.signed_request(
            ec.generate_private_key(ec.SECP256R1()), connector_id, "claim", token))
        self.assertEqual(invalid.status_code, 401)
        raw_path = self.ca_cert_file.parent / "source.bin"
        raw_path.write_bytes(self.contents)
        key_path = raw_path.with_suffix(".key")
        key_path.write_bytes(self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
        map_path = raw_path.with_suffix(".json")
        map_path.write_text(json.dumps({self.binding["resource_id"]: {
            "filename": self.binding["filename"], "sha256": self.sha256, "size": len(self.contents),
            "source": {"type": "local", "path": str(raw_path)},
        }}))

        def market(request):
            call = self.client.post(request.url.path, json=json.loads(request.content))
            return httpx.Response(call.status_code, json=call.json())

        provider = self.create_connector_app(market_node="https://market.example.invalid", connector_uuid=connector_id,
                            key_path=key_path, resource_map_path=map_path, test_transport=httpx.MockTransport(market))
        with TestClient(provider) as client:
            response = client.post("/download", data={"grant": token})
            self.assertEqual(response.content, self.contents)
        self.assertEqual(self.request("GET", order + "/connector-delivery", "buyer")["status"], "awaiting_receipt")
        valid_receipt = self.signed_request(self.key, connector_id, "receipt", token, self.sha256, len(self.contents))
        repeat_receipt = self.client.post(connector + "/download-grants/receipt", json=valid_receipt)
        self.assertEqual(repeat_receipt.status_code, 200, repeat_receipt.text)
        payload = repeat_receipt.json()
        self.request("POST", order + "/connector-delivery/confirm", "provider", 403, json=payload)
        self.request("POST", order + "/connector-delivery/confirm", "buyer", json=payload)
        self.request("POST", order + "/connector-delivery/confirm", "buyer", json=payload)
        final = self.request("GET", order, "buyer")["order"]
        self.assertEqual((final["main_status"], final["delivery_status"]), ("completed", "accepted"))
        self.request("POST", order + "/connector-delivery/grant", "buyer", 409)

    def test_expired_or_revoked_connector_cannot_claim_issued_grant(self):
        connector = self.connector_product()
        order = self.create_connector_order()
        self.sign(order, "provider")
        self.sign(order, "buyer")
        self.request("POST", order + "/connector-delivery/grant", "buyer", 409)
        self.request("POST", order + "/transition", "platform", json={"action": "confirm_payment"})
        issued = self.request("POST", order + "/connector-delivery/grant", "buyer")
        connector_id = connector.rsplit("/", 1)[1]
        self.request("POST", connector + "/emergency-block", "ops", json={"reason": "fixture"})
        claim = self.client.post(connector + "/download-grants/claim", json=self.signed_request(
            self.key, connector_id, "claim", issued["grant"]))
        self.assertEqual(claim.status_code, 403, claim.text)
        self.request("POST", order + "/connector-delivery/grant", "buyer", 409)
        self.request("POST", "/api/orders", "buyer", 409, json={
            "product_id": "product", "product_version_id": "version", "buyer_enterprise_id": "buyer_tenant",
        })
