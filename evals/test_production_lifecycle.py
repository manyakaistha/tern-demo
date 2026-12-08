"""Verify installation secrets and key lifecycle through the public CLI."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from amberd.identity.models import AuthError, Role
from amberd.identity.store import IdentityStore
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_production_profile import clean_env, cli  # noqa: E402


def test_bootstrap_and_key_lifecycle(tmp_path):
    env = clean_env()
    state, secrets = tmp_path / "state", tmp_path / "secrets"
    base = ["bootstrap", "--state-dir", str(state), "--secrets-dir", str(secrets), "--tenant-name", "Tenant",
            "--project-name", "Project", "--admin-subject", "admin@example.invalid", "--public-url", "http://127.0.0.1:8700"]
    result = cli(base, env)
    assert result.returncode == 0, result.stderr
    meta = json.loads(result.stdout)
    credential = Path(meta["credential_file"])
    environment = Path(meta["environment_file"])
    assert credential.parent == environment.parent == secrets
    assert state not in credential.parents and state not in environment.parents
    if os.name != "nt":
        assert state.stat().st_mode & 0o777 == secrets.stat().st_mode & 0o777 == 0o700
        assert credential.stat().st_mode & 0o777 == environment.stat().st_mode & 0o777 == 0o600
    assert credential.read_text().strip() not in result.stdout + result.stderr
    nested = cli(["bootstrap", "--state-dir", str(tmp_path / "nested"), "--secrets-dir", str(tmp_path / "nested" / "secrets"),
                  *base[5:]], env)
    assert nested.returncode != 0
    identity = str(state / "identity.db")
    out = tmp_path / "issued.key"
    args = ["issue-key", "--identity-db", identity, "--tenant-id", meta["tenant_id"],
            "--user-id", meta["admin_user_id"], "--out", str(out), "--ttl-days", "1"]
    issued = cli(args, env)
    assert issued.returncode == 0, issued.stderr
    data = json.loads(issued.stdout)
    token = out.read_text().strip()
    assert token and token not in issued.stdout + issued.stderr
    assert data["key_id"] == token[3:].split(".")[0]
    if os.name != "nt":
        assert out.stat().st_mode & 0o777 == 0o600
    db = IdentityStore(identity)
    try:
        assert db.authenticate_api_key(token).tenant_id == meta["tenant_id"]
    finally:
        db.close()
    assert cli(args, env).returncode != 0  # never overwrite an existing credential
    for bad in ("0", "-1", "nan", "366"):
        dest = tmp_path / f"bad-{bad}.key"
        bad_args = args[:]
        bad_args[bad_args.index(str(out))] = str(dest)
        bad_args[-1] = bad
        assert cli(bad_args, env).returncode != 0 and not dest.exists()
    for field in ("--tenant-id", "--user-id"):
        bad_args = args[:]
        bad_args[bad_args.index(str(out))] = str(tmp_path / f"bad-{field[2:]}.key")
        bad_args[bad_args.index(field) + 1] = "unknown-id"
        assert cli(bad_args, env).returncode != 0
    revoked = cli(["revoke-key", "--identity-db", identity, "--key-id", data["key_id"]], env)
    assert revoked.returncode == 0, revoked.stderr
    assert token not in revoked.stdout + revoked.stderr
    db = IdentityStore(identity)
    try:
        with pytest.raises(AuthError):
            db.authenticate_api_key(token)
    finally:
        db.close()

    # Provision a project-scoped auditor and verify both authorization state and credential lifecycle.
    auditor_file = tmp_path / "auditor.key"
    add_args = ["add-user", "--identity-db", identity, "--tenant-id", meta["tenant_id"],
                "--project-id", meta["project_id"], "--subject", "auditor@example.invalid",
                "--role", "auditor", "--out", str(auditor_file), "--ttl-days", "1"]
    added = cli(add_args, env)
    assert added.returncode == 0, added.stderr
    auditor = json.loads(added.stdout)
    auditor_key = auditor_file.read_text().strip()
    assert auditor_key and auditor_key not in added.stdout + added.stderr
    if os.name != "nt":
        assert auditor_file.stat().st_mode & 0o777 == 0o600
    db = IdentityStore(identity)
    try:
        principal = db.authenticate_api_key(auditor_key)
        assert principal.user_id == auditor["user_id"] and principal.tenant_id == meta["tenant_id"]
        assert db.roles_for(meta["tenant_id"], auditor["user_id"], meta["project_id"]) == {Role.AUDITOR}
        assert db.visible_projects(meta["tenant_id"], auditor["user_id"]) == [meta["project_id"]]
    finally:
        db.close()
    assert cli(add_args, env).returncode != 0  # pre-existing credential is never overwritten
    for field in ("--tenant-id", "--project-id"):
        bad = add_args[:]
        bad[bad.index("--out") + 1] = str(tmp_path / f"invalid-add-{field[2:]}.key")
        bad[bad.index(field) + 1] = "unknown-id"
        assert cli(bad, env).returncode != 0
        assert not Path(bad[bad.index("--out") + 1]).exists()
    for tenant, user in (("unknown-id", auditor["user_id"]), (meta["tenant_id"], "unknown-id")):
        assert cli(["deactivate-user", "--identity-db", identity, "--tenant-id", tenant, "--user-id", user], env).returncode != 0
    deactivated = cli(["deactivate-user", "--identity-db", identity, "--tenant-id", meta["tenant_id"],
                       "--user-id", auditor["user_id"]], env)
    assert deactivated.returncode == 0, deactivated.stderr
    assert auditor_key not in deactivated.stdout + deactivated.stderr
    db = IdentityStore(identity)
    try:
        with pytest.raises(AuthError):
            db.authenticate_api_key(auditor_key)
        assert not db.roles_for(meta["tenant_id"], auditor["user_id"], meta["project_id"])
    finally:
        db.close()
