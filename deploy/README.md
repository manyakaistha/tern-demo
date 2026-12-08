# Production deployment

This profile runs the existing single-owner SQLite architecture in one non-root container. The container starts only the four stateless local specialists (document parser, bid leveler, spec compliance, schedule risk), `amberd`, and an Nginx edge that serves the built Mission Control UI and proxies same-origin `/api`, `/mcp`, and health routes. Customer email, ERP, and schedule services must be configured as external MCP endpoints implementing the frozen contract. The local ERP and schedule commands seed synthetic scenario data, so the production supervisor never starts them. The demo/replay seed driver is not part of this service.

The image defaults to a non-serving preflight when `python deploy/runtime.py` is run with no argument. `serve` fails closed unless production identity, encryption key, public URL, rate limit, persistent state, and required MCP endpoints are configured. The image does not accept static `AMBER_TOKEN`, test fixtures, or injected clocks in production. Bootstrap supplies a first admin credential; install a real OIDC/TLS boundary and provision least-privilege users before exposing the service.

## Host setup

Use a dedicated Linux host or VM, Docker Engine with Compose v2, a host firewall, and a TLS reverse proxy. Create a persistent directory and bootstrap the tenant/project metadata there. The path must be identical inside the container so absolute paths in `secrets.env` stay valid:

```sh
export AMBER_STATE_DIR=/srv/amber/state
export AMBER_SECRETS_DIR=/srv/amber/secrets
mkdir -p "$AMBER_STATE_DIR"
install -d -m 700 "$AMBER_SECRETS_DIR"
uv run --all-packages amberd bootstrap \
  --state-dir "$AMBER_STATE_DIR" \
  --secrets-dir "$AMBER_SECRETS_DIR" \
  --tenant-name 'Example tenant' \
  --project-name 'Example project' \
  --admin-subject 'operator@example.org' \
  --public-url 'https://amber.example.org'
```

Bootstrap is for fresh state and secrets directories. It writes `identity.db`, `blobs/`, and `bootstrap.json` in state, plus `secrets.env` and `admin.key` in the separate secrets directory. `admin.key` is a bootstrap credential: use the supported flow to provision named operator keys, then move it to offline escrow and remove the host copy. Never put it in the image, UI bundle, command line, or source control.

Set the state directory owner for the container's fixed UID and make the mounted secret/config files readable only by the operator and container group as appropriate. Store these host paths in a root-owned deployment environment file, not the repo:

```sh
chown -R 10001:10001 "$AMBER_STATE_DIR"
chmod 700 "$AMBER_STATE_DIR"
install -d -m 750 -o root -g 10001 /etc/amber
cp deploy/servers.production.yaml.example /etc/amber/servers.yaml
chown root:10001 /etc/amber/servers.yaml "$AMBER_SECRETS_DIR/secrets.env"
chmod 640 /etc/amber/servers.yaml "$AMBER_SECRETS_DIR/secrets.env"
chown root:10001 "$AMBER_SECRETS_DIR"
chmod 750 "$AMBER_SECRETS_DIR"
```

Edit `/etc/amber/servers.yaml`. Replace the example URLs with real, trusted MCP service endpoints for `mcp-email`, `mcp-erp`, and `mcp-schedule`; confirm the contract pin succeeds. Each remote entry names a `bearer_token_env`. Put its token in the private secrets file as a JSON-quoted string value, using the host's secret manager; do not put credentials in endpoint URLs or source the file as shell code. Optional server rows may remain disabled. Do not enable a local or synthetic ERP, schedule, vault, or vendor-intel server.

Create `/etc/amber/amber-compose.env` with absolute paths:

```dotenv
AMBER_STATE_DIR=/srv/amber/state
AMBER_SECRETS_HOST_FILE=/srv/amber/secrets/secrets.env
AMBER_SERVERS_FILE=/etc/amber/servers.yaml
AMBER_BIND_ADDRESS=127.0.0.1
AMBER_HOST_PORT=8080
```

