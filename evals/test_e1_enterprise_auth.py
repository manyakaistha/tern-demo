"""E1 (#35): enterprise identity, tenant/project isolation, RBAC, mandates, vault, budgets, OIDC/SAML/SCIM.

Isolation and RBAC are proven on the REAL request path: ``IdentityAuth`` wrapped around the real ``/api`` router, a
real ``Engine``/``HarnessStore`` and the real inbound MCP server, driven over ASGI. The MCP JSON-RPC checks use the
real middleware in front of a recording stub (the MCP session manager needs a lifespan; the middleware logic is what
is under test). All keys/certs/tokens are generated at runtime; nothing here touches a network or an IdP.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx2
import jwt
import pytest
import yaml
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amberd.auth import LEGACY, IdentityAuth, engine_scope_resolver
from amberd.identity.budgets import BudgetExhausted, Budgets
from amberd.identity.mandates import Authorizer
from amberd.identity.models import ActionSpec, AuthError, AuthorizationError, Permission, Role
from amberd.identity.rbac import DEFAULT_ROLE_PERMISSIONS, load_role_permissions
from amberd.identity.sso import IssuerConfig, OidcVerifier, PinnedCertSamlVerifier, ScimHandler, principal_for
from amberd.identity.store import IdentityStore, ScopeError
from amberd.identity.vault import CredentialRevoked, Keyring, Vault, VaultError
from amberd.rest import build_api, mount_api
from amberd.server import build_server
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from lxml import etree
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

ROOT = Path(__file__).resolve().parents[1]
RENDERED = ROOT / "fixtures/rendered"  # test input only
pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ----------------------------------------------------------------------------------------------- identity world
class Ids:
    pass


def build_ids(clock: Clock) -> Ids:
    s = IdentityStore(clock=clock)
    i = Ids()
    i.store, i.clock = s, clock
    i.az = Authorizer(s)
    i.ta, i.tb = s.create_tenant("Acme", "tA"), s.create_tenant("Bravo", "tB")
    i.a1, i.a2 = s.create_project("tA", "A1", "pA1"), s.create_project("tA", "A2", "pA2")
    i.b1 = s.create_project("tB", "B1", "pB1")

    def user(tenant: str, name: str, grants: list[tuple[str, Role]]):
        uid = s.create_user(tenant, name, f"{name}@x.example")
        for proj, role in grants:
            s.grant(tenant, uid, proj, role)
        return uid, s.issue_api_key(tenant, uid)

    i.alice = user("tA", "alice", [("pA1", Role.OPERATOR)])
    i.amy = user("tA", "amy", [("pA1", Role.APPROVER)])
    i.audrey = user("tA", "audrey", [("pA1", Role.AUDITOR)])
    i.pm = user("tA", "pm", [("pA1", Role.PROJECT_MANAGER)])
    i.root_a = user("tA", "roota", [("*", Role.ADMIN)])
    i.bob = user("tB", "bob", [("pB1", Role.ADMIN)])
    return i


def principal(i: Ids, who: tuple[str, str]):
    return i.store.authenticate_api_key(who[1])


@pytest.fixture
def ids() -> Ids:
    return build_ids(Clock())


def hdr(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


# ------------------------------------------------------------------------------------- RBAC / scoping (store level)
def test_role_matrix_operator_cannot_approve_or_issue_approver_cannot_admin_auditor_read_only(ids):
    az = ids.az
    operator, approver, auditor = (principal(ids, ids.alice), principal(ids, ids.amy), principal(ids, ids.audrey))
    for perm in (Permission.APPROVE_ACTION, Permission.ISSUE_ORDER, Permission.ADMIN_CONNECTIONS, Permission.MANAGE_MANDATES):
        with pytest.raises(AuthorizationError) as e:
            az.authorize_action(operator, "pA1", ActionSpec(perm, amount_usd="1.00"))
        assert e.value.code == "PERMISSION_DENIED", perm
    with pytest.raises(AuthorizationError) as e:
        az.authorize_action(approver, "pA1", ActionSpec(Permission.ADMIN_CONNECTIONS))
    assert e.value.code == "PERMISSION_DENIED"
    for perm in Permission:
        if perm is Permission.READ:
            az.authorize_action(auditor, "pA1", ActionSpec(perm))
        else:
            with pytest.raises(AuthorizationError):
                az.authorize_action(auditor, "pA1", ActionSpec(perm, ("a@x.example",), "1.00"))


def test_cross_tenant_and_cross_project_are_refused_at_the_gate_and_in_the_store(ids):
    amy, bob = principal(ids, ids.amy), principal(ids, ids.bob)
    with pytest.raises(AuthorizationError) as e:
        ids.az.authorize_action(bob, "pA1", ActionSpec(Permission.READ))
    assert e.value.code == "CROSS_TENANT_OR_UNKNOWN_PROJECT"
    with pytest.raises(AuthorizationError):  # same tenant, project she holds no role in
        ids.az.authorize_action(amy, "pA2", ActionSpec(Permission.READ))
    with pytest.raises(ScopeError):  # cannot grant a tenant-B project to a tenant-A user, nor register cross-scope
        ids.store.grant("tA", ids.alice[0], "pB1", Role.ADMIN)
    with pytest.raises(ScopeError):
        ids.store.register_resource("job", "j1", "tA", "pB1")
    ids.store.register_resource("job", "j1", "tA", "pA1")
    with pytest.raises(ScopeError):  # a resource id cannot be re-claimed by another scope
        ids.store.register_resource("job", "j1", "tB", "pB1")
    assert ids.store.list_resources("job", "tB", ["pA1", "pB1"]) == []


def test_policy_yaml_rbac_section_is_loaded_and_malformed_sections_fail_closed(tmp_path):
    assert load_role_permissions() == DEFAULT_ROLE_PERMISSIONS  # the committed config/policy.yaml
    bad = tmp_path / "p.yaml"
    bad.write_text(yaml.safe_dump({"rbac": {"roles": {"admin": ["read", "launch_missiles"]}}}))
    with pytest.raises(ValueError):
        load_role_permissions(bad)
    bad.write_text(yaml.safe_dump({"rbac": {"roles": {"admin": ["read"]}}}))
    with pytest.raises(ValueError):  # missing roles must not silently become "no access" or defaults
        load_role_permissions(bad)


def test_api_key_lifecycle_revoke_expire_deactivate(ids):
    uid, key = ids.alice
    assert principal(ids, ids.alice).actor == f"user:{uid}"
    ids.store.revoke_api_key(key[3:].partition(".")[0])
    with pytest.raises(AuthError):
        ids.store.authenticate_api_key(key)
    short = ids.store.issue_api_key("tA", uid, ttl_seconds=60)
    ids.store.authenticate_api_key(short)
    ids.clock.t += 61
    with pytest.raises(AuthError):
        ids.store.authenticate_api_key(short)
    k2 = ids.store.issue_api_key("tA", uid)
    ids.store.set_user_active("tA", uid, False)
    with pytest.raises(AuthError):
        ids.store.authenticate_api_key(k2)
    row = ids.store.conn.execute("SELECT secret_hash FROM api_keys").fetchone()[0]
    assert k2.partition(".")[2] not in row  # only a hash is stored


# --------------------------------------------------------------------------------------------------- mandates
def test_mandates_bound_recipients_domains_amount_expiry_and_revised_plans_cannot_widen(ids):
    az, pm, amy, alice = ids.az, principal(ids, ids.pm), principal(ids, ids.amy), principal(ids, ids.alice)
    now = ids.clock.t
    with pytest.raises(AuthorizationError):  # operator may not create mandates
        az.create_mandate(alice, "pA1", action_types={Permission.SEND_MESSAGE}, allowed_domains={"x.example"},
                          max_usd="0", expires_at=now + 100)
    with pytest.raises(AuthorizationError) as e:  # no mandate yet: default deny for effects
        az.authorize_action(alice, "pA1", ActionSpec(Permission.SEND_MESSAGE, ("v@vendor.example",)))
    assert e.value.code == "NO_MANDATE"
    m = az.create_mandate(pm, "pA1", action_types={Permission.SEND_MESSAGE, Permission.ISSUE_ORDER},
                          allowed_recipients={"Special@Other.example"}, allowed_domains={"vendor.example"},
                          max_usd="1000.00", expires_at=now + 3600)
    send = lambda *to: ActionSpec(Permission.SEND_MESSAGE, tuple(to))  # noqa: E731
    az.authorize_action(alice, "pA1", send("V@Vendor.example", "special@other.example"))
    for bad in (send("v@evil.example"), send("v@sub.vendor.example"), send("a@vendor.example", "b@evil.example"),
                send("not-an-email"), send()):
        with pytest.raises(AuthorizationError) as e:
            az.authorize_action(alice, "pA1", bad)
        assert e.value.code in ("MANDATE_OUT_OF_SCOPE", "RECIPIENT_NOT_ALLOWED"), bad
    az.authorize_action(amy, "pA1", ActionSpec(Permission.ISSUE_ORDER, ("v@vendor.example",), "1000.00"))
    for amt, code in (("1000.01", "MANDATE_OUT_OF_SCOPE"), (None, "INVALID_AMOUNT"), ("12.345", "INVALID_AMOUNT"),
                      ("-1", "INVALID_AMOUNT"), ("NaN", "INVALID_AMOUNT"), (10.5, "INVALID_AMOUNT")):
        with pytest.raises(AuthorizationError) as e:
            az.authorize_action(amy, "pA1", ActionSpec(Permission.ISSUE_ORDER, ("v@vendor.example",), amt))
        assert e.value.code == code, amt
    # a mandate in project A1 gives nothing in A2 or in tenant B
    with pytest.raises(AuthorizationError):
        az.authorize_action(principal(ids, ids.root_a), "pA2", send("v@vendor.example"))
    ids.clock.t = now + 3601  # expiry blocks dispatch with a clear error
    with pytest.raises(AuthorizationError) as e:
        az.authorize_action(alice, "pA1", send("v@vendor.example"))
    assert e.value.code == "MANDATE_EXPIRED"
    ids.clock.t = now
    az.revoke_mandate(pm, "pA1", m.mandate_id)
    with pytest.raises(AuthorizationError) as e:
        az.authorize_action(alice, "pA1", send("v@vendor.example"))
    assert e.value.code == "NO_MANDATE"
    # the legacy static principal is exempt and says so in the audit trail
    az.authorize_action(LEGACY, "anything", send("v@evil.example"))
    assert json.loads(ids.store.conn.execute("SELECT detail FROM audit_actors WHERE actor='legacy_static'").fetchone()[0])["mandate_exempt_legacy"]


def test_audit_rows_carry_only_verified_actors(ids):
    alice = principal(ids, ids.alice)
    with pytest.raises(AuthorizationError):
        ids.az.authorize_action(alice, "pA1", ActionSpec(Permission.APPROVE_ACTION))
    rows = ids.store.audit_rows("tA")
    assert rows and {r["actor"] for r in rows} == {f"user:{ids.alice[0]}"}
    assert rows[-1]["outcome"] == "denied" and ids.store.audit_rows("tB") == []


# ------------------------------------------------------------------------------------------------------ vault
def test_vault_envelope_encryption_rotation_scoping_and_revocation_isolated_to_one_connection(ids):
    k1, k2 = Keyring.generate_key(), Keyring.generate_key()
    ring = Keyring.from_env({"AMBER_VAULT_KEYS": f"k1:{k1}"})
    vault = Vault(ids.store, ring)
    s_a = vault.put("tA", "pA1", "gmail", b"refresh-token-A1", owner_user_id=ids.pm[0], scopes=["mail.send"])
    s_b = vault.put("tB", "pB1", "gmail", b"refresh-token-B1", owner_user_id=ids.bob[0])
    s_a2 = vault.put("tA", "pA2", "erp", b"erp-secret", owner_user_id=ids.pm[0])
    raw = b"".join(bytes(v) for r in ids.store.conn.execute("SELECT ciphertext, wrapped_dek FROM vault_secrets") for v in r if v)
    assert b"refresh-token" not in raw and b"erp-secret" not in raw
    assert vault.get("tA", "pA1", s_a) == b"refresh-token-A1"
    for scope in (("tB", "pB1"), ("tA", "pA2"), ("tB", "pA1")):  # cross tenant/project: indistinguishable "not found"
        with pytest.raises(VaultError, match="not found"):
            vault.get(*scope, s_a)
    # rotation: new active key k2 first, k1 kept to unwrap, DEKs re-wrapped, payload ciphertext unchanged
    ct_before = ids.store.conn.execute("SELECT ciphertext FROM vault_secrets WHERE secret_id=?", (s_a,)).fetchone()[0]
    ring2 = Keyring.from_env({"AMBER_VAULT_KEYS": f"k2:{k2},k1:{k1}"})
    vault2 = Vault(ids.store, ring2)
    assert vault2.rotate_keys() == 3
    assert {m["key_id"] for m in vault2.metadata("tA", "pA1")} == {"k2"} and vault2.metadata("tA", "pA1")[0]["rotated_at"]
    assert ids.store.conn.execute("SELECT ciphertext FROM vault_secrets WHERE secret_id=?", (s_a,)).fetchone()[0] == ct_before
    ring2.drop("k1")  # k1 can now be retired
    assert vault2.get("tA", "pA1", s_a) == b"refresh-token-A1" and vault2.get("tB", "pB1", s_b) == b"refresh-token-B1"
    # revocation pauses only that connection
    vault2.revoke("tA", "pA1", s_a)
    with pytest.raises(CredentialRevoked):
        vault2.get("tA", "pA1", s_a)
    assert vault2.get("tA", "pA2", s_a2) == b"erp-secret" and vault2.get("tB", "pB1", s_b) == b"refresh-token-B1"
    assert vault2.rotate_keys() == 0
    # tampering / row-copy across scope fails authentication
    ids.store.conn.execute("UPDATE vault_secrets SET project_id='pA1' WHERE secret_id=?", (s_a2,))
    with pytest.raises(VaultError, match="authentication"):
        vault2.get("tA", "pA1", s_a2)
    with pytest.raises(VaultError):
        Keyring.from_env({})  # no default key, ever
    with pytest.raises(ScopeError):
        vault.put("tA", "pB1", "x", b"y", owner_user_id="u")


# ----------------------------------------------------------------------------------------------------- budgets
def test_budget_exhaustion_halts_model_calls_records_alert_and_warns_first(ids):
    b = Budgets(ids.store, clock=ids.clock)
    b.set_limit("tA", "pA1", max_usd="1.00", max_tokens=10_000, warning_ratio=0.8)
    b.check_model_call("tA", "pA1", est_usd="0.30", est_tokens=100)
    b.record_usage("tA", "pA1", model="m", tokens=100, usd="0.30")
    b.check_model_call("tA", "pA1", est_usd="0.55", est_tokens=100)  # crosses 80% -> one warning
    b.record_usage("tA", "pA1", model="m", tokens=100, usd="0.55")
    assert [a["code"] for a in b.alerts("tA")] == ["BUDGET_WARNING"]
    with pytest.raises(BudgetExhausted):
        b.check_model_call("tA", "pA1", est_usd="0.20")
    with pytest.raises(BudgetExhausted):
        b.check_model_call("tA", "pA1", est_tokens=10_000)
    assert [a["code"] for a in b.alerts("tA", "pA1")] == ["BUDGET_WARNING", "BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED"]
    assert b.usage("tA", "pA1") == (Decimal("0.85"), 200)  # exact decimal sum, no float drift
    b.check_model_call("tA", "pA2", est_usd="99")  # other project unaffected
    assert b.alerts("tB") == []


# ------------------------------------------------------------------------------------------------ OIDC tokens
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks_for(key: rsa.RSAPrivateKey, kid: str) -> dict:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {"keys": [{**jwk, "kid": kid, "use": "sig", "alg": "RS256"}]}


ISS, AUD = "https://idp.test.invalid", "amberd"


def mint(key, *, kid="k1", sub="alice", iss=ISS, aud=AUD, exp=300, nonce=None, alg="RS256", extra=None):
    claims = {"sub": sub, "iss": iss, "aud": aud, "exp": int(time.time()) + exp, **({"nonce": nonce} if nonce else {}), **(extra or {})}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def test_oidc_verifies_signature_iss_aud_exp_nonce_and_rejects_downgrades():
    key, other = rsa_key(), rsa_key()
    fetches = []
    clock = Clock(time.time())

    def fetch():
        fetches.append(1)
        return jwks_for(key, "k1")

    v = OidcVerifier(IssuerConfig(ISS, AUD, "tA"), fetch, ttl_seconds=300, min_refresh_seconds=10, clock=clock)
    assert v.verify(mint(key, nonce="n1"), nonce="n1").subject == "alice"
    v.verify(mint(key))
    assert len(fetches) == 1  # JWKS cached
    cases = {
        "expired": mint(key, exp=-3600), "aud": mint(key, aud="other"), "iss": mint(key, iss="https://evil.invalid"),
        "sig": mint(other), "kid": mint(key, kid="nope"), "nosub": jwt.encode({"iss": ISS, "aud": AUD, "exp": int(time.time()) + 99}, key, "RS256", {"kid": "k1"}),
        "hs256-confusion": jwt.encode({"sub": "a", "iss": ISS, "aud": AUD, "exp": int(time.time()) + 99}, "x" * 40,
                                      algorithm="HS256", headers={"kid": "k1"}),
        "alg-none": jwt.encode({"sub": "a", "iss": ISS, "aud": AUD, "exp": int(time.time()) + 99}, None, algorithm="none", headers={"kid": "k1"}),
    }
    for name, tok in cases.items():
        with pytest.raises(AuthError):
            v.verify(tok)
    with pytest.raises(AuthError, match="nonce"):
        v.verify(mint(key, nonce="n1"), nonce="n2")
    with pytest.raises(AuthError, match="nonce"):
        v.verify(mint(key), nonce="n2")
    # key rollover: unknown kid triggers one rate-limited refresh
    key2 = rsa_key()
    v2 = OidcVerifier(IssuerConfig(ISS, AUD, "tA"), lambda: jwks_for(key2, "k2"), min_refresh_seconds=10, clock=clock)
    v2._keys, v2._fetched_at = v._keys, clock()  # stale cache holding only k1
    with pytest.raises(AuthError):
        v2.verify(mint(key2, kid="k2"))  # inside the refresh floor: no refetch, fail closed
    clock.t += 11
    assert v2.verify(mint(key2, kid="k2")).subject == "alice"


async def test_oidc_user_must_be_provisioned_tenant_comes_from_issuer_config_and_works_on_the_wire(ids):
    key = rsa_key()
    oidc = OidcVerifier(IssuerConfig(ISS, AUD, "tA"), lambda: jwks_for(key, "k1"))
    claims = oidc.verify(mint(key, sub="carol", extra={"tenant_id": "tB"}))  # a tenant claim is ignored
    with pytest.raises(AuthError, match="not provisioned"):
        principal_for(ids.store, "tA", claims, "oidc")
    uid = ids.store.create_user("tA", "carol")
    ids.store.grant("tA", uid, "pA1", Role.AUDITOR)
    assert principal_for(ids.store, "tA", claims, "oidc").tenant_id == "tA"
    seen = {}

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        seen["ok"] = True
        await JSONResponse({"jobs": []})(scope, receive, send)

    app = IdentityAuth(downstream, store=ids.store, oidc=oidc)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/api/jobs", headers=hdr(mint(key, sub="carol")))).status_code == 200
        assert (await c.get("/api/jobs", headers=hdr(mint(key, sub="nobody")))).status_code == 401
        assert (await c.get("/api/jobs", headers=hdr(mint(key, sub="carol", aud="x")))).status_code == 401


# --------------------------------------------------------------------------------------------------- SAML
IDP, SP = "https://saml-idp.test.invalid", "urn:amberd:sp"
NSMAP = {"saml": "urn:oasis:names:tc:SAML:2.0:assertion", "ds": "http://www.w3.org/2000/09/xmldsig#"}


def make_cert(key: rsa.RSAPrivateKey) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.test.invalid")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def assertion_xml(*, subject="dave", aid="_a1", issuer=IDP, audience=SP, not_before=None, not_after=None, role="x") -> etree._Element:
    now = time.time()
    xml = f"""<saml:Assertion xmlns:saml="{NSMAP['saml']}" ID="{aid}" Version="2.0" IssueInstant="{iso(now)}">
