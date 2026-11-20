"""Standalone browser download service; run uvicorn with
app.connector_download_service:create_app --factory (from backend).

Required env: CONNECTOR_MARKET_NODE (HTTPS origin), CONNECTOR_UUID,
CONNECTOR_KEY_PATH (connector_client csr P-256 PEM), CONNECTOR_RESOURCE_MAP
(local JSON file). Optional CONNECTOR_TLS_CA. JSON is an object keyed by opaque
resource ID; each value has sha256 (lower hex), size (integer), filename and
source: {type: local, path: /absolute/file} or
{type: s3, bucket: private-bucket, key: private/key}. S3 uses local env
CONNECTOR_S3_ENDPOINT (host[:port]), CONNECTOR_S3_ACCESS_KEY,
CONNECTOR_S3_SECRET_KEY, optional CONNECTOR_S3_SESSION_TOKEN; TLS is required.
Never accept a path/key, source URL, or credentials from a browser or Market.

The static manifest must match the claim before opening a source. Streaming
hash/length verification detects source mutation, but cannot retract bytes already
sent. A receipt attests that the ASGI server accepted all expected bytes, not that
the browser persisted them. Disconnects/failures produce no receipt. Receipts
retry at most three times on transport errors, 429 and 5xx using the identical
signed body; Market must make receipts idempotent for a grant. No durable retry
queue: exhausted receipt delivery requires operational reconciliation at Market.
Browser POST retries perform a fresh claim; Market controls grant reuse.
"""

import base64
import hashlib
import json
import os
import re
import ssl
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, Form, HTTPException
from starlette.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from .connector_endpoint import EndpointChallenge, sign_challenge

CHUNK_SIZE = 64 * 1024


def signed_request(key, connector_uuid, operation, grant, digest="", size=0):
    sent_at_ms = time.time_ns() // 1_000_000
    grant_hash = hashlib.sha256(grant.encode("utf-8")).hexdigest()
    payload = (f"market-connector-download-v1\n{operation}\n{connector_uuid}\n"
               f"{grant_hash}\n{sent_at_ms}\n{digest}\n{size}\n").encode("ascii")
    body = {"grant": grant, "sent_at_ms": sent_at_ms,
            "signature": base64.b64encode(key.sign(payload, ec.ECDSA(hashes.SHA256()))).decode("ascii")}
    if operation == "receipt":
        body.update(sha256=digest, size=size)
    return body


