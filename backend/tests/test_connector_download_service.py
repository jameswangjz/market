import base64
import hashlib
import io
import json
import uuid

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.connector_download_service import CHUNK_SIZE, create_app


@pytest.fixture
def setup_service(tmp_path):
    data = b"download data" * 15000
    key = ec.generate_private_key(ec.SECP256R1())
    key_path = tmp_path / "key.pem"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    path = tmp_path / "data"
    path.write_bytes(data)
    manifest = {"resource-1": {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                               "filename": "report 中文.bin", "source": {"type": "local", "path": str(path)}}}
    mapping = tmp_path / "resources.json"
    mapping.write_text(json.dumps(manifest))
    connector = str(uuid.uuid4())
    calls = []
    claim = {"resource_id": "resource-1", **{k: manifest["resource-1"][k]
                                             for k in ("sha256", "size", "filename")}}
    statuses = []

    def market(request):
        body = json.loads(request.content)
        operation = request.url.path.rsplit("/", 1)[-1]
        assert request.url.path == f"/api/ndi/connectors/{connector}/download-grants/{operation}"
        payload = (f"market-connector-download-v1\n{operation}\n{connector}\n"
                   f"{hashlib.sha256(body['grant'].encode()).hexdigest()}\n{body['sent_at_ms']}\n"
                   f"{body.get('sha256', '')}\n{body.get('size', 0)}\n").encode("ascii")
        key.public_key().verify(base64.b64decode(body["signature"]), payload, ec.ECDSA(hashes.SHA256()))
        calls.append((operation, body))
        if operation == "claim":
            return httpx.Response(200, json=claim)
        return httpx.Response(statuses.pop(0) if statuses else 200)

    options = dict(market_node="https://market.test", connector_uuid=connector,
                   key_path=key_path, resource_map_path=mapping,
                   test_transport=httpx.MockTransport(market))
    return data, path, claim, calls, statuses, options


def test_local_stream_signature_and_receipt(setup_service):
    data, _, _, calls, _, options = setup_service
    with TestClient(create_app(**options)) as client:
        response = client.post("/download", data={"grant": "secret-授权"})
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["cache-control"] == "no-store"
    assert "filename*=UTF-8''report%20" in response.headers["content-disposition"]
    assert [op for op, _ in calls] == ["claim", "receipt"]
    assert calls[-1][1]["size"] == len(data)
    assert calls[-1][1]["sha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("field,value", [("size", 1), ("sha256", "0" * 64),
                                          ("filename", "other"), ("resource_id", "/etc/passwd")])
def test_claim_must_match_local_manifest(setup_service, field, value):
    _, _, claim, calls, _, options = setup_service
    claim[field] = value
    with TestClient(create_app(**options)) as client:
        response = client.post("/download", data={"grant": "secret"})
    assert response.status_code == 502
    assert "secret" not in response.text
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["short", "long", "corrupt"])
def test_changed_source_never_receipted(setup_service, change):
    data, path, _, calls, _, options = setup_service
    path.write_bytes({"short": data[:-1], "long": data + b"x", "corrupt": b"x" * len(data)}[change])
    with TestClient(create_app(**options)) as client:
        with pytest.raises(BaseExceptionGroup) as error:
            client.post("/download", data={"grant": "secret"})
        assert "Download stream failed" in str(error.value.exceptions[0])
    assert [op for op, _ in calls] == ["claim"]


def test_receipt_retries_identical_signed_body(setup_service):
    _, _, _, calls, statuses, options = setup_service
    statuses.extend([503, 429, 200])
    with TestClient(create_app(**options)) as client:
        assert client.post("/download", data={"grant": "secret"}).status_code == 200
    receipts = [body for op, body in calls if op == "receipt"]
    assert len(receipts) == 3
    assert receipts[0] == receipts[1] == receipts[2]


def test_receipt_retry_is_finite(setup_service):
    _, _, _, calls, statuses, options = setup_service
    statuses.extend([503] * 5)
    with TestClient(create_app(**options)) as client:
        with pytest.raises(BaseExceptionGroup) as error:
            client.post("/download", data={"grant": "secret"})
        assert "Download stream failed" in str(error.value.exceptions[0])
    assert len([op for op, _ in calls if op == "receipt"]) == 3