<saml:Issuer>{issuer}</saml:Issuer>
<saml:Subject><saml:NameID>{subject}</saml:NameID><saml:SubjectConfirmation><saml:SubjectConfirmationData InResponseTo="req1"/></saml:SubjectConfirmation></saml:Subject>
<saml:Conditions NotBefore="{iso(not_before or now - 60)}" NotOnOrAfter="{iso(not_after or now + 300)}"><saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction></saml:Conditions>
<saml:AttributeStatement><saml:Attribute Name="role"><saml:AttributeValue>{role}</saml:AttributeValue></saml:Attribute></saml:AttributeStatement>
</saml:Assertion>"""
    return etree.fromstring(xml.encode())


def sign(assertion: etree._Element, key: rsa.RSAPrivateKey) -> etree._Element:
    digest = base64.b64encode(hashlib.sha256(etree.tostring(assertion, method="c14n", exclusive=True)).digest()).decode()
    ds = NSMAP["ds"]
    sig = etree.fromstring(f"""<ds:Signature xmlns:ds="{ds}"><ds:SignedInfo>
<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>
<ds:SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"/>
<ds:Reference URI="#{assertion.get('ID')}"><ds:Transforms><ds:Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/>
<ds:Transform Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/></ds:Transforms>
<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/><ds:DigestValue>{digest}</ds:DigestValue></ds:Reference>
</ds:SignedInfo><ds:SignatureValue></ds:SignatureValue></ds:Signature>""".encode())
    assertion.insert(1, sig)  # after Issuer, as in SAML
    si = etree.tostring(sig.find("ds:SignedInfo", NSMAP), method="c14n", exclusive=True)
    sig.find("ds:SignatureValue", NSMAP).text = base64.b64encode(key.sign(si, padding.PKCS1v15(), hashes.SHA256())).decode()
    return assertion


def response_of(*assertions: etree._Element) -> bytes:
    root = etree.Element("{urn:oasis:names:tc:SAML:2.0:protocol}Response", nsmap={"samlp": "urn:oasis:names:tc:SAML:2.0:protocol"})
    for a in assertions:
        root.append(a)
    return etree.tostring(root)


def test_saml_pinned_cert_verifier_accepts_signed_and_rejects_tamper_wrapping_wrong_key_and_stale():
    key, evil = rsa_key(), rsa_key()
    v = PinnedCertSamlVerifier(idp_entity_id=IDP, sp_entity_id=SP, idp_cert_pem=make_cert(key), tenant_id="tA")
    good = sign(assertion_xml(), key)
    claims = v.verify(response_of(good), expected_request_id="req1")
    assert claims.subject == "dave" and claims.attributes["role"] == ["x"]

    tampered = response_of(good).replace(b">dave<", b">root<")
    wrapped = response_of(sign(assertion_xml(subject="root", aid="_a2"), evil), good)  # a second assertion
    unsigned = response_of(assertion_xml())
    now = time.time()
    cases = {
        "tampered": tampered, "wrapping": wrapped, "unsigned": unsigned,
        "wrong-key": response_of(sign(assertion_xml(), evil)),
        "wrong-issuer": response_of(sign(assertion_xml(issuer="https://evil.invalid"), key)),
        "wrong-audience": response_of(sign(assertion_xml(audience="urn:other"), key)),
        "expired": response_of(sign(assertion_xml(not_before=now - 7200, not_after=now - 3600), key)),
        "not-yet": response_of(sign(assertion_xml(not_before=now + 3600, not_after=now + 7200), key)),
        "doctype": b'<!DOCTYPE r [<!ENTITY x "y">]>' + response_of(good),
        "garbage": b"<<<",
    }
    for name, xml in cases.items():
        with pytest.raises(AuthError):
            v.verify(xml)
    with pytest.raises(AuthError, match="InResponseTo"):
        v.verify(response_of(copy.deepcopy(good)), expected_request_id="other")


# --------------------------------------------------------------------------------------------------- SCIM
async def test_scim_provisions_syncs_groups_and_deactivation_kills_access(ids):
    scim = ScimHandler(ids.store, "tA", {"A1-Approvers": ("pA1", Role.APPROVER)})
    uid = scim.upsert_user({"userName": "erin", "externalId": "erin-ext", "emails": [{"value": "erin@x.example"}], "active": True})
    scim.sync_group("A1-Approvers", ["erin-ext", "ghost"])  # unknown members are skipped, never auto-created
    assert ids.store.roles_for("tA", uid, "pA1") == {Role.APPROVER} and ids.store.find_user("tA", "ghost") is None
    key = ids.store.issue_api_key("tA", uid)
    assert ids.store.authenticate_api_key(key).actor == f"user:{uid}"
    scim.sync_group("A1-Approvers", [])  # removed from the group: role withdrawn
    assert ids.store.roles_for("tA", uid, "pA1") == set()
    scim.sync_group("A1-Approvers", ["erin-ext"])
    scim.upsert_user({"externalId": "erin-ext", "userName": "erin", "active": False})
    assert ids.store.roles_for("tA", uid, "pA1") == set()
    with pytest.raises(AuthError):
        ids.store.authenticate_api_key(key)
    assert ids.store.find_user("tB", "erin-ext") is None  # tenant-scoped


# --------------------------------------------------------------------------- the real request path (engine + REST)
class Stack:
    pass


@pytest.fixture
async def stack(tmp_path, ids):
    st = Stack()
    st.ids = ids
    st.engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers=dict(BUILTIN_HANDLERS), connectors={},
                       pricing=Pricing.load(ROOT / "config/pricing.yaml"), retry_base_seconds=0.01)
    await st.engine.start()
    st.jobs = {}
    for name, (tenant, project) in {"A1": ("tA", "pA1"), "A2": ("tA", "pA2"), "B1": ("tB", "pB1")}.items():
        job, _ = await st.engine.create_job(goal_text=f"job {name}", client_request_id=f"req-{name}-0001",
                                            goal_spec={"job_type": "generic", "objective": name})
        await st.engine.submit_external_event(job_id=job, event_kind="document_uploaded", dedupe_key="a1", payload={"kind": "doc"},
                                              artifacts=[{"logical_name": "quote:V-A", "kind": "SOURCE_PDF", "mime_type": "application/pdf",
                                                          "content_b64": base64.b64encode((RENDERED / "quote_VA_northline.pdf").read_bytes()).decode(),
                                                          "revision": "A"}])
        await st.engine.submit_plan(job, {"nodes": [{"id": "gate", "type": "hitl.approval", "params": {"title": f"Approve {name}"}}], "edges": []})
        ids.store.register_resource("job", job, tenant, project)
        st.jobs[name] = job
    await st.engine.run_until_quiescent()
    server = build_server(st.engine, templates={}, servers_cfg=[])
    inner = mount_api(server.streamable_http_app(host="127.0.0.1"), build_api(st.engine, server))
    st.budgets = Budgets(ids.store, clock=ids.clock)
    st.app = IdentityAuth(inner, store=ids.store, authorizer=ids.az, budgets=st.budgets,
                          scope_resolver=engine_scope_resolver(ids.store, st.engine), static_token="local-dev-token",
                          allow_static_token=False)
    st.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=st.app), base_url="http://t", timeout=20)
    yield st
    await st.http.aclose()
    await st.engine.close()


async def open_ticket(st: Stack, name: str, who) -> dict:
    r = await st.http.get(f"/api/jobs/{st.jobs[name]}/hitl", headers=hdr(who[1]))
    assert r.status_code == 200, r.text
    return next(t for t in r.json()["tickets"] if t["status"] == "OPEN")


async def test_delegation_never_grants_project_approval_permission_or_trusts_claimed_actor(stack):
    from amber_harness.approval_policy import parse
    from amber_harness.clock import SimClock

    ids, eng, http = stack.ids, stack.engine, stack.http
    eng.clock = SimClock()
    backup = f"user:{ids.alice[0]}"  # only an operator in A1: assignment must not grant approve_action
    eng.approval_delegation = parse({"enabled": True, "timeout_hours": 48, "backup_approver": backup})
    job, _ = await eng.create_job(goal_text="scoped delegation", client_request_id="scoped-delegation",
                                   goal_spec={"job_type": "generic", "objective": "scoped delegation"})
    ids.store.register_resource("job", job, "tA", "pA1")
    await eng.submit_plan(job, {"nodes": [{"id": "gate", "type": "hitl.approval",
                                          "params": {"title": "Scoped approval"}}], "edges": []})
    await eng.run_until_quiescent()
    primary = (await eng.job_state(job))["open_hitl"][0]
    eng.clock.advance(hours=48)

    async def decide(ticket, who):
        return await http.post(f"/api/hitl/{ticket['hitl_id']}/resolve", headers=hdr(who[1]),
                               json={"decision": "approve", "decision_nonce": ticket["decision_nonce"],
                                     "resolved_by": backup})  # must be replaced with the authenticated actor

    assert (await decide(primary, ids.amy)).status_code == 409  # closed window, even before expiration is processed
    await eng.run_until_quiescent()
    delegated = (await eng.job_state(job))["open_hitl"][0]
    assert delegated["hitl_id"] != primary["hitl_id"]
    assert (await decide(primary, ids.amy)).status_code == 409  # expired primary cannot be revived
    assert (await decide(delegated, ids.alice)).status_code == 403  # assignment cannot override RBAC
    assert (await decide(delegated, ids.bob)).status_code == 404  # other tenant
    spoofed = await decide(delegated, ids.amy)
    assert spoofed.status_code == 409 and "was delegated to" in spoofed.text  # authorized, but not the assignee
    assert (await eng.job_state(job))["open_hitl"][0]["hitl_id"] == delegated["hitl_id"]
    ids.store.grant("tA", ids.alice[0], "pA1", Role.APPROVER)
    accepted = await decide(delegated, ids.alice)
    assert accepted.status_code == 200, accepted.text
    await eng.run_until_quiescent()
    assert (await eng.job_state(job))["status"] == "SUCCEEDED"


async def test_static_bearer_is_off_by_default_and_works_only_when_explicitly_enabled(stack):
    r = await stack.http.get("/api/jobs", headers=hdr("local-dev-token"))
    assert r.status_code == 401  # IdentityAuth ignores the legacy token unless allow_static_token
    legacy = IdentityAuth(stack.app.app, store=stack.ids.store, authorizer=stack.ids.az, static_token="local-dev-token",
                          allow_static_token=True)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=legacy), base_url="http://t") as c:
        r = await c.get("/api/jobs", headers=hdr("local-dev-token"))
        assert r.status_code == 200 and len(r.json()["jobs"]) == 3  # round-1 behaviour: sees everything
        assert (await c.get("/api/economics", headers=hdr("local-dev-token"))).status_code == 200
        assert (await c.get("/api/jobs")).status_code == 401


async def test_two_tenants_two_projects_cannot_read_search_or_list_across_boundaries(stack):
    ids, jobs = stack.ids, stack.jobs
    assert (await stack.http.get("/api/jobs")).status_code == 401
    amy_jobs = (await stack.http.get("/api/jobs", headers=hdr(ids.amy[1]))).json()["jobs"]
    assert [j["job_id"] for j in amy_jobs] == [jobs["A1"]]  # A2 (same tenant, no membership) and B1 are invisible
    root_jobs = (await stack.http.get("/api/jobs", headers=hdr(ids.root_a[1]))).json()["jobs"]
    assert sorted(j["job_id"] for j in root_jobs) == sorted([jobs["A1"], jobs["A2"]])
    assert [j["job_id"] for j in (await stack.http.get("/api/jobs", headers=hdr(ids.bob[1]))).json()["jobs"]] == [jobs["B1"]]
    art = (await stack.http.get(f"/api/jobs/{jobs['A1']}/artifacts", headers=hdr(ids.amy[1]))).json()
    art_id = next(a["artifact_id"] for a in (art["artifacts"] if "artifacts" in art else art) if a.get("job_id") == jobs["A1"])
    for sub in ("", "/dag", "/events", "/hitl", "/ledger", "/artifacts", "/citations", "/telemetry", "/reports/bid_tab"):
        r = await stack.http.get(f"/api/jobs/{jobs['A1']}{sub}", headers=hdr(ids.bob[1]))
        assert r.status_code == 404, (sub, r.text)  # uniform 404: no existence oracle
        r = await stack.http.get(f"/api/jobs/{jobs['A1']}{sub}", headers=hdr(ids.amy[1]))
        assert r.status_code not in (401, 403, 404) or sub == "/reports/bid_tab", sub
    assert (await stack.http.get(f"/api/artifacts/{art_id}/blob", headers=hdr(ids.bob[1]))).status_code == 404  # indirect artifact path
    assert (await stack.http.get(f"/api/artifacts/{art_id}/blob", headers=hdr(ids.amy[1]))).status_code == 200
    assert (await stack.http.get(f"/api/jobs/{jobs['A2']}/dag", headers=hdr(ids.amy[1]))).status_code == 403  # same tenant, other project
    assert (await stack.http.get("/api/economics", headers=hdr(ids.bob[1]))).status_code == 403  # global aggregate
    assert (await stack.http.get("/api/nope", headers=hdr(ids.root_a[1]))).status_code == 403  # unknown routes fail closed


async def test_rbac_on_writes_and_no_cross_tenant_approval_or_event_injection(stack):
    ids, jobs, http = stack.ids, stack.jobs, stack.http
    ticket = await open_ticket(stack, "A1", ids.amy)
    body = {"decision_nonce": ticket["decision_nonce"], "decision": "approve", "resolved_by": "ceo@evil.example"}
    path = f"/api/hitl/{ticket['hitl_id']}/resolve"
    before = await stack.engine.store.read(lambda c: c.execute("SELECT COUNT(*) FROM event_log").fetchone()[0])

    assert (await http.post(path, headers=hdr(ids.alice[1]), json=body)).status_code == 403  # operator
    assert (await http.post(path, headers=hdr(ids.audrey[1]), json=body)).status_code == 403  # auditor
    assert (await http.post(path, headers=hdr(ids.bob[1]), json=body)).status_code == 404  # other tenant
    assert (await http.post(f"/api/jobs/{jobs['A1']}/external-events", headers=hdr(ids.bob[1]),
                            json={"event_kind": "document_uploaded", "dedupe_key": "inj", "payload": {}})).status_code == 404
    assert (await http.post(f"/api/jobs/{jobs['A1']}/external-events", headers=hdr(ids.audrey[1]),
                            json={"event_kind": "document_uploaded", "dedupe_key": "inj", "payload": {}})).status_code == 403
    assert (await http.post(f"/api/jobs/{jobs['A1']}/steer", headers=hdr(ids.audrey[1]), json={"instruction": "x"})).status_code == 403
    assert await stack.engine.store.read(lambda c: c.execute("SELECT COUNT(*) FROM event_log").fetchone()[0]) == before  # nothing leaked in
    assert await stack.engine.store.read(lambda c: c.execute("SELECT status FROM hitl_requests WHERE hitl_id=?", (ticket["hitl_id"],)).fetchone()[0]) == "OPEN"

    r = await http.post(path, headers=hdr(ids.amy[1]), json=body)  # approver: allowed; attribution is the credential, not the body
    assert r.status_code == 200, r.text
    resolved_by = await stack.engine.store.read(lambda c: c.execute("SELECT resolved_by FROM hitl_requests WHERE hitl_id=?", (ticket["hitl_id"],)).fetchone()[0])
    assert resolved_by == f"user:{ids.amy[0]}" != body["resolved_by"]
    denied = [r for r in ids.store.audit_rows("tA") if r["outcome"] == "403" or r["action"] == "http.denied"]
    assert denied and {r["actor"] for r in ids.store.audit_rows("tA")} <= {f"user:{u[0]}" for u in (ids.alice, ids.amy, ids.audrey, ids.pm, ids.root_a)}


async def test_rate_limit_returns_429_per_tenant_and_alerts(stack):
    ids = stack.ids
    limited = IdentityAuth(stack.app.app, store=ids.store, authorizer=ids.az, budgets=stack.budgets,
                           scope_resolver=stack.app.scope_resolver, rate_limit_per_minute=3)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=limited), base_url="http://t") as c:
        codes = [(await c.get("/api/jobs", headers=hdr(ids.amy[1]))).status_code for _ in range(5)]
        assert codes == [200, 200, 200, 429, 429]
        assert (await c.get("/api/jobs", headers=hdr(ids.bob[1]))).status_code == 200  # other tenant has its own window
    assert [a["code"] for a in stack.budgets.alerts("tA")].count("RATE_LIMIT_EXCEEDED") == 2


# ---------------------------------------------------------------------------------------- MCP JSON-RPC path
async def test_mcp_tool_calls_are_rbac_scoped_actor_stamped_and_created_jobs_are_registered(ids):
    seen: list[dict] = []

    async def mcp_stub(scope: Scope, receive: Receive, send: Send) -> None:
        msg = await receive()
        body = json.loads(msg["body"]) if msg.get("body") else {}
        seen.append(body)
        out = {"result": {"structuredContent": {"result": {"job_id": "job_new_1"}}}}
        await JSONResponse(out)(scope, receive, send)

    app = IdentityAuth(mcp_stub, store=ids.store, authorizer=ids.az)
    ids.store.register_resource("job", "job_a1", "tA", "pA1")
    ids.store.register_resource("job", "job_b1", "tB", "pB1")

    def call(name: str, **args) -> dict:
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}

    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
        async def post(who, payload, **h):
            return await c.post("/mcp", headers={**hdr(who[1]), **h}, json=payload)

        assert (await post(ids.alice, call("resolve_hitl_approval", hitl_id="h1"))).status_code == 404  # unknown ticket (fail closed)
        assert (await post(ids.bob, call("get_job_state", job_id="job_a1"))).status_code == 404
        assert (await post(ids.audrey, call("steer_job", job_id="job_a1", instruction="x"))).status_code == 403
        assert (await post(ids.alice, call("not_a_tool"))).status_code == 403
        assert (await post(ids.audrey, call("get_job_state", job_id="job_a1"))).status_code == 200
        assert not [s for s in seen if s["params"]["name"] in ("not_a_tool", "steer_job")]
        r = await post(ids.alice, call("steer_job", job_id="job_a1", instruction="x", requested_by="ceo"))
        assert r.status_code == 200 and seen[-1]["params"]["arguments"]["requested_by"] == f"user:{ids.alice[0]}"
        # batches cannot smuggle a forbidden call behind an allowed one
        r = await post(ids.audrey, [call("get_job_state", job_id="job_a1"), call("steer_job", job_id="job_a1", instruction="x")])
        assert r.status_code == 403
        # job creation needs update_record in an owned project and registers the new job under that scope
        assert (await post(ids.alice, call("create_procurement_job", goal="g"), **{"X-Amber-Project": "pB1"})).status_code == 404
        assert (await post(ids.audrey, call("create_procurement_job", goal="g"), **{"X-Amber-Project": "pA1"})).status_code == 403
        assert (await post(ids.alice, call("create_procurement_job", goal="g"), **{"X-Amber-Project": "pA1"})).status_code == 200
    assert tuple(ids.store.resource_scope("job", "job_new_1")) == ("tA", "pA1")


# ------------------------------------------------------------------------------- revoked credential end-to-end
async def test_revoked_api_key_is_rejected_on_the_wire_without_affecting_other_users(stack):
    ids = stack.ids
    assert (await stack.http.get("/api/jobs", headers=hdr(ids.amy[1]))).status_code == 200
    ids.store.revoke_api_key(ids.amy[1][3:].partition(".")[0])
    assert (await stack.http.get("/api/jobs", headers=hdr(ids.amy[1]))).status_code == 401
    assert (await stack.http.get("/api/jobs", headers=hdr(ids.pm[1]))).status_code == 200


async def test_assistant_scopes_before_model_and_does_not_expose_review_nonces(stack, monkeypatch):
    """Real auth/REST/engine path; capture only the model boundary to prove what could leave the server."""
    import amberd.assistant_api as assistant
    seen = []
    async def capture(message, history, context):
        seen.append(context)
        return {"text": "Current authorized records", "sections": [], "action_ids": [a["id"] for a in context["actions"]], "follow_ups": [], "provider": "test"}
    monkeypatch.setattr(assistant, "generate_reply", capture)
    for who, expected in ((stack.ids.amy, {stack.jobs["A1"]}), (stack.ids.bob, {stack.jobs["B1"]}), (stack.ids.root_a, {stack.jobs["A1"], stack.jobs["A2"]})):
        brief = await stack.http.get('/api/assistant/brief', headers=hdr(who[1]))
        assert brief.status_code == 200, brief.text
        assert {j['job_id'] for j in brief.json()['jobs']} == expected
        assert 'decision_nonce' not in brief.text
        reply = await stack.http.post('/api/assistant/chat', headers=hdr(who[1]), json={'message': 'Explain it to me'})
        assert reply.status_code == 200, reply.text
        assert {j['job_id'] for j in seen[-1]['jobs']} == expected
        assert set(seen[-1]['details']) <= expected
        assert 'decision_nonce' not in json.dumps(seen[-1])
    n = len(seen)
    for job in (stack.jobs['A2'], stack.jobs['B1']):
        r = await stack.http.post('/api/assistant/chat', headers=hdr(stack.ids.amy[1]), json={'message': 'Explain it', 'page_context': {'job_id': job}})
        assert r.status_code == 404, r.text
    assert len(seen) == n
    assert (await stack.http.post('/api/assistant/chat', json={'message': 'Explain it'})).status_code == 401


async def test_assistant_legacy_access_and_stale_action_recheck(stack, monkeypatch):
    import amberd.assistant_api as assistant
    # Wire identity_store as the production CLI does; legacy auth is explicitly allowed here.
    server = build_server(stack.engine, templates={}, servers_cfg=[])
    inner = mount_api(server.streamable_http_app(host='127.0.0.1'), build_api(stack.engine, server, identity_store=stack.ids.store))
    app = IdentityAuth(inner, store=stack.ids.store, authorizer=stack.ids.az, static_token='local-dev-token', allow_static_token=True)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url='http://t') as c:
        brief = await c.get('/api/assistant/brief', headers=hdr('local-dev-token'))
        assert brief.status_code == 200, brief.text
        assert len(brief.json()['jobs']) == 3
    async def resolving_provider(message, history, context):
        action = next(a for a in context['actions'] if a['kind'] == 'review_request')
        # Exercise a real concurrent resolution while an answer is being generated.
        ticket = await open_ticket(stack, 'A1', stack.ids.amy)
        r = await stack.http.post(f"/api/hitl/{ticket['hitl_id']}/resolve", headers=hdr(stack.ids.amy[1]), json={'decision_nonce':ticket['decision_nonce'],'decision':'approve','resolved_by':'ignored'})
        assert r.status_code == 200, r.text
        return {'text':'Review summary','sections':[],'action_ids':[action['id']],'follow_ups':[],'provider':'test'}
    monkeypatch.setattr(assistant, 'generate_reply', resolving_provider)
    response = await stack.http.post('/api/assistant/chat', headers=hdr(stack.ids.amy[1]), json={'message':'Explain this request','page_context':{'job_id':stack.jobs['A1']}})
    assert response.status_code == 200, response.text
    assert response.json()['actions'] == []  # an already-resolved review cannot be resurrected by a slow reply