Run the read-only preflight and deploy:

```sh
set -a
. /etc/amber/amber-compose.env
set +a
export AMBER_SECRETS_FILE="$AMBER_SECRETS_HOST_FILE"
export AMBER_DEPLOY_SERVERS_FILE="$AMBER_SERVERS_FILE"
uv run --all-packages python scripts/deploy_check.py --config "$AMBER_SERVERS_FILE" --runtime
docker compose --env-file /etc/amber/amber-compose.env -f deploy/compose.yaml build
docker compose --env-file /etc/amber/amber-compose.env -f deploy/compose.yaml up -d
curl --fail http://127.0.0.1:8080/health/live
curl --fail http://127.0.0.1:8080/health/ready
```

For public access, use a TLS reverse proxy such as Caddy with [`Caddyfile.example`](Caddyfile.example). Keep the container port bound to loopback. Configure the proxy to preserve `Host`, set `X-Forwarded-Proto: https`, allow long-lived MCP requests and `/api/jobs/{id}/stream`, and apply request size/time limits suitable for document uploads. Do not publish port 8080 directly to the internet. Browser UI and API share one origin, avoiding CORS and compiled-in bearer secrets.

The local default `AMBER_PUBLIC_URL=http://127.0.0.1:...` is valid only for a loopback-only operator setup. Public deployment must use HTTPS and a TLS edge.

## Health and shutdown

`/health/live` reports process liveness; `/health/ready` reports readiness after startup checks. These routes return minimal status only and are unauthenticated for container probes. Operational diagnostics live under the authenticated admin API. The supervisor refuses startup if any required MCP endpoint cannot be pinned, or if a child process exits. Compose sends SIGTERM; the supervisor stops accepting edge traffic, asks amberd to stop and close its SQLite store, then stops local specialists. It waits up to 20 seconds and kills only processes that fail to exit during the 30-second Compose grace period.

Only the Nginx edge port is published. `amberd` and specialist servers bind to loopback inside the container; there is no sidecar network exposed to the host. Use one container replica per SQLite state directory. SQLite is not a multi-host shared-storage coordination mechanism.

## Backup

Stop the service for a consistent data backup; stopping also flushes SQLite WALs. Preserve the state directory as one unit, including identity, harness, connector state, blobs, and bootstrap metadata. The separate secrets directory stays outside this archive; back up vault-key material through the host's encrypted secret manager and keep `admin.key` in offline escrow only. A state backup without the matching vault key cannot decrypt stored credentials. Encrypt data backups at rest and test restores on an isolated host. Do not copy only `harness.db` while the process is running.

```sh
docker compose --env-file /etc/amber/amber-compose.env -f deploy/compose.yaml stop
tar --xattrs --acls -czf "/secure-backups/amber-$(date -u +%Y%m%dT%H%M%SZ).tar.gz" -C "$(dirname "$AMBER_STATE_DIR")" "$(basename "$AMBER_STATE_DIR")"
docker compose --env-file /etc/amber/amber-compose.env -f deploy/compose.yaml start
```

The repository has online backup/restore utilities, but the initial container runbook deliberately uses a stopped copy until the operator has validated the utility against this exact mounted layout. A restore is a separate state directory and must never overwrite a live database.

## Upgrade and rollback

Pin image tags to a reviewed commit or release; never use `latest`. Build first, inspect the lockfile/build provenance, back up, then recreate one instance. Database migrations are not automatically run by this image. Run the repository's migration/check tools as an explicit operator change after reading the migration plan; verify readiness and a read-only state/export check before directing traffic. Rollback is the prior image plus a compatible pre-upgrade backup. Do not downgrade a database after a migration unless the migration's rollback plan explicitly supports it.

## Reproducible checks

The CI workflow builds the Docker image, checks configuration policy, runs codegen/invariant lint and the production deployment behavior eval, then builds Mission Control. It does not call live model providers. A Docker daemon is required for the image-build step; local checks can still run without a daemon.
