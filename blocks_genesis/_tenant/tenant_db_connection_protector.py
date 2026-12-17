"""AES-256-GCM protection of ``Tenant.db_connection_string`` (port of blocks-genesis-net
``TenantDbConnectionProtector``; the bytes are the same in both).

Key ring (BlocksSecret ``TenantDbEncryptionKeys``): ``<version>:<base64 32-byte key>`` entries
joined by ``;``. The first entry is the current key and is used to encrypt; every entry can
decrypt, so an old key stays listed after a rotation until all values are re-encrypted.
Version: 1-32 chars of A-Z, a-z, 0-9, '-', '_'.

Value: ``enc:v1:<version>:<base64(nonce12|cipher|tag16)>``, AAD ``tenant-db:<TenantId>``, so a
value copied to another tenant does not decrypt. A value without the ``enc:`` prefix is a
plain string and passes through unchanged.

No message or exception raised here holds a stored value, a plain value or a key.
"""
import base64
import binascii
import os
import re
from typing import Dict, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENCRYPTED_PREFIX = "enc:"
FORMAT_PREFIX = "enc:v1:"

_KEY_SIZE = 32
_NONCE_SIZE = 12
_TAG_SIZE = 16
_AAD_PREFIX = "tenant-db:"
_VERSION_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,32}")
_KEY_RING_NAME = "Tenant DB key ring"


class TenantDbConnectionProtectionError(Exception):
    """A stored connection string cannot be used. The message names the tenant, never the value."""

    def __init__(self, tenant_id: str, reason: str):
        super().__init__(f"Database connection string of tenant '{tenant_id}' cannot be used: {reason}")
        self.tenant_id = tenant_id


def is_encrypted(stored_connection_string: Optional[str]) -> bool:
    """True when the stored value is encrypted (or claims to be), False for a plain string."""
    return isinstance(stored_connection_string, str) and stored_connection_string.startswith(ENCRYPTED_PREFIX)


class TenantDbConnectionProtector:
    def __init__(self, key_ring: Optional[str]):
        """``key_ring`` None or blank means no key (plain values only).

        Raises ValueError when the key ring is malformed; the message holds no key.
        """
        self._keys: Dict[str, bytes] = {}
        self._current_version: Optional[str] = None
        if key_ring is None or not key_ring.strip():
            return

        entries = [entry.strip() for entry in key_ring.split(";") if entry.strip()]
        for index, entry in enumerate(entries):
            version, key = self._parse_key_entry(entry, index)
            if version in self._keys:
                raise ValueError(f"{_KEY_RING_NAME}: key version '{version}' is listed twice.")
            self._keys[version] = key
            if self._current_version is None:
                self._current_version = version

    @classmethod
    def from_blocks_secret(cls, blocks_secret) -> "TenantDbConnectionProtector":
        """Builds the protector from the ``TenantDbEncryptionKeys`` secret."""
        key_ring = getattr(blocks_secret, "TenantDbEncryptionKeys", None)
        return cls(key_ring if isinstance(key_ring, str) else None)

    @property
    def can_encrypt(self) -> bool:
        """True when a current key is configured, so ``encrypt`` can be used."""
        return self._current_version is not None

    def encrypt(self, tenant_id: str, plain_connection_string: str) -> str:
        """Encrypts a plain connection string for the tenant with the current key."""
        return self._encrypt_with_nonce(tenant_id, plain_connection_string, os.urandom(_NONCE_SIZE))

    def _encrypt_with_nonce(self, tenant_id: str, plain_connection_string: str, nonce: bytes) -> str:
        # A fixed nonce is used only by the cross-language test vectors.
        _ensure_tenant_id(tenant_id)
        if plain_connection_string is None:
            raise ValueError("plain_connection_string is required.")
        if self._current_version is None:
            raise TenantDbConnectionProtectionError(
                tenant_id, "no encryption key is configured (TenantDbEncryptionKeys).")
        if is_encrypted(plain_connection_string):
            raise TenantDbConnectionProtectionError(tenant_id, "the value is already encrypted.")

        nonce = nonce[:_NONCE_SIZE]
        cipher_and_tag = AESGCM(self._keys[self._current_version]).encrypt(
            nonce, plain_connection_string.encode("utf-8"), _aad(tenant_id))
        payload = base64.b64encode(nonce + cipher_and_tag).decode("ascii")
        return f"{FORMAT_PREFIX}{self._current_version}:{payload}"

    def decrypt(self, tenant_id: str, stored_connection_string: str) -> str:
        """The plain connection string. A plain stored value is returned unchanged.

        Raises TenantDbConnectionProtectionError when the value is encrypted but its key version
        is unknown, it was changed, it belongs to another tenant, or it is malformed.
        """
        _ensure_tenant_id(tenant_id)
        if not is_encrypted(stored_connection_string):
            # Plain value: records written before the migration keep working.
            return stored_connection_string

        version, payload = _parse_stored_value(tenant_id, stored_connection_string)
        key = self._keys.get(version)
        if key is None:
            raise TenantDbConnectionProtectionError(tenant_id, f"key version '{version}' is not in the key ring.")

        try:
            plain = AESGCM(key).decrypt(payload[:_NONCE_SIZE], payload[_NONCE_SIZE:], _aad(tenant_id))
        except InvalidTag:
            raise TenantDbConnectionProtectionError(
                tenant_id, "decryption failed (wrong key, changed value, or value of another tenant).") from None
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError:
            raise TenantDbConnectionProtectionError(tenant_id, "decrypted value is not valid text.") from None

    @staticmethod
    def _parse_key_entry(entry: str, index: int) -> Tuple[str, bytes]:
        version, separator, encoded_key = entry.partition(":")
        if not separator or not _is_valid_version(version):
            raise ValueError(f"{_KEY_RING_NAME}: entry {index + 1} has no valid '<version>:<base64 key>' form.")
        key = _b64decode(encoded_key)
        if key is None or len(key) != _KEY_SIZE:
            raise ValueError(f"{_KEY_RING_NAME}: key version '{version}' is not a base64 32-byte key.")
        return version, key


def _parse_stored_value(tenant_id: str, stored: str) -> Tuple[str, bytes]:
    if not stored.startswith(FORMAT_PREFIX):
        raise TenantDbConnectionProtectionError(tenant_id, "unsupported encryption format.")

    version, separator, encoded = stored[len(FORMAT_PREFIX):].partition(":")
    if not separator or not version:
        raise TenantDbConnectionProtectionError(tenant_id, "malformed encrypted value.")
    if not _is_valid_version(version):
        raise TenantDbConnectionProtectionError(tenant_id, "malformed key version.")

    payload = _b64decode(encoded)
    if payload is None or len(payload) <= _NONCE_SIZE + _TAG_SIZE:
        raise TenantDbConnectionProtectionError(tenant_id, "malformed encrypted value.")
    return version, payload


def _b64decode(text: str) -> Optional[bytes]:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None


def _is_valid_version(version: str) -> bool:
    return _VERSION_PATTERN.fullmatch(version) is not None


def _ensure_tenant_id(tenant_id: str) -> None:
    if tenant_id is None or not tenant_id.strip():
        raise ValueError("Tenant id is required.")


def _aad(tenant_id: str) -> bytes:
    return (_AAD_PREFIX + tenant_id).encode("utf-8")
