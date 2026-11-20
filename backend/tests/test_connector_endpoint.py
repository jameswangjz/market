"""Focused registration endpoint safety and identity challenge tests."""

import ipaddress
import json
import uuid

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from app import connector_endpoint as endpoint
from app.connector_pki import verify_key_signature


@pytest.mark.parametrize("url", ["http://provider.example", "https://user@provider.example",
    "https://provider.example?key=ignored", "https://provider.example#fragment",
    "https://provider.example\\forbidden"])
def test_registration_accepts_only_plain_https_endpoint(url):
    with pytest.raises(ValueError):
        endpoint.normalize_https_url(url)


def test_probe_preserves_tls_name_and_pins_checked_address(monkeypatch):
    monkeypatch.setattr(endpoint, "resolved_addresses", lambda *_: [ipaddress.ip_address("93.184.216.34")])
    key = ec.generate_private_key(ec.SECP256R1())
    challenge = endpoint.EndpointChallenge(connector_id=uuid.uuid4(), nonce="a" * 64)

    def respond(request):
        assert request.url.host == "93.184.216.34"
        assert request.url.path == "/connector/identity-challenge"
        assert request.headers["host"] == "provider.example:8443"
        assert request.extensions["sni_hostname"] == "provider.example"
        actual = endpoint.EndpointChallenge.model_validate_json(request.content)
        result = {"connector_id": str(actual.connector_id), "signature": endpoint.sign_challenge(key, actual)}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(result).encode()))

    signature = endpoint.request_proof("https://provider.example:8443/connector", challenge,
                                       transport=httpx.MockTransport(respond))
    verify_key_signature(key.public_key(), endpoint.challenge_payload(challenge), signature)


def test_probe_blocks_private_addresses_unless_authority_is_explicitly_listed(monkeypatch):
    monkeypatch.setattr(endpoint, "resolved_addresses", lambda *_: [ipaddress.ip_address("192.168.10.10")])
    monkeypatch.delenv("MARKET_NDI_CONNECTOR_PRIVATE_ENDPOINTS", raising=False)
    challenge = endpoint.EndpointChallenge(connector_id=uuid.uuid4(), nonce="a" * 64)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://irrelevant.example"})

    transport = httpx.MockTransport(respond)
    with pytest.raises(endpoint.EndpointVerificationError, match="允许清单"):
        endpoint.request_proof("https://provider.example:8443", challenge, transport=transport)
    assert calls == []
    monkeypatch.setenv("MARKET_NDI_CONNECTOR_PRIVATE_ENDPOINTS", "provider.example:8443")
    with pytest.raises(endpoint.EndpointVerificationError, match="直接返回"):
        endpoint.request_proof("https://provider.example:8443", challenge, transport=transport)
    assert len(calls) == 1
    assert not endpoint.permitted_address(ipaddress.ip_address("169.254.169.254"), True)
    assert not endpoint.permitted_address(ipaddress.ip_address("::ffff:127.0.0.1"), True)


def test_approval_challenge_cannot_be_reused_for_other_connector_or_key(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    wrong = ec.generate_private_key(ec.SECP256R1())
    connector_id = str(uuid.uuid4())
    monkeypatch.setattr(endpoint, "request_proof",
                        lambda _, challenge: endpoint.sign_challenge(wrong, challenge))
    with pytest.raises(endpoint.EndpointVerificationError, match="CSR"):
        endpoint.verify_endpoint("https://provider.example", connector_id, key.public_key())
    monkeypatch.setattr(endpoint, "request_proof", lambda _, challenge: endpoint.sign_challenge(
        key, challenge.model_copy(update={"nonce": "b" * 64})))
    with pytest.raises(endpoint.EndpointVerificationError, match="CSR"):
        endpoint.verify_endpoint("https://provider.example", connector_id, key.public_key())
