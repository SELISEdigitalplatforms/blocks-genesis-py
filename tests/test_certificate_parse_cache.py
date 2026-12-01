"""A certificate is parsed once per process, not once per request."""
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from starlette.datastructures import URL

from blocks_genesis._auth import auth

PASSWORD = "s3cret"
ISSUER = "blocks"
AUDIENCE = "app"


@pytest.fixture(scope="module")
def signer():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tenant")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    pfx = pkcs12.serialize_key_and_certificates(
        b"tenant", key, cert, None, serialization.BestAvailableEncryption(PASSWORD.encode())
    )
    return SimpleNamespace(key=key, pfx=pfx)


def _token(key):
    now = datetime.datetime.now(datetime.timezone.utc)
    claims = {
        "sub": "u1", "iss": ISSUER, "aud": AUDIENCE,
        "iat": now - datetime.timedelta(seconds=5), "nbf": now - datetime.timedelta(seconds=5),
        "exp": now + datetime.timedelta(minutes=5),
    }
    return jwt.encode(claims, key, algorithm="RS256")


def _tenant():
    params = SimpleNamespace(issuer=ISSUER, audiences=[AUDIENCE], public_certificate_password=PASSWORD)
    return SimpleNamespace(tenant_id="t1", jwt_token_parameters=params)


def _request():
    request = MagicMock()
    request.url = URL("https://api.example/api/x")
    return request


async def test_two_requests_parse_the_certificate_once(signer):
    token = _token(signer.key)
    with patch.object(auth, "get_tenant_cert", new=AsyncMock(return_value=signer.pfx)), \
            patch.object(auth.pkcs12, "load_pkcs12", wraps=pkcs12.load_pkcs12) as load:
        first = await auth.validate_jwt_token(token, _tenant(), MagicMock(), _request())
        second = await auth.validate_jwt_token(token, _tenant(), MagicMock(), _request())

    assert first["sub"] == second["sub"] == "u1"
    assert load.call_count == 1


async def test_a_cached_certificate_is_still_checked_against_its_dates(signer):
    token = _token(signer.key)
    with patch.object(auth, "get_tenant_cert", new=AsyncMock(return_value=signer.pfx)):
        await auth.validate_jwt_token(token, _tenant(), MagicMock(), _request())

        args = (token, _tenant(), MagicMock(), _request())
        with patch.object(auth, "certificate_validity_error", return_value="expired"):
            with pytest.raises(HTTPException) as refused:
                await auth.validate_jwt_token(*args)

    assert refused.value.status_code == 500


def test_the_same_bytes_and_password_parse_once():
    with patch.object(auth, "create_certificate", return_value="CERT") as parse:
        first = auth.parse_certificate(b"bytes", "pw")
        second = auth.parse_certificate(b"bytes", "pw")

    assert first == second == "CERT"
    assert parse.call_count == 1


def test_a_different_password_or_different_bytes_parse_again():
    with patch.object(auth, "create_certificate", return_value="CERT") as parse:
        auth.parse_certificate(b"bytes", "pw")
        auth.parse_certificate(b"bytes", "other")
        auth.parse_certificate(b"rotated", "pw")

    assert parse.call_count == 3


def test_bytes_and_password_that_join_to_the_same_text_do_not_share_an_entry():
    with patch.object(auth, "create_certificate", side_effect=["FIRST", "SECOND"]) as parse:
        first = auth.parse_certificate(b"x\0a", "b")
        second = auth.parse_certificate(b"x", "a\0b")

    assert (first, second) == ("FIRST", "SECOND")
    assert parse.call_count == 2


def test_a_certificate_that_did_not_parse_is_not_cached():
    with patch.object(auth, "create_certificate", return_value=None) as parse:
        auth.parse_certificate(b"bad", "pw")
        auth.parse_certificate(b"bad", "pw")

    assert parse.call_count == 2


def test_the_cache_stays_bounded():
    with patch.object(auth, "create_certificate", return_value="CERT"):
        for index in range(auth.PARSED_CERTIFICATE_CACHE_MAX_ENTRIES + 10):
            auth.parse_certificate(f"cert-{index}".encode(), None)

    assert len(auth._parsed_certificates) <= auth.PARSED_CERTIFICATE_CACHE_MAX_ENTRIES
