"""Tenant DB connection string decryption matches blocks-genesis-net byte for byte.

The shared vector is the one blocks-genesis-net asserts in
TenantDbConnectionProtectorTests.CSharpCiphertext_MatchesSharedVector_ForMigrationScript
(the same vector is in blocks-functions tenant-db-keys.test.ts). All keys here are test keys.
"""
import base64
import os

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from blocks_genesis._core.blocks_secret import BlocksSecret
from blocks_genesis._tenant.tenant_db_connection_protector import (
    TenantDbConnectionProtectionError,
    TenantDbConnectionProtector,
    is_encrypted,
)

# Test-only key ring: version "t1", key bytes 0x00..0x1f.
VECTOR_KEY_RING = "t1:AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
VECTOR_TENANT_ID = "TENANT-A"
VECTOR_PLAIN = "mongodb://fake-user:fake-pass@db.example.test:27017/?authSource=admin"
VECTOR_PREFIX = "enc:v1:t1:"
VECTOR_ENCRYPTED = (
    "enc:v1:t1:oKGio6Slpqeoqaqri3cSSiqvYIVNSuGybB/tqwPJKyr01ikJsX5H9QzrEWP8Ez+ewlI/WHHoYbt9QLHOdypx"
    "Z12xbwopDWQr1hPgjdXY6AZeiuSj5+Ub6AgTZemDXATJvQ=="
)
VECTOR_NONCE = bytes(range(0xA0, 0xAC))
TENANT_A = "tenant-a"


def new_key_ring(*versions: str) -> str:
    return ";".join(f"{v}:{base64.b64encode(os.urandom(32)).decode()}" for v in versions)


def _error(protector: TenantDbConnectionProtector, tenant_id: str, value: str) -> str:
    with pytest.raises(TenantDbConnectionProtectionError) as caught:
        protector.decrypt(tenant_id, value)
    message = str(caught.value)
    assert tenant_id in message
    assert caught.value.tenant_id == tenant_id
    return message


def test_net_vector_decrypts():
    assert TenantDbConnectionProtector(VECTOR_KEY_RING).decrypt(VECTOR_TENANT_ID, VECTOR_ENCRYPTED) == VECTOR_PLAIN


def test_python_encryption_with_fixed_nonce_gives_the_net_bytes():
    protector = TenantDbConnectionProtector(VECTOR_KEY_RING)
    assert protector._encrypt_with_nonce(VECTOR_TENANT_ID, VECTOR_PLAIN, VECTOR_NONCE) == VECTOR_ENCRYPTED


def test_encrypt_round_trips_with_a_random_nonce():
    protector = TenantDbConnectionProtector(new_key_ring("k1"))
    first = protector.encrypt(TENANT_A, VECTOR_PLAIN)
    second = protector.encrypt(TENANT_A, VECTOR_PLAIN)
    assert first.startswith("enc:v1:k1:")
    assert first != second
    assert protector.decrypt(TENANT_A, first) == VECTOR_PLAIN


def test_value_of_another_tenant_does_not_decrypt():
    message = _error(TenantDbConnectionProtector(VECTOR_KEY_RING), "TENANT-B", VECTOR_ENCRYPTED)
    assert "decryption failed" in message
    assert VECTOR_PLAIN not in message


def test_wrong_key_with_the_same_version_does_not_decrypt():
    assert "decryption failed" in _error(TenantDbConnectionProtector(new_key_ring("t1")), VECTOR_TENANT_ID, VECTOR_ENCRYPTED)


def test_tampered_tag_does_not_decrypt():
    prefix = VECTOR_PREFIX
    payload = bytearray(base64.b64decode(VECTOR_ENCRYPTED[len(prefix):]))
    payload[-1] ^= 0x01
    tampered = prefix + base64.b64encode(bytes(payload)).decode()
    assert "decryption failed" in _error(TenantDbConnectionProtector(VECTOR_KEY_RING), VECTOR_TENANT_ID, tampered)


def test_tampered_cipher_does_not_decrypt():
    prefix = VECTOR_PREFIX
    payload = bytearray(base64.b64decode(VECTOR_ENCRYPTED[len(prefix):]))
    payload[13] ^= 0x01
    tampered = prefix + base64.b64encode(bytes(payload)).decode()
    assert "decryption failed" in _error(TenantDbConnectionProtector(VECTOR_KEY_RING), VECTOR_TENANT_ID, tampered)


def test_unknown_key_version_fails_clearly():
    value = VECTOR_ENCRYPTED.replace(VECTOR_PREFIX, "enc:v1:t9:")
    assert "key version 't9' is not in the key ring" in _error(
        TenantDbConnectionProtector(VECTOR_KEY_RING), VECTOR_TENANT_ID, value)


@pytest.mark.parametrize("key_ring", [None, "", "   "])
def test_missing_key_ring_fails_on_an_encrypted_value(key_ring):
    protector = TenantDbConnectionProtector(key_ring)
    assert not protector.can_encrypt
    message = _error(protector, VECTOR_TENANT_ID, VECTOR_ENCRYPTED)
    assert "not in the key ring" in message
    assert VECTOR_ENCRYPTED not in message


