"""Verify connector enrollment and revocation through Market's real HTTP routes."""

import base64
import importlib
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID

import test_message_business_events as fixture


class ConnectorHTTPTests(unittest.TestCase):
    setUpClass = classmethod(fixture.BusinessRoutesHTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixture.BusinessRoutesHTTPTests.tearDownClass.__func__)
    request = fixture.BusinessRoutesHTTPTests.request
    recipients = fixture.BusinessRoutesHTTPTests.recipients

    def setUp(self):
        fixture.BusinessRoutesHTTPTests.setUp(self)
        self.addCleanup(fixture.BusinessRoutesHTTPTests.tearDown, self)
        with self.m.SessionLocal() as db:
            for enterprise_id in ("provider_tenant", "other_tenant"):
                db.get(self.m.Enterprise, enterprise_id).verification_status = "verified"
            db.commit()
        self.clock = self.m.now().replace(microsecond=0)
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ca_cert_file = directory / "issuer.pem"
        self.ca_key_file = directory / "issuer.key"
        self.ca = self.write_ca(ec.generate_private_key(ec.SECP256R1()))
        self.enterContext(patch.dict(os.environ, {
            "MARKET_CONNECTOR_CA_CERT_FILE": str(self.ca_cert_file),
            "MARKET_CONNECTOR_CA_KEY_FILE": str(self.ca_key_file),
        }))
        self.key = ec.generate_private_key(ec.SECP256R1())
        csr = self.csr(self.key)
        self.body = dict(enterprise_id="provider_tenant", name="试验连接器", csr_pem=csr,
                         heartbeat_interval_seconds=5, missed_heartbeat_limit=3,
                         prior_registration_cleared=True, api_url="https://provider.example.test/connector",
                         network_join_type=3)
        self.endpoint_module = importlib.import_module(f"{self.m.__package__}.connector_endpoint")
        self.verify_endpoint = self.enterContext(patch.object(self.endpoint_module, "verify_endpoint"))

    def write_ca(self, key):
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Isolated test CA")])
        ca = (x509.CertificateBuilder()
              .subject_name(subject).issuer_name(subject).public_key(key.public_key())
              .serial_number(x509.random_serial_number())
              .not_valid_before(self.clock - timedelta(days=1))
              .not_valid_after(self.clock + timedelta(days=120))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                             critical=True)
              .sign(key, hashes.SHA256()))
        self.ca_cert_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        self.ca_key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                       serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
        return ca

    @staticmethod
    def csr(key):
        return (x509.CertificateSigningRequestBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ignored CSR subject")]))
                .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode("ascii"))

    def enroll(self):
        result = self.request("POST", "/api/ndi/connectors", "provider", 201, json=self.body)
        self.assertEqual(result["status"], "pending_review")
        self.assertFalse(result["online"])
        self.assertNotIn("csr_pem", result)
        return "/api/ndi/connectors/" + result["id"]

    def heartbeat_body(self, path, *, key=None, ms_offset=0):
        sent_at = int(self.m.now().timestamp() * 1000) + ms_offset
        message = f"market-connector-heartbeat-v1\n{path.rsplit('/', 1)[1]}\n{sent_at}\n".encode()
        signature = (key or self.key).sign(message, ec.ECDSA(hashes.SHA256()))
        return {"sent_at_ms": sent_at, "signature": base64.b64encode(signature).decode()}

    def test_enrollment_permissions_validation_and_approval_without_ca(self):
        self.request("POST", "/api/ndi/connectors", "outsider", 403, json=self.body)
        self.request("POST", "/api/ndi/connectors", "platform", 403, json=self.body)
        self.request("POST", "/api/ndi/connectors", "provider", 409,
                     json=dict(self.body, prior_registration_cleared=False))
        self.request("POST", "/api/ndi/connectors", "provider", 422, json=dict(self.body, csr_pem="invalid"))
        self.request("POST", "/api/ndi/connectors", "provider", 422,
                     json=dict(self.body, heartbeat_interval_seconds=4))
        path = self.enroll()
        self.assertEqual(self.recipients(target_id=path.rsplit("/", 1)[-1]), {"platform", "ops"})
        self.request("POST", "/api/ndi/connectors", "provider", 409, json=self.body)
        self.request("POST", path + "/approve", "provider", 403)
        self.ca_key_file.unlink()
        self.request("POST", path + "/approve", "platform", 503)
        self.assertEqual(self.request("GET", "/api/ndi/connectors", "ops")["items"][0]["status"], "pending_review")
        self.request("POST", path + "/reject", "ops", 422, json={"reason": " "})
        result = self.request("POST", path + "/reject", "ops", json={"reason": "原注册地待人工确认"})
        self.assertEqual(result["status"], "rejected")
        self.request("POST", path + "/approve", "ops", 409)

    def test_network_fields_and_proof_approval(self):
        path = "/api/ndi/connectors"
        for field in ("api_url", "network_join_type"):
            bad = {key: value for key, value in self.body.items() if key != field}
            self.request("POST", path, "provider", 422, json=bad)
        for bad in ({"api_url": "http://provider.example.test"},
                    {"api_url": "https://secret@provider.example.test"},
                    {"server_url": "http://provider.example.test"}, {"network_join_type": 6}):
            self.request("POST", path, "provider", 422, json=self.body | bad)
        self.body["server_url"] = "https://provider.example.test/portal"
        item = self.request("POST", path, "provider", 201, json=self.body)
        connector = path + "/" + item["id"]
        self.assertEqual(item["api_url"], self.body["api_url"])
        self.assertEqual(item["server_url"], self.body["server_url"])
        self.assertEqual(item["network_join_type"], 3)
        self.assertIsNone(item["network_verified_at"])
        self.request("POST", connector + "/verify-network", "provider", 403)
        self.verify_endpoint.side_effect = self.endpoint_module.EndpointVerificationError("证书身份验证失败")
        self.request("POST", connector + "/approve", "ops", 409)
        self.assertEqual(self.request("GET", path, "ops")["items"][0]["status"], "pending_review")
        self.verify_endpoint.side_effect = None
        checked = self.request("POST", connector + "/verify-network", "platform")
        self.assertIsNotNone(checked["network_verified_at"])
        self.assertEqual(checked["status"], "pending_review")
        updated = self.request("PUT", connector + "/network?enterprise_id=provider_tenant", "provider",
                               json={"api_url": "https://provider.example.test/alternate", "network_join_type": 5})
        self.assertEqual(updated["network_join_type"], 5)
        self.assertIsNone(updated["network_verified_at"])
        self.assertIsNone(updated["server_url"])
        approved = self.request("POST", connector + "/approve", "ops")
        self.assertIsNotNone(approved["network_verified_at"])
        self.assertEqual(self.verify_endpoint.call_args.args[0], updated["api_url"])
        self.request("PUT", connector + "/network?enterprise_id=provider_tenant", "provider", 409,
                     json={"api_url": "https://provider.example.test", "network_join_type": 1})

    def test_already_approved_connector_keeps_heartbeat_when_metadata_missing(self):
        path = self.enroll()
        self.request("POST", path + "/approve", "ops")
        connector_id = path.rsplit("/", 1)[1]
        with self.m.SessionLocal() as db:
            db.get(self.m.ndi_connector["model"], connector_id).network = None
            db.commit()
        self.assertEqual(self.client.post(path + "/heartbeat", json=self.heartbeat_body(path)).status_code, 200)
        original = self.request("GET", "/api/ndi/connectors", "ops")["items"][0]
        self.assertTrue(original["online"])
        self.assertIsNone(original["api_url"])
        args = {"api_url": "https://provider.example.test/once", "network_join_type": 2}
        self.request("PUT", path + "/network?enterprise_id=provider_tenant", "outsider", 403, json=args)
        updated = self.request("PUT", path + "/network?enterprise_id=provider_tenant", "provider", json=args)
        self.assertTrue(updated["online"])
        self.assertIsNone(updated["network_verified_at"])
        checked = self.request("POST", path + "/verify-network", "ops")
        self.assertEqual(checked["status"], "approved")
        self.assertIsNotNone(checked["network_verified_at"])

    def test_approval_heartbeat_replay_timeout_and_emergency_crl(self):
        path = self.enroll()
        self.request("POST", path + "/approve", "ops")
        self.request("POST", path + "/approve", "platform", 409)
        cert_url = path + "/certificate"
        self.request("GET", cert_url + "?enterprise_id=other_tenant", "outsider", 404)
        self.request("GET", "/api/ndi/connectors?enterprise_id=provider_tenant", "outsider", 403)
        self.assertEqual(self.request("GET", "/api/ndi/connectors?enterprise_id=other_tenant", "outsider")["items"], [])
        response = self.client.get(cert_url + "?enterprise_id=provider_tenant",
                                   headers={"Authorization": "Bearer " + self.tokens["provider"]})
        self.assertEqual(response.status_code, 200, response.text)
        cert = x509.load_pem_x509_certificate(response.content)
        cert.verify_directly_issued_by(self.ca)
        self.assertEqual(cert.public_key(), self.key.public_key())

        api = path + "/heartbeat"
        for payload in (self.heartbeat_body(path, key=ec.generate_private_key(ec.SECP256R1())),
                        self.heartbeat_body(path, ms_offset=-31000)):
            self.assertEqual(self.client.post(api, json=payload).status_code, 401)
        payload = self.heartbeat_body(path)
        self.assertEqual(self.client.post(api, json=payload).status_code, 200)
        self.assertEqual(self.client.post(api, json=payload).status_code, 409)
        self.assertTrue(self.request("GET", "/api/ndi/connectors", "ops")["items"][0]["online"])

        with self.m.SessionLocal() as db:
            db.get(self.m.ndi_connector["model"], path.rsplit("/", 1)[-1]).last_seen_at = self.clock - timedelta(seconds=16)
            db.commit()
        self.assertFalse(self.request("GET", "/api/ndi/connectors", "ops")["items"][0]["online"])
        self.request("POST", path + "/emergency-block", "provider", 403, json={"reason": "密钥泄露"})
        self.request("POST", path + "/emergency-block", "platform", json={"reason": "密钥泄露"})
        self.assertEqual(self.client.post(api, json=self.heartbeat_body(path)).status_code, 403)
        self.request("GET", cert_url + "?enterprise_id=provider_tenant", "provider", 409)
        self.request("GET", "/api/ndi/connector-crl", "provider", 403)
        response = self.client.get("/api/ndi/connector-crl",
                                   headers={"Authorization": "Bearer " + self.tokens["platform"]})
        self.assertEqual(response.status_code, 200, response.text)
        crl = x509.load_der_x509_crl(response.content)
        self.assertTrue(crl.is_signature_valid(self.ca.public_key()))
        self.assertIsNotNone(crl.get_revoked_certificate_by_serial_number(cert.serial_number))
        with self.m.SessionLocal() as db:
            actions = db.scalars(self.select(self.m.AuditLog.action).where(
                self.m.AuditLog.target_type == "ndi_connector")).all()
            self.assertCountEqual(actions, ["ndi_connector_enroll", "ndi_connector_approve",
                                             "ndi_connector_emergency_block"])

    def test_rsa_connector_certificate_and_signed_heartbeat(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.body["csr_pem"] = self.csr(key)
        path = self.enroll()
        self.request("POST", path + "/approve", "platform")
        sent_at = int(self.m.now().timestamp() * 1000)
        message = f"market-connector-heartbeat-v1\n{path.rsplit('/', 1)[1]}\n{sent_at}\n".encode()
        signature = key.sign(message, padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()), salt_length=32,
        ), hashes.SHA256())
        result = self.client.post(path + "/heartbeat", json={
            "sent_at_ms": sent_at, "signature": base64.b64encode(signature).decode(),
        })
        self.assertEqual(result.status_code, 200, result.text)

    def test_changed_issuer_invalidates_existing_certificate(self):
        path = self.enroll()
        self.request("POST", path + "/approve", "platform")
        self.write_ca(ec.generate_private_key(ec.SECP256R1()))
        self.assertEqual(self.client.post(path + "/heartbeat", json=self.heartbeat_body(path)).status_code, 403)


if __name__ == "__main__":
    unittest.main()
