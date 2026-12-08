"""amberd: the one process that owns harness.db (inbound MCP server + scheduler).

    amberd serve --db var/harness.db --mail-db var/mail.db --config config --port 8700
    amberd serve --transport stdio ...      # Claude Desktop

All logging goes to stderr (E-47: stdout belongs to the stdio transport).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure
from amber_harness import approval_policy
from amber_harness.clock import FileClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import (
    PROCUREMENT_SERVERS, ContractMismatch, McpEndpoint, McpLedgeredConnector, McpScheduleConnector,
    endpoints_from_config, outbound_handlers,
)
from amber_harness.submittal_nodes import McpErpSubmittalConnector
from amber_harness.price_sync import AutoPriceCatalog
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amber_harness.templates import load_templates

from amberd.server import build_server, load_servers_cfg
from amberd.production import Operations, ProductionBoundary, ProductionError, Profile, add_user, bootstrap, deactivate_user, issue_key, revoke_key, validate

log = logging.getLogger("amberd")


def standalone_mail(mail_db: str, erp_db: str | None, *, eval_fixtures: bool = False):
    """The standalone (no ``mcp-email`` endpoint) mail connector, behind the same ERP-directory recipient guard as the
    connected email server, fail-closed: with no ``erp_db`` every send is refused. ``eval_fixtures`` alone keeps the
    bare sandbox mail (its templates address ``.invalid`` placeholders) and is never the default (R-25)."""
    mail = SandboxMail(mail_db)
    if eval_fixtures and not erp_db:
        log.warning("amberd standalone mail is UNGUARDED: --eval-fixtures without --erp-db")
        return mail
    from mcp_email.guard import GuardedMail, RecipientPolicy  # one enforcement point with the connected server

    class _DenyAll(RecipientPolicy):
        def check(self, to_addrs: list[str]) -> list[str]:
            raise ToolFailure("INVALID_INPUT", "RECIPIENT_NOT_AN_ERP_VENDOR: standalone amberd has no --erp-db; "
                                               f"refusing to send to {to_addrs}")

    return GuardedMail(mail, RecipientPolicy(erp_db) if erp_db else _DenyAll(None))


def install_identity(engine: Engine, environ: Mapping[str, str] | None = None) -> Any:
    """#54: with ``AMBER_IDENTITY_DB`` set, give the engine its E1 authority (per-actor RBAC + stored mandates for revisions
    and deferred plans), the model-budget guard (project budget + job cap) and the mandate gate in front of the email
    connector (checked again at every dispatch). Returns the mandate gate; with no identity configured it does nothing and
    returns None, so the unconfigured behavior is unchanged."""
    env = os.environ if environ is None else environ
    if not env.get("AMBER_IDENTITY_DB"):
        return None
    from amber_harness.authority_adapter import IdentityAuthority
    from amber_harness.budget_guard import BudgetGuard
    from amber_harness.outbound import ApprovedMailConnector, mandate_gate_from_env

    from amberd.identity.budgets import Budgets

    gate = mandate_gate_from_env(env)
    store = gate.store

    def scope_of_job(job_id: str) -> tuple[str, str] | None:
        row = store.resource_scope("job", job_id)
        return None if row is None else (row["tenant_id"], row["project_id"])

    engine.authority = IdentityAuthority(store, gate.authorizer)
    engine.budget_guard = BudgetGuard(engine, project=Budgets(store), scope_of_job=scope_of_job)
    inner = engine.connectors.get("email")
    if inner is not None and not isinstance(inner, ApprovedMailConnector):
        engine.connectors["email"] = ApprovedMailConnector(inner, engine, gate)
    return gate


async def serve(a: argparse.Namespace) -> None:
    profile = validate(a)
    cfg = Path(a.config)
    servers = load_servers_cfg(cfg / "servers.yaml")
    endpoints = endpoints_from_config(servers)

    async def pin(endpoint: McpEndpoint) -> bool:
        try:
            hashes = await endpoint.pin()
            log.info("Pinned %s (%d tools)", endpoint.server, len(hashes))
            return True
        except (ConnectorUnavailable, ContractMismatch) as exc:
            log.warning("Outbound MCP %s unavailable: %s", endpoint.server, exc)
            return False

    pinned = await asyncio.gather(*(pin(endpoint) for endpoint in endpoints.values()))
    if profile.enabled and not all(pinned):
        await asyncio.gather(*(endpoint.close() for endpoint in endpoints.values()))
        raise ProductionError("production startup refused: every enabled MCP service must pin its contract")
    store = HarnessStore(a.db, blob_dir=a.blob_dir)
    mail = None if "mcp-email" in endpoints else standalone_mail(a.mail_db, a.erp_db, eval_fixtures=a.eval_fixtures)
    connectors = {"email": mail if mail is not None else McpLedgeredConnector(endpoints["mcp-email"])}
    if "mcp-erp" in endpoints:
        connectors["erp"] = McpErpSubmittalConnector(endpoints["mcp-erp"])
    if "mcp-schedule" in endpoints:
        connectors["schedule"] = McpScheduleConnector(endpoints["mcp-schedule"])
    clock = FileClock(a.clock_file) if a.clock_file else None  # demo: another process advances "days" through the file
    auto_prices = AutoPriceCatalog(clock=clock)
    engine = Engine(store, handlers={**BUILTIN_HANDLERS, **outbound_handlers(endpoints)}, connectors=connectors,
                    clock=clock, pricing=Pricing.load(cfg / "pricing.yaml", automatic=auto_prices),
                    retry_base_seconds=a.retry_base_seconds)
    from amber_harness.story import StoryJournal
    engine.journal = StoryJournal.beside(a.db)  # sidecar for the judge-readable job story (restarts, duplicates, refusals)
    engine.approval_delegation = approval_policy.load(cfg / "policy.yaml")  # absent file/section = off
    identity_gate = install_identity(engine)
    if identity_gate is not None:
        log.warning("amberd identity wired: per-actor plan authority, mandate gate at dispatch, project model budgets")
    try:
        boot = await engine.start()
    except BaseException:
        await engine.close()
        await asyncio.gather(*(endpoint.close() for endpoint in endpoints.values()))
        if mail is not None:
            mail.close()
        if identity_gate is not None:
            identity_gate.store.close()
        log.warning("amberd shutdown complete")
        raise
    log.warning("amberd up: owner=%s reclaimed=%d verified_jobs=%d", engine.owner, len(boot["reclaimed"]),
                len(boot["verified_jobs"]))
    templates = load_templates(cfg / "templates")
    if not PROCUREMENT_SERVERS <= endpoints.keys():
        templates.pop("procure_package", None)
    server = build_server(engine, templates=templates, servers_cfg=servers, endpoints=endpoints,
                          allow_eval_fixtures=a.eval_fixtures)
    stop = asyncio.Event()
    runner = asyncio.create_task(engine.run_forever(stop), name="scheduler")
    try:
        if a.transport == "stdio":
            await server.run_stdio_async()
        else:
            await _serve_http(server, a.host, a.port, engine=engine, economics_dir=a.economics_dir,
                              scheduler=runner, endpoints=endpoints, profile=profile,
                              connectors_dir=str(Path(a.db).resolve().parent))
    finally:
        stop.set()
        await asyncio.wait([runner], timeout=5)
        if not runner.done():
            runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await engine.close()
        await asyncio.gather(*(endpoint.close() for endpoint in endpoints.values()))
        if mail is not None:
            mail.close()
        if identity_gate is not None:
            identity_gate.store.close()
        log.warning("amberd shutdown complete")


async def _serve_http(server, host: str, port: int, *, engine: Engine | None = None,
                      economics_dir: str | None = None, scheduler: asyncio.Task | None = None,
                      endpoints: dict[str, McpEndpoint] | None = None, profile: Profile | None = None,
                      connectors_dir: str | None = None) -> None:
    """Serve Streamable HTTP (+ the Mission Control ``/api`` read API), behind static bearer auth when AMBER_TOKEN is set."""
    import uvicorn

    from amberd.auth import BearerAuth, token_from_env
    from amberd.rest import build_api, mount_api

    token = token_from_env(os.environ)
    app = server.streamable_http_app(host=host)
    from amberd.auth import identity_auth_from_env  # enterprise path: opt-in via AMBER_IDENTITY_DB (issue #35)

    id_store = vault = None
    if os.environ.get("AMBER_IDENTITY_DB"):  # E8 (#42): the workspace API shares the identity store (+ vault if keyed)
        from amberd.identity.store import IdentityStore
        from amberd.identity.vault import Keyring, Vault

        id_store = IdentityStore(os.environ["AMBER_IDENTITY_DB"])
        if os.environ.get("AMBER_VAULT_KEYS"):
            vault = Vault(id_store, Keyring.from_env(os.environ))
    operations = None
    api_app = None
    if engine is not None:
        operations = Operations(engine, scheduler, endpoints or {}, profile or Profile(False))
        engine.operations = operations
        api_app = build_api(engine, server, economics_dir=economics_dir, identity_store=id_store, vault=vault,
                            connectors_dir=connectors_dir)
        app = mount_api(app, api_app)

    identity_app = identity_auth_from_env(app, os.environ, engine, store=id_store)
    if identity_app is not None:
        app = identity_app
        log.warning("amberd HTTP auth enabled: tenant/project identity + RBAC")
    elif token is None:
        log.warning("amberd HTTP auth disabled: AMBER_TOKEN is unset (local open mode)")
    else:
        app = BearerAuth(app, token)
        log.warning("amberd HTTP auth enabled: static bearer token required")
    if operations is not None:
        app = ProductionBoundary(app, operations)
    if profile and profile.enabled:
        from starlette.middleware.trustedhost import TrustedHostMiddleware
        from urllib.parse import urlsplit

        app = TrustedHostMiddleware(app, allowed_hosts=[urlsplit(profile.origin).hostname, "127.0.0.1", "localhost", "[::1]"],
                                    www_redirect=False)
    class ManagedServer(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            # Uvicorn re-sends captured signals on exit. Own them here so outer engine cleanup always runs.
            yield

    http = ManagedServer(uvicorn.Config(app, host=host, port=port, log_level="warning", proxy_headers=False,
                                         timeout_graceful_shutdown=20))
    loop = asyncio.get_running_loop()
    old_signals: dict[Any, Any] = {}

    def request_stop() -> None:
        if operations is not None:
            operations.stopping = True
        http.should_exit = True

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_signals[sig] = signal.getsignal(sig)
            try:
                loop.add_signal_handler(sig, request_stop)
            except NotImplementedError:  # Windows proactor loop
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(request_stop))
    http_task = asyncio.create_task(http.serve(), name="http-server")
    try:
        if scheduler is None:
            await http_task
        else:
            done, _ = await asyncio.wait([http_task, scheduler], return_when=asyncio.FIRST_COMPLETED)
            if scheduler in done and not http_task.done():
                http.should_exit = True
                await http_task
                raise RuntimeError("scheduler stopped; refusing to serve an inactive agent")
            await http_task
    finally:
        if operations is not None:
            operations.stopping = True
        if not http_task.done():
            http.should_exit = True
            try:
                await asyncio.wait_for(http_task, 25)
            except TimeoutError:
                http_task.cancel()
                await asyncio.gather(http_task, return_exceptions=True)
        if id_store is not None:
            id_store.close()
        if api_app is not None:
            api_app.state.api.close()
        for sig, previous in old_signals.items():
            loop.remove_signal_handler(sig)
            signal.signal(sig, previous)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="amberd")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bootstrap", help="Create a private installation and an expiring administrator credential")
    b.add_argument("--state-dir", required=True)
    b.add_argument("--secrets-dir", help="Private directory outside state; default is a sibling named <state>-secrets")
    b.add_argument("--tenant-name", required=True)
    b.add_argument("--project-name", required=True)
    b.add_argument("--admin-subject", required=True)
    b.add_argument("--public-url", required=True)
    key = sub.add_parser("issue-key", help="Issue an expiring credential for an existing user through local administration")
    key.add_argument("--identity-db", required=True)
    key.add_argument("--tenant-id", required=True)
    key.add_argument("--user-id", required=True)
    key.add_argument("--out", required=True)
    key.add_argument("--ttl-days", type=float, default=30)
    revoke = sub.add_parser("revoke-key", help="Revoke a credential by its nonsecret key ID")
    revoke.add_argument("--identity-db", required=True)
    revoke.add_argument("--key-id", required=True)
    user = sub.add_parser("add-user", help="Provision a project-scoped user and private expiring credential")
    user.add_argument("--identity-db", required=True)
    user.add_argument("--tenant-id", required=True)
    user.add_argument("--project-id", required=True)
    user.add_argument("--subject", required=True)
    user.add_argument("--role", choices=["admin", "project_manager", "operator", "approver", "auditor"], required=True)
    user.add_argument("--out", required=True)
    user.add_argument("--ttl-days", type=float, default=30)
    inactive = sub.add_parser("deactivate-user", help="Disable a user and all of their credentials")
    inactive.add_argument("--identity-db", required=True)
    inactive.add_argument("--tenant-id", required=True)
    inactive.add_argument("--user-id", required=True)
    check = sub.add_parser("check", help="Validate production settings without binding or changing state")
    check.add_argument("--db", required=True)
    check.add_argument("--blob-dir", required=True)
    check.add_argument("--config", default="config")
    check.add_argument("--mail-db")
    s = sub.add_parser("serve")
    s.add_argument("--db", default="var/harness.db")
    s.add_argument("--blob-dir", help="Blob directory shared by the configured MCP servers")
    s.add_argument("--mail-db", default="var/mail.db")
    s.add_argument("--erp-db", help="ERP db whose vendors/project_parties are the only allowed standalone mail recipients")
    s.add_argument("--eval-fixtures", action="store_true",
                   help="EVAL ONLY: admit the rfq_round fixture job type (and, without --erp-db, unguarded sandbox mail)")
    s.add_argument("--config", default="config")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8700)
    s.add_argument("--transport", choices=["http", "stdio"], default="http")
    s.add_argument("--economics-dir", default="var/economics", help="Directory of T-17 <run>/report.json files for /api/economics/report")
    s.add_argument("--retry-base-seconds", type=float, default=2.0)
    s.add_argument("--clock-file", help="DEMO/EVAL: a JSON file ({\"offset_seconds\": N} or {\"now\": iso}) that sets the engine"
                                        " clock, advanced by scripts/demo.py /demo/advance. Default: the system clock")
    a = p.parse_args(argv)
    try:
        if a.cmd == "bootstrap":
            result = bootstrap(a.state_dir, tenant_name=a.tenant_name, project_name=a.project_name,
                               admin_subject=a.admin_subject, url=a.public_url, secrets_dir=a.secrets_dir)
            sys.stdout.write(json.dumps(result) + "\n")
        elif a.cmd == "issue-key":
            sys.stdout.write(json.dumps(issue_key(a.identity_db, a.tenant_id, a.user_id, a.out, a.ttl_days)) + "\n")
        elif a.cmd == "revoke-key":
            sys.stdout.write(json.dumps(revoke_key(a.identity_db, a.key_id)) + "\n")
        elif a.cmd == "add-user":
            sys.stdout.write(json.dumps(add_user(a.identity_db, a.tenant_id, a.project_id, a.subject, a.role, a.out, a.ttl_days)) + "\n")
        elif a.cmd == "deactivate-user":
            sys.stdout.write(json.dumps(deactivate_user(a.identity_db, a.tenant_id, a.user_id)) + "\n")
        elif a.cmd == "check":
            # Check always validates a production profile, even if a shell forgot AMBER_ENV.
            profile = validate(a, {**os.environ, "AMBER_ENV": "production"})
            sys.stdout.write(json.dumps({"ok": True, "profile": "production", "required_servers": sorted(profile.required_servers)}) + "\n")
        else:
            asyncio.run(serve(a))
    except ProductionError as exc:
        sys.stderr.write(json.dumps({"ok": False, "error": "PRODUCTION_CONFIG", "message": str(exc)}) + "\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
