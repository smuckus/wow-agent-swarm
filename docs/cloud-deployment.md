# Independent Linux/cloud deployment

The same Compose project runs on a local workstation or a remote Linux VM. The
retained deployment contains the game services, navigation, dashboard and
optional graphical viewer bridge; no process on the development machine is
required once it is started. The future agent runtime will add its own service
against the clean client, inference and observation contracts described in
[REQUIREMENTS.md](../REQUIREMENTS.md).

## Host prerequisites

- A Linux VM with Docker Engine and the Docker Compose plugin.
- `uv` for the repository management commands.
- A private network that reaches the VM (Tailscale is the proposed default).
- For model work, a reachable open-weight inference endpoint. The measured
  baseline is a 14B Q4_K_M model served with four 8k slots on one RTX 4090; an
  OpenAI-compatible server elsewhere works by changing the URL.

Do not expose MariaDB, SOAP or the unauthenticated dashboard to the public
internet. The game ports only need to be reachable by the WoW client, normally
over the private network.

## Private data and configuration

Game client files and extracted server data are never copied into an image or
the repository (R24). Upload them to directories outside the checkout.

Create `.env` from `.env.example`. A cloud deployment normally sets:

```dotenv
WOWSWARM_DATA_DIR=/srv/wowswarm/data
WOWSWARM_CLIENT_DIR=/srv/wowswarm/client
WOWSWARM_BIND_ADDRESS=<private-interface-ip>
WOWSWARM_ADMIN_BIND_ADDRESS=127.0.0.1
WOWSWARM_REALM_ADDRESS=<address-used-by-wow-clients>
# Optional graphical viewer bridge:
# WOWSWARM_VIEWER_BRIDGE_ACCOUNT=VIEWERBRIDGE
# WOWSWARM_VIEWER_BRIDGE_PASSWORD=<private-password>
# WOWSWARM_VIEWER_BRIDGE_CHARACTER=Viewerbridge
# WOWSWARM_VIEWER_TOKEN=<long-random-private-token>
```

The viewer container runs as the host UID/GID selected by `WOWSWARM_UID` and
`WOWSWARM_GID` (default `1000:1000`). Make the private client directory
readable by that identity.

## Start and operate

Start the game stack and create the SOAP administrator:

```bash
scripts/server up
scripts/server bootstrap
```

For a local inference server, the launcher defaults to the measured four-slot
Ollama configuration:

```bash
scripts/inference start
```

An optional graphical viewer bridge can run beside the game stack:

```bash
scripts/server viewer up -d --build --wait dashboard viewer-bridge
```

It uses the shared read-only private client mount and one dedicated GM level 2
account configured in `.env`, and listens only on the private Compose network.
See [viewer.md](viewer.md) for the addon and viewer-client setup.

| Task | Command |
|---|---|
| Status | `scripts/server viewer ps` |
| Viewer logs | `scripts/server viewer logs -f viewer-bridge` |
| Stop viewer | `scripts/server viewer stop viewer-bridge` |
| Stop the stack | `scripts/server down` |
| View private dashboard | `ssh -L 8091:127.0.0.1:8091 <host>` then open `http://127.0.0.1:8091` |

The dashboard and SOAP remain loopback-bound under this configuration. Access
them through an SSH tunnel or the private network rather than widening their
bind address.

## Reproducible builds

`scripts/server` pins the VMaNGOS images from `server/images.env`; every local
Dockerfile pins its base image by digest. `scripts/server update-images` is the
only operation that refreshes the VMaNGOS lock. For long-lived deployments, set
the two `WOWSWARM_*_IMAGE` values in `.env` to immutable references in a private
registry so upstream retention cannot remove a required image.

The shared runtime image contains only this repository's Python package and
locked dependencies. Client files, runtime configuration, passwords, journals
and future memory stores are mounted at runtime and remain outside every image.