def test_s3_mapping_chunked_read_cleanup_and_receipt_order(setup_service):
    data, _, _, calls, _, options = setup_service
    mapping = options["resource_map_path"]
    manifest = json.loads(mapping.read_text())
    source = {"type": "s3", "bucket": "private", "key": "private/object"}
    manifest["resource-1"]["source"] = source
    mapping.write_text(json.dumps(manifest))

    class Object(io.BytesIO):
        released = False
        def read(self, size=-1):
            assert size == CHUNK_SIZE
            assert all(op != "receipt" for op, _ in calls)
            return super().read(size)
        def release_conn(self):
            self.released = True

    stream = Object(data)
    def open_source(actual):
        assert actual == source
        return stream
    with TestClient(create_app(**options, test_source_opener=open_source)) as client:
        assert client.post("/download", data={"grant": "secret"}).content == data
    assert stream.closed and stream.released


def test_https_required(setup_service):
    *_, options = setup_service
    options["market_node"] = "http://market.test"
    with pytest.raises(ValueError, match="HTTPS"):
        create_app(**options)


def test_claim_exception_is_sanitized(setup_service):
    *_, options = setup_service
    def fail(request):
        raise httpx.ConnectError("contains secret token", request=request)
    options["test_transport"] = httpx.MockTransport(fail)
    with TestClient(create_app(**options)) as client:
        response = client.post("/download", data={"grant": "secret"})
    assert response.status_code == 502
    assert "secret" not in response.text


def test_disconnect_closes_source_without_receipt(setup_service):
    import asyncio
    from urllib.parse import urlencode

    data, _, _, calls, _, options = setup_service
    stream = io.BytesIO(data)
    app = create_app(**options, test_source_opener=lambda source: stream)
    body = urlencode({"grant": "secret"}).encode()

    async def run():
        delivered = False
        disconnect = asyncio.Event()
        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}
        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                disconnect.set()
                await asyncio.sleep(0)
        await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                   "method": "POST", "scheme": "https", "path": "/download", "query_string": b"",
                   "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
                   "server": ("test", 443), "client": ("test", 1234), "root_path": ""}, receive, send)
    asyncio.run(run())
    assert stream.closed
    assert [op for op, _ in calls] == ["claim"]


def test_missing_source_is_sanitized(setup_service):
    _, path, _, calls, _, options = setup_service
    path.unlink()
    with TestClient(create_app(**options)) as client:
        response = client.post("/download", data={"grant": "secret"})
    assert response.status_code == 502
    assert str(path) not in response.text
    assert len(calls) == 1


def test_receipt_transport_retry(setup_service):
    _, _, _, calls, _, options = setup_service
    original = options["test_transport"].handler
    attempts = []
    def market(request):
        if request.url.path.endswith("/receipt"):
            attempts.append(json.loads(request.content))
            if len(attempts) == 1:
                raise httpx.ReadTimeout("secret", request=request)
        return original(request)
    options["test_transport"] = httpx.MockTransport(market)
    with TestClient(create_app(**options)) as client:
        assert client.post("/download", data={"grant": "secret"}).status_code == 200
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]


def test_empty_source_receipt(setup_service):
    _, path, claim, calls, _, options = setup_service
    path.write_bytes(b"")
    claim.update(size=0, sha256=hashlib.sha256(b"").hexdigest())
    mapping = options["resource_map_path"]
    manifest = json.loads(mapping.read_text())
    manifest["resource-1"].update(size=claim["size"], sha256=claim["sha256"])
    mapping.write_text(json.dumps(manifest))
    with TestClient(create_app(**options)) as client:
        assert client.post("/download", data={"grant": "secret"}).content == b""
    assert calls[-1][0] == "receipt"
    assert calls[-1][1]["size"] == 0


def test_connector_signs_only_its_own_identity_challenge(setup_service):
    from app.connector_endpoint import EndpointChallenge, challenge_payload
    from app.connector_pki import verify_key_signature

    *_, options = setup_service
    challenge = EndpointChallenge(connector_id=options["connector_uuid"], nonce="5" * 64)
    body = challenge.model_dump(mode="json")
    key = serialization.load_pem_private_key(options["key_path"].read_bytes(), password=None)
    with TestClient(create_app(**options)) as client:
        response = client.post("/identity-challenge", json=body)
        assert response.status_code == 200
        assert response.json()["connector_id"] == body["connector_id"]
        verify_key_signature(key.public_key(), challenge_payload(challenge), response.json()["signature"])
        assert client.post("/identity-challenge", json=body | {"connector_id": str(uuid.uuid4())}).status_code == 404
        assert client.post("/identity-challenge", json=body | {"nonce": "other"}).status_code == 422
