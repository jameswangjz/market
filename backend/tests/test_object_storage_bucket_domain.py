"""Exercise the real MinIO SDK over HTTPS with a virtual-hosted S3 bucket."""

from datetime import datetime, timedelta, timezone
import http.server
import socket
import ssl
import threading
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from minio import Minio
import pytest

from app import object_storage


@pytest.mark.filterwarnings("ignore:Unverified HTTPS request")
@pytest.mark.parametrize("legacy", [False, True])
def test_external_bucket_domain_wire_requests(tmp_path, monkeypatch, legacy):
    requests = []
    objects = {}
    expected_host = "gzlsjj.s3.internal"

    class Handler(http.server.BaseHTTPRequestHandler):
        def record(self):
            assert self.headers["Host"].split(":")[0] == expected_host
            auth = self.headers["Authorization"] or ""
            assert auth.startswith("AWS4-HMAC-SHA256 ")
            assert "/default/s3/aws4_request" in auth
            path = urlsplit(self.path).path
            requests.append((self.command, path))
            assert not path.startswith("/gzlsjj")
            return path

        def reply(self, status, body=b"", declared_length=None):
            self.send_response(status)
            self.send_header("ETag", '"test-etag"')
            self.send_header("Last-Modified", "Tue, 01 Dec 2026 07:41:05 GMT")
            self.send_header("Content-Length", str(len(body) if declared_length is None else declared_length))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_HEAD(self):
            path = self.record()
            self.reply(200, declared_length=len(objects[path]) if path != "/" else 0)

        def do_PUT(self):
            path = self.record()
            assert path != "/"
            objects[path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.reply(200)

        def do_GET(self):
            path = self.record()
            assert self.headers["Range"] == "bytes=1-3"
            self.reply(206, objects[path][1:4])

        def do_DELETE(self):
            path = self.record()
            del objects[path]
            self.reply(204)

        def log_message(self, *args):
            pass

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mismatch but expected for site test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1)).not_valid_after(now + timedelta(hours=1))
            .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(cert_path), str(key_path))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    getaddrinfo = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        assert host == expected_host
        return getaddrinfo("127.0.0.1", *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    try:
        cfg = object_storage._validate(object_storage.Settings(
            provider="h3c",
            endpoint=f"{expected_host if legacy else 's3.internal'}:{server.server_port}",
            secure=True, addressing_style="bucket_domain" if legacy else "virtual", verify_tls=False,
            region="default", bucket="gzlsjj",
        ))
        storage = object_storage._connect(cfg, ("test-ak", "test-sk"), {"Minio": Minio}, timeout=3)
        object_storage._probe(storage)
        assert not storage.allow_bucket_creation
        assert [method for method, _ in requests] == ["HEAD", "PUT", "HEAD", "GET", "DELETE"]
        assert requests[0][1] == "/"
        assert not objects
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
