"""OIDC JWT verification, SAML assertion verification (pinned certificate, strict XML-DSig subset) and SCIM sync.

No network I/O lives here: the JWKS is obtained through an injected ``fetch_jwks`` callable and the SAML signing
certificate is pinned from metadata the operator supplies. The tenant of a token is derived from the trusted issuer
configuration, never from a claim. Users must be pre-provisioned (SCIM); there is no just-in-time creation.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import jwt
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from lxml import etree

from amberd.identity.models import AuthError, Principal, Role
from amberd.identity.store import IdentityStore

OIDC_ALGORITHMS = ["RS256", "ES256"]  # never HS* (key confusion) and never "none"


@dataclass(frozen=True)
class VerifiedClaims:
    subject: str
    issuer: str
    attributes: dict[str, Any]


@dataclass(frozen=True)
class IssuerConfig:
    issuer: str
    audience: str
    tenant_id: str  # trusted mapping issuer -> tenant


class OidcVerifier:
    """Verifies RS256/ES256 JWTs: signature via cached JWKS, exp, iss, aud, and (if supplied) nonce."""

    def __init__(self, config: IssuerConfig, fetch_jwks: Callable[[], dict], *, ttl_seconds: float = 300.0,
                 min_refresh_seconds: float = 10.0, leeway: float = 30.0, clock: Callable[[], float] = time.time) -> None:
        self.config, self._fetch, self.ttl, self.min_refresh = config, fetch_jwks, ttl_seconds, min_refresh_seconds
        self.leeway, self.clock = leeway, clock
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self.fetch_count = 0

    def _refresh(self) -> None:
        self._keys = {k.key_id: k for k in jwt.PyJWKSet.from_dict(self._fetch()).keys if k.key_id}
        self._fetched_at = self.clock()
        self.fetch_count += 1

    def _key_for(self, kid: str | None) -> Any:
        now = self.clock()
        if self._fetched_at is None or now - self._fetched_at > self.ttl:
            self._refresh()
        if kid not in self._keys and now - (self._fetched_at or 0) >= self.min_refresh:  # key rollover, rate-limited
            self._refresh()
        if kid is None or kid not in self._keys:
            raise AuthError("unknown signing key")
        return self._keys[kid].key

    def verify(self, token: str, *, nonce: str | None = None) -> VerifiedClaims:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in OIDC_ALGORITHMS:
                raise AuthError(f"disallowed alg {header.get('alg')!r}")
            claims = jwt.decode(token, self._key_for(header.get("kid")), algorithms=OIDC_ALGORITHMS,
                                audience=self.config.audience, issuer=self.config.issuer, leeway=self.leeway,
                                options={"require": ["exp", "iss", "aud", "sub"]})
        except jwt.PyJWTError as exc:
            raise AuthError(f"invalid token: {type(exc).__name__}") from None
        if nonce is not None and claims.get("nonce") != nonce:
            raise AuthError("nonce mismatch")
        return VerifiedClaims(claims["sub"], claims["iss"], claims)


def principal_for(store: IdentityStore, tenant_id: str, claims: VerifiedClaims, method: str) -> Principal:
    user = store.find_user(tenant_id, claims.subject)
    if user is None or not user["active"]:
        raise AuthError("user is not provisioned or is deactivated")
    return Principal(actor=f"user:{user['user_id']}", tenant_id=tenant_id, user_id=user["user_id"], auth_method=method)


# ----------------------------------------------------------------------------------------------------- SAML
NS = {"saml": "urn:oasis:names:tc:SAML:2.0:assertion", "ds": "http://www.w3.org/2000/09/xmldsig#"}
EXC_C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"


class SamlVerifier(Protocol):
    def verify(self, saml_xml: bytes, *, expected_request_id: str | None = None) -> VerifiedClaims: ...


def _t(el: etree._Element | None, what: str) -> str:
    if el is None or not (el.text or "").strip():
        raise AuthError(f"SAML: missing {what}")
    return el.text.strip()


def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class PinnedCertSamlVerifier:
    """One signed ``Assertion`` (enveloped RSA-SHA256, exclusive c14n, one same-document Reference) verified against
    the IdP certificate pinned from metadata. KeyInfo inside the document is ignored. Rejects DTDs, duplicate IDs,
    multiple assertions (signature-wrapping), unsigned assertions, wrong issuer/audience and expired/not-yet-valid."""

    def __init__(self, *, idp_entity_id: str, sp_entity_id: str, idp_cert_pem: bytes, tenant_id: str,
                 leeway: float = 30.0, clock: Callable[[], float] = time.time) -> None:
        self.idp, self.sp, self.tenant_id, self.leeway, self.clock = idp_entity_id, sp_entity_id, tenant_id, leeway, clock
        self._pub = x509.load_pem_x509_certificate(idp_cert_pem).public_key()

    def verify(self, saml_xml: bytes, *, expected_request_id: str | None = None) -> VerifiedClaims:
        try:
            parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False, huge_tree=False)
            root = etree.fromstring(saml_xml, parser)
        except etree.XMLSyntaxError:
            raise AuthError("SAML: malformed XML") from None
        if root.getroottree().docinfo.doctype:
            raise AuthError("SAML: DTD not allowed")
        assertions = root.xpath("//saml:Assertion", namespaces=NS)
        if len(assertions) != 1:
            raise AuthError("SAML: exactly one Assertion required")
        a = assertions[0]
        aid = a.get("ID")
        if not aid or len(root.xpath("//*[@ID=$i]", i=aid)) != 1:
            raise AuthError("SAML: missing or duplicate assertion ID")
        sigs = a.findall("ds:Signature", NS)
        if len(sigs) != 1 or len(root.xpath("//ds:Signature", namespaces=NS)) != 1:
            raise AuthError("SAML: assertion must carry exactly one enveloped signature")
        self._verify_signature(a, sigs[0], aid)
        issuer = _t(a.find("saml:Issuer", NS), "Issuer")
        if issuer != self.idp:
            raise AuthError("SAML: wrong issuer")
        cond = a.find("saml:Conditions", NS)
        if cond is None or cond.get("NotOnOrAfter") is None:
            raise AuthError("SAML: Conditions/NotOnOrAfter required")
        now = self.clock()
        if cond.get("NotBefore") and now + self.leeway < _ts(cond.get("NotBefore")):
            raise AuthError("SAML: assertion not yet valid")
        if now - self.leeway >= _ts(cond.get("NotOnOrAfter")):
            raise AuthError("SAML: assertion expired")
        audiences = [x.text.strip() for x in cond.findall("saml:AudienceRestriction/saml:Audience", NS) if x.text]
        if self.sp not in audiences:
            raise AuthError("SAML: audience mismatch")
        if expected_request_id is not None:
            scd = a.find("saml:Subject/saml:SubjectConfirmation/saml:SubjectConfirmationData", NS)
            if scd is None or scd.get("InResponseTo") != expected_request_id:
                raise AuthError("SAML: InResponseTo mismatch")
        name_id = _t(a.find("saml:Subject/saml:NameID", NS), "NameID")
        attrs = {at.get("Name"): [v.text for v in at.findall("saml:AttributeValue", NS)]
                 for at in a.findall("saml:AttributeStatement/saml:Attribute", NS)}
        return VerifiedClaims(name_id, issuer, attrs)

    def _verify_signature(self, assertion: etree._Element, sig: etree._Element, aid: str) -> None:
        si = sig.find("ds:SignedInfo", NS)
        if si is None or si.find("ds:CanonicalizationMethod", NS).get("Algorithm") != EXC_C14N \
                or si.find("ds:SignatureMethod", NS).get("Algorithm") != RSA_SHA256:
            raise AuthError("SAML: unsupported signature/canonicalization algorithm")
        refs = si.findall("ds:Reference", NS)
        if len(refs) != 1 or refs[0].get("URI") != f"#{aid}":
            raise AuthError("SAML: reference must be exactly the assertion")
        ref = refs[0]
        transforms = [t.get("Algorithm") for t in ref.findall("ds:Transforms/ds:Transform", NS)]
        if set(transforms) - {ENVELOPED, EXC_C14N} or ENVELOPED not in transforms:
            raise AuthError("SAML: unsupported transforms")
        if ref.find("ds:DigestMethod", NS).get("Algorithm") != SHA256:
            raise AuthError("SAML: unsupported digest")
        unsigned = copy.deepcopy(assertion)
        unsigned.remove(unsigned.find("ds:Signature", NS))
        digest = base64.b64encode(hashlib.sha256(etree.tostring(unsigned, method="c14n", exclusive=True)).digest()).decode()
        if digest != _t(ref.find("ds:DigestValue", NS), "DigestValue"):
            raise AuthError("SAML: digest mismatch")
        try:
            self._pub.verify(base64.b64decode(_t(sig.find("ds:SignatureValue", NS), "SignatureValue")),
                             etree.tostring(si, method="c14n", exclusive=True), padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError):
            raise AuthError("SAML: bad signature") from None


# ----------------------------------------------------------------------------------------------------- SCIM
class ScimHandler:
    """SCIM 2.0 user/group sync for one tenant. ``group_roles`` maps a group displayName to (project_id, Role)."""

    def __init__(self, store: IdentityStore, tenant_id: str, group_roles: dict[str, tuple[str, Role]]) -> None:
        self.store, self.tenant_id, self.group_roles = store, tenant_id, group_roles

    def upsert_user(self, resource: dict) -> str:
        subject = resource.get("externalId") or resource.get("userName")
        if not subject:
            raise ValueError("SCIM user needs externalId or userName")
        emails = resource.get("emails") or [{}]
        user = self.store.find_user(self.tenant_id, subject)
        uid = user["user_id"] if user else self.store.create_user(self.tenant_id, subject, emails[0].get("value"))
        self.store.set_user_active(self.tenant_id, uid, bool(resource.get("active", True)))
        if not resource.get("active", True):
            self.store.revoke_grants(self.tenant_id, uid)
        return uid

    def deactivate_user(self, subject: str) -> None:
        user = self.store.find_user(self.tenant_id, subject)
        if user:
            self.store.set_user_active(self.tenant_id, user["user_id"], False)
            self.store.revoke_grants(self.tenant_id, user["user_id"])

    def sync_group(self, display_name: str, member_subjects: list[str]) -> None:
        """Replace the group's role grants: members gain the mapped role, previous members lose it. Unmapped groups are ignored."""
        if display_name not in self.group_roles:
            return
        project_id, role = self.group_roles[display_name]
        with self.store.lock:
            self.store.conn.execute("DELETE FROM memberships WHERE tenant_id=? AND project_id=? AND role=?",
                                    (self.tenant_id, project_id, role.value))
        for subject in member_subjects:
            user = self.store.find_user(self.tenant_id, subject)
            if user and user["active"]:
                self.store.grant(self.tenant_id, user["user_id"], project_id, role)