@pytest.mark.parametrize("key_ring", [None, VECTOR_KEY_RING])
def test_plain_value_passes_through(key_ring):
    assert TenantDbConnectionProtector(key_ring).decrypt(TENANT_A, VECTOR_PLAIN) == VECTOR_PLAIN
    assert TenantDbConnectionProtector(key_ring).decrypt(TENANT_A, "") == ""
    assert not is_encrypted(VECTOR_PLAIN)
    assert not is_encrypted(None)


def test_rotation_old_key_still_decrypts_and_new_key_encrypts():
    rotated = TenantDbConnectionProtector(new_key_ring("k2") + ";" + VECTOR_KEY_RING)
    assert rotated.decrypt(VECTOR_TENANT_ID, VECTOR_ENCRYPTED) == VECTOR_PLAIN
    new_value = rotated.encrypt(VECTOR_TENANT_ID, VECTOR_PLAIN)
    assert new_value.startswith("enc:v1:k2:")
    assert rotated.decrypt(VECTOR_TENANT_ID, new_value) == VECTOR_PLAIN


@pytest.mark.parametrize("value, reason", [
    ("enc:v2:t1:AAAA", "unsupported encryption format"),
    ("enc:", "unsupported encryption format"),
    ("enc:v1:t1:not base64!", "malformed encrypted value"),
    ("enc:v1:t1:AAAA", "malformed encrypted value"),
    ("enc:v1::AAAA", "malformed encrypted value"),
    ("enc:v1:t1", "malformed encrypted value"),
    ("enc:v1:bad version:AAAA", "malformed key version"),
])
def test_malformed_values_fail_clearly(value, reason):
    assert reason in _error(TenantDbConnectionProtector(VECTOR_KEY_RING), TENANT_A, value)


def test_decrypted_bytes_that_are_not_utf8_fail():
    protector = TenantDbConnectionProtector(VECTOR_KEY_RING)
    key = base64.b64decode(VECTOR_KEY_RING.split(":", 1)[1])
    cipher = AESGCM(key).encrypt(VECTOR_NONCE, b"\xff\xfe", b"tenant-db:" + TENANT_A.encode())
    value = VECTOR_PREFIX + base64.b64encode(VECTOR_NONCE + cipher).decode()
    assert "not valid text" in _error(protector, TENANT_A, value)


@pytest.mark.parametrize("tenant_id", ["", "  ", None])
def test_tenant_id_is_required(tenant_id):
    with pytest.raises(ValueError):
        TenantDbConnectionProtector(VECTOR_KEY_RING).decrypt(tenant_id, VECTOR_ENCRYPTED)


@pytest.mark.parametrize("key_ring, reason", [
    ("t1", "entry 1 has no valid"),
    (":AAAA", "entry 1 has no valid"),
    ("t1:AAAA", "not a base64 32-byte key"),
    ("t1:not base64!", "not a base64 32-byte key"),
    ("bad version:AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=", "entry 1 has no valid"),
    (VECTOR_KEY_RING + ";" + VECTOR_KEY_RING, "listed twice"),
])
def test_malformed_key_ring_is_rejected_without_the_key(key_ring, reason):
    with pytest.raises(ValueError) as caught:
        TenantDbConnectionProtector(key_ring)
    assert reason in str(caught.value)
    assert "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=" not in str(caught.value)


def test_key_ring_ignores_blank_entries_and_spaces():
    protector = TenantDbConnectionProtector(f" ; {VECTOR_KEY_RING} ;; ")
    assert protector.decrypt(VECTOR_TENANT_ID, VECTOR_ENCRYPTED) == VECTOR_PLAIN


def test_encrypt_needs_a_key_and_a_plain_value():
    with pytest.raises(TenantDbConnectionProtectionError, match="no encryption key"):
        TenantDbConnectionProtector(None).encrypt(TENANT_A, VECTOR_PLAIN)
    with pytest.raises(TenantDbConnectionProtectionError, match="already encrypted"):
        TenantDbConnectionProtector(VECTOR_KEY_RING).encrypt(TENANT_A, VECTOR_ENCRYPTED)
    with pytest.raises(ValueError):
        TenantDbConnectionProtector(VECTOR_KEY_RING).encrypt(TENANT_A, None)


def test_from_blocks_secret_reads_tenant_db_encryption_keys():
    secret = BlocksSecret(TenantDbEncryptionKeys=VECTOR_KEY_RING)
    protector = TenantDbConnectionProtector.from_blocks_secret(secret)
    assert protector.decrypt(VECTOR_TENANT_ID, VECTOR_ENCRYPTED) == VECTOR_PLAIN
    assert not TenantDbConnectionProtector.from_blocks_secret(None).can_encrypt
    assert not TenantDbConnectionProtector.from_blocks_secret(BlocksSecret()).can_encrypt


def test_blocks_secret_field_is_optional_and_hidden_from_repr():
    assert BlocksSecret().TenantDbEncryptionKeys == ""
    assert "TenantDbEncryptionKeys" in BlocksSecret.model_fields
    assert VECTOR_KEY_RING not in repr(BlocksSecret(TenantDbEncryptionKeys=VECTOR_KEY_RING))
