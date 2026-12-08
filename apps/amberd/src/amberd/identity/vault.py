"""Envelope-encrypted credential vault (AES-256-GCM via ``cryptography``, already in the lockfile transitively).

Each secret gets a random 256-bit data key (DEK); the DEK is wrapped by a key-encryption key (KEK) identified by a
key id. The payload ciphertext is bound (AAD) to tenant/project/secret id so a row copied across scopes will not
decrypt. KEKs come from the runtime environment (``AMBER_VAULT_KEYS``), never from the repo or the database;
there is no default key. ``rotate_keys`` re-wraps DEKs under the active KEK without touching payloads.
"""
from __future__ import annotations

import base64
import json
import os
import uuid
from collections.abc import Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from amberd.identity.store import IdentityStore, ScopeError

SCHEMA = """
CREATE TABLE IF NOT EXISTS vault_secrets(
  secret_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, name TEXT NOT NULL,
  owner_user_id TEXT NOT NULL, scopes TEXT NOT NULL, key_id TEXT NOT NULL, wrapped_dek BLOB, dek_nonce BLOB,
  nonce BLOB, ciphertext BLOB, created_at REAL NOT NULL, rotated_at REAL, revoked_at REAL);
"""


class VaultError(Exception):
    pass


class CredentialRevoked(VaultError):
    pass


class Keyring:
    """``AMBER_VAULT_KEYS="kid1:<urlsafe-b64 32 bytes>,kid0:<...>"``; the FIRST entry is the active key."""

    def __init__(self, keys: Mapping[str, bytes], active: str) -> None:
        if active not in keys or any(len(k) != 32 for k in keys.values()):
            raise VaultError("keyring must contain the active key and only 32-byte keys")
        self._keys, self.active = dict(keys), active

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Keyring:
        raw = (environ if environ is not None else os.environ).get("AMBER_VAULT_KEYS", "")
        entries = [e for e in raw.split(",") if e.strip()]
        if not entries:
            raise VaultError("AMBER_VAULT_KEYS is not set; the vault has no default key")
        keys: dict[str, bytes] = {}
        for e in entries:
            kid, separator, b64 = e.strip().partition(":")
            if not separator or not kid or kid in keys:
                raise VaultError("keyring entries require unique nonempty key identifiers")
            try:
                keys[kid] = base64.b64decode(b64 + "=" * (-len(b64) % 4), altchars=b"-_", validate=True)
            except (ValueError, base64.binascii.Error):
                raise VaultError("keyring contains invalid base64") from None
        return cls(keys, entries[0].partition(":")[0].strip())

    @staticmethod
    def generate_key() -> str:
        return base64.urlsafe_b64encode(os.urandom(32)).decode()

    def key(self, key_id: str) -> bytes:
        try:
            return self._keys[key_id]
        except KeyError:
            raise VaultError(f"key {key_id!r} is not in the keyring (retired without rotation?)") from None

    def drop(self, key_id: str) -> None:
        self._keys.pop(key_id, None)


def _aad(tenant_id: str, project_id: str, secret_id: str) -> bytes:
    return json.dumps([tenant_id, project_id, secret_id]).encode()


class Vault:
    def __init__(self, store: IdentityStore, keyring: Keyring) -> None:
        self.store, self.keyring = store, keyring
        with store.lock:
            store.conn.executescript(SCHEMA)

    def put(self, tenant_id: str, project_id: str, name: str, secret: bytes, *, owner_user_id: str,
            scopes: list[str] | None = None) -> str:
        if not self.store.project_in_tenant(tenant_id, project_id):
            raise ScopeError(f"project {project_id} is not in tenant {tenant_id}")
        sid, dek, nonce, dek_nonce = f"s_{uuid.uuid4().hex[:12]}", AESGCM.generate_key(256), os.urandom(12), os.urandom(12)
        ct = AESGCM(dek).encrypt(nonce, secret, _aad(tenant_id, project_id, sid))
        wrapped = AESGCM(self.keyring.key(self.keyring.active)).encrypt(dek_nonce, dek, sid.encode())
        with self.store.lock:
            self.store.conn.execute(
                "INSERT INTO vault_secrets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                (sid, tenant_id, project_id, name, owner_user_id, json.dumps(scopes or []), self.keyring.active,
                 wrapped, dek_nonce, nonce, ct, self.store.clock()))
        return sid

    def _row(self, tenant_id: str, project_id: str, secret_id: str):
        row = self.store.conn.execute("SELECT * FROM vault_secrets WHERE secret_id=? AND tenant_id=? AND project_id=?",
                                      (secret_id, tenant_id, project_id)).fetchone()
        if row is None:
            raise VaultError(f"secret {secret_id} not found in {tenant_id}/{project_id}")  # same error cross-scope
        return row

    def get(self, tenant_id: str, project_id: str, secret_id: str) -> bytes:
        row = self._row(tenant_id, project_id, secret_id)
        if row["revoked_at"] is not None:
            raise CredentialRevoked(f"secret {secret_id} is revoked")
        try:
            dek = AESGCM(self.keyring.key(row["key_id"])).decrypt(row["dek_nonce"], row["wrapped_dek"], secret_id.encode())
            return AESGCM(dek).decrypt(row["nonce"], row["ciphertext"], _aad(tenant_id, project_id, secret_id))
        except InvalidTag:
            raise VaultError(f"secret {secret_id} failed authentication (tampered or wrong key)") from None

    def revoke(self, tenant_id: str, project_id: str, secret_id: str) -> None:
        """Revoke ONE secret: ciphertext and wrapped DEK are wiped; other secrets/projects are untouched."""
        self._row(tenant_id, project_id, secret_id)
        with self.store.lock:
            self.store.conn.execute("UPDATE vault_secrets SET revoked_at=?, ciphertext=NULL, wrapped_dek=NULL WHERE secret_id=?",
                                    (self.store.clock(), secret_id))

    def rotate_keys(self) -> int:
        """Re-wrap every live DEK under the active KEK. Returns the number re-wrapped; payload bytes are unchanged."""
        n = 0
        with self.store.lock:
            for row in self.store.conn.execute("SELECT * FROM vault_secrets WHERE revoked_at IS NULL AND key_id<>?",
                                               (self.keyring.active,)).fetchall():
                dek = AESGCM(self.keyring.key(row["key_id"])).decrypt(row["dek_nonce"], row["wrapped_dek"], row["secret_id"].encode())
                nn = os.urandom(12)
                wrapped = AESGCM(self.keyring.key(self.keyring.active)).encrypt(nn, dek, row["secret_id"].encode())
                self.store.conn.execute("UPDATE vault_secrets SET key_id=?, wrapped_dek=?, dek_nonce=?, rotated_at=? WHERE secret_id=?",
                                        (self.keyring.active, wrapped, nn, self.store.clock(), row["secret_id"]))
                n += 1
        return n

    def metadata(self, tenant_id: str, project_id: str) -> list[dict]:
        return [{"secret_id": r["secret_id"], "name": r["name"], "owner_user_id": r["owner_user_id"],
                 "scopes": json.loads(r["scopes"]), "key_id": r["key_id"], "rotated_at": r["rotated_at"],
                 "revoked_at": r["revoked_at"]}
                for r in self.store.conn.execute("SELECT * FROM vault_secrets WHERE tenant_id=? AND project_id=? ORDER BY secret_id",
                                                 (tenant_id, project_id))]