def _metadata(value):
    if (not isinstance(value, dict) or not isinstance(value.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
            or type(value.get("size")) is not int or value["size"] < 0
            or not isinstance(value.get("filename"), str) or not value["filename"]
            or any(ord(c) < 32 or ord(c) == 127 for c in value["filename"])
            or "/" in value["filename"] or "\\" in value["filename"]):
        raise ValueError("Invalid download metadata")
    return {k: value[k] for k in ("sha256", "size", "filename")}


def create_app(*, market_node=None, connector_uuid=None, key_path=None,
               resource_map_path=None, test_transport=None, test_source_opener=None):
    """Explicit in-process transport/source hooks are for tests only; no HTTP bypass."""
    node = market_node or os.environ["CONNECTOR_MARKET_NODE"]
    parsed = urlsplit(node)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        raise ValueError("Market node must be an HTTPS origin")
    connector_id = str(uuid.UUID(str(connector_uuid or os.environ["CONNECTOR_UUID"])))
    key = serialization.load_pem_private_key(
        Path(key_path or os.environ["CONNECTOR_KEY_PATH"]).read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Connector requires a local P-256 private key")
    resources = json.loads(Path(resource_map_path or os.environ["CONNECTOR_RESOURCE_MAP"]).read_text())
    if not isinstance(resources, dict):
        raise ValueError("Resource map must be an object")
    for entry in resources.values():
        _metadata(entry)
        source = entry.get("source", {})
        if source.get("type") == "local":
            if not isinstance(source.get("path"), str) or not Path(source["path"]).is_absolute():
                raise ValueError("Local source must be an absolute path")
        elif source.get("type") == "s3":
            if not all(isinstance(source.get(k), str) and source[k] for k in ("bucket", "key")):
                raise ValueError("S3 source requires bucket and key")
        else:
            raise ValueError("Unsupported source type")
    s3 = None
    if any(e["source"]["type"] == "s3" for e in resources.values()) and test_source_opener is None:
        from minio import Minio
        s3 = Minio(os.environ["CONNECTOR_S3_ENDPOINT"],
                   access_key=os.environ["CONNECTOR_S3_ACCESS_KEY"],
                   secret_key=os.environ["CONNECTOR_S3_SECRET_KEY"],
                   session_token=os.getenv("CONNECTOR_S3_SESSION_TOKEN"), secure=True)
    client = httpx.Client(verify=ssl.create_default_context(cafile=os.getenv("CONNECTOR_TLS_CA")),
                          transport=test_transport, trust_env=False, timeout=10,
                          follow_redirects=False)

    @asynccontextmanager
    async def lifespan(app):
        yield
        client.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    base = f"{node.rstrip('/')}/api/ndi/connectors/{connector_id}/download-grants"

    def receipt(grant, digest, size):
        body = signed_request(key, connector_id, "receipt", grant, digest, size)
        for attempt in range(3):
            try:
                response = client.post(f"{base}/receipt", json=body)
                if 200 <= response.status_code < 300:
                    return
                if response.status_code != 429 and response.status_code < 500:
                    break
            except httpx.HTTPError:
                pass
            if attempt < 2:
                time.sleep(0.1 * (2 ** attempt))
        raise RuntimeError("Download receipt delivery failed") from None

    @app.post("/identity-challenge")
    def identity_challenge(body: EndpointChallenge):
        if str(body.connector_id) != connector_id:
            raise HTTPException(404, "Connector identity not found")
        return {"connector_id": connector_id, "signature": sign_challenge(key, body)}

    @app.post("/download")
    def download(grant: str = Form(...)):
        if not grant or len(grant) > 16384:
            raise HTTPException(400, "Invalid download grant")
        try:
            response = client.post(f"{base}/claim", json=signed_request(key, connector_id, "claim", grant))
            if response.status_code != 200:
                raise ValueError()
            claim = response.json()
            expected = _metadata(claim)
            entry = resources[claim["resource_id"]]
            if expected != _metadata(entry):
                raise ValueError()
        except Exception:
            raise HTTPException(502, "Download authorization unavailable") from None
        try:
            source = entry["source"]
            if test_source_opener is not None:
                stream = test_source_opener(source)
            elif source["type"] == "local":
                stream = open(source["path"], "rb")
            else:
                stream = s3.get_object(source["bucket"], source["key"])
        except Exception:
            raise HTTPException(502, "Download source unavailable") from None

        source_closed = False

        def close_source():
            nonlocal source_closed
            if source_closed:
                return
            source_closed = True
            try:
                stream.close()
            except Exception:
                pass
            finally:
                if hasattr(stream, "release_conn"):
                    try:
                        stream.release_conn()
                    except Exception:
                        pass

        class DownloadResponse(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    await self.body_iterator.aclose()
                    close_source()

        async def chunks():
            digest = hashlib.sha256()
            length = 0
            try:
                while True:
                    data = await run_in_threadpool(stream.read, CHUNK_SIZE)
                    if not data:
                        break
                    length += len(data)
                    if length > expected["size"]:
                        raise ValueError()
                    digest.update(data)
                    yield data
                if length != expected["size"] or digest.hexdigest() != expected["sha256"]:
                    raise ValueError()
                await run_in_threadpool(receipt, grant, digest.hexdigest(), length)
            except Exception:
                raise RuntimeError("Download stream failed") from None
            finally:
                close_source()

        return DownloadResponse(chunks(), media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(expected["filename"], safe=""),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })

    return app
