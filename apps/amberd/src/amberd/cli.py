"""amberd: the one process that owns harness.db (inbound MCP server + scheduler).

    amberd serve --db var/harness.db --mail-db var/mail.db --config config --port 8700
    amberd serve --transport stdio ...      # Claude Desktop

All logging goes to stderr (E-47: stdout belongs to the stdio transport).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from amber_connectors_sdk.protocols import ConnectorUnavailable
from amber_connectors_sdk.sandbox_mail import SandboxMail
from amber_connectors_sdk.tools import ToolFailure
from amber_harness.clock import FileClock
from amber_harness.engine import Engine
from amber_harness.nodes import BUILTIN_HANDLERS
from amber_harness.outbound import (
    PROCUREMENT_SERVERS, ContractMismatch, McpEndpoint, McpLedgeredConnector, McpScheduleConnector,
    endpoints_from_config, outbound_handlers,
)
from amber_harness.submittal_nodes import McpErpSubmittalConnector
from amber_harness.store import HarnessStore
from amber_harness.telemetry import Pricing
from amber_harness.templates import load_templates

from amberd.server import build_server, load_servers_cfg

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
    cfg = Path(a.config)
    servers = load_servers_cfg(cfg / "servers.yaml")
    endpoints = endpoints_from_config(servers)

    async def pin(endpoint: McpEndpoint) -> None:
        try:
            hashes = await endpoint.pin()
            log.info("Pinned %s (%d tools)", endpoint.server, len(hashes))
        except (ConnectorUnavailable, ContractMismatch) as exc:
            log.warning("Outbound MCP %s unavailable: %s", endpoint.server, exc)

    await asyncio.gather(*(pin(endpoint) for endpoint in endpoints.values()))
    store = HarnessStore(a.db, blob_dir=a.blob_dir)
    mail = None if "mcp-email" in endpoints else standalone_mail(a.mail_db, a.erp_db, eval_fixtures=a.eval_fixtures)
    connectors = {"email": mail if mail is not None else McpLedgeredConnector(endpoints["mcp-email"])}
    if "mcp-erp" in endpoints:
        connectors["erp"] = McpErpSubmittalConnector(endpoints["mcp-erp"])
    if "mcp-schedule" in endpoints:
        connectors["schedule"] = McpScheduleConnector(endpoints["mcp-schedule"])
    clock = FileClock(a.clock_file) if a.clock_file else None  # demo: another process advances "days" through the file
    engine = Engine(store, handlers={**BUILTIN_HANDLERS, **outbound_handlers(endpoints)}, connectors=connectors,
                    clock=clock, pricing=Pricing.load(cfg / "pricing.yaml"), retry_base_seconds=a.retry_base_seconds)
    if install_identity(engine) is not None:
        log.warning("amberd identity wired: per-actor plan authority, mandate gate at dispatch, project model budgets")
    boot = await engine.start()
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
            await _serve_http(server, a.host, a.port, engine=engine, economics_dir=a.economics_dir)
    finally:
        stop.set()
        await asyncio.wait([runner], timeout=5)
        await engine.close()
        await asyncio.gather(*(endpoint.close() for endpoint in endpoints.values()))
        if mail is not None:
            mail.close()


async def _serve_http(server, host: str, port: int, *, engine: Engine | None = None,
                      economics_dir: str | None = None) -> None:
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
    if engine is not None:
        app = mount_api(app, build_api(engine, server, economics_dir=economics_dir, identity_store=id_store, vault=vault))

    identity_app = identity_auth_from_env(app, os.environ, engine, store=id_store)
    if identity_app is not None:
        app = identity_app
        log.warning("amberd HTTP auth enabled: tenant/project identity + RBAC")
    elif token is None:
        log.warning("amberd HTTP auth disabled: AMBER_TOKEN is unset (local open mode)")
    else:
        app = BearerAuth(app, token)
        log.warning("amberd HTTP auth enabled: static bearer token required")
    await uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning")).serve()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="amberd")
    sub = p.add_subparsers(dest="cmd", required=True)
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
    asyncio.run(serve(a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
