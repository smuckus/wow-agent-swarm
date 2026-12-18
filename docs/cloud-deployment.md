# Independent Linux/cloud deployment

The same Compose project runs on a local workstation or a remote Linux VM. The
remote deployment contains the game services, navigation, dashboard and player
agent supervisor; no process on the development machine is required once it is
started. This is the R14 deployment shape proposed in `REQUIREMENTS.md`.

The agent supervisor is one container that opens an isolated client, journal,
memory database and model loop for every roster entry. It does not use the game
database or SOAP. It connects to the game services by their private Compose DNS
names, reads the private client directory through a read-only mount, and calls
the configured OpenAI-compatible inference endpoint.

## Host prerequisites

- A Linux VM with Docker Engine and the Docker Compose plugin.
- `uv` for the repository management commands.
- A private network that reaches the VM (Tailscale is the proposed default).
- A reachable open-weight inference endpoint. `qwen2.5-coder:14b` on a GPU server
  is the default. The endpoint must remain available independently of the
  development machine.

Do not expose MariaDB, SOAP or the unauthenticated dashboard to the public
internet. The game ports only need to be reachable by the WoW client, normally
over the private network.

## Private data and configuration

Game client files and extracted server data are never copied into an image or
the repository (R24). Upload them to directories outside the checkout. The
server needs the extracted data; the agent container also needs a read-only mount
of the private client directory for the login integrity proof.

Create a private configuration directory on the VM:

```bash
install -d -m 700 /srv/wowswarm-private
install -m 600 docs/agents.example.json /srv/wowswarm-private/agents.json
install -m 600 docs/agent-secrets.example.env /srv/wowswarm-private/agent-secrets.env
install -d /srv/wowswarm-private/agents
```

Edit the copied files. The JSON roster contains no passwords; each entry names
an environment variable in the password-only secrets file. Keep the actual
password file and persistent agent state outside the repository.

Create `.env` from `.env.example`. A cloud deployment normally sets:

```dotenv
WOWSWARM_DATA_DIR=/srv/wowswarm/data
WOWSWARM_CLIENT_DIR=/srv/wowswarm/client
WOWSWARM_BIND_ADDRESS=<tailscale-or-private-interface-ip>
WOWSWARM_ADMIN_BIND_ADDRESS=127.0.0.1
WOWSWARM_REALM_ADDRESS=<address-and-hostname-used-by-wow-clients>
WOWSWARM_AGENT_CONFIG=/srv/wowswarm-private/agents.json
WOWSWARM_AGENT_ENV_FILE=/srv/wowswarm-private/agent-secrets.env
WOWSWARM_AGENT_DATA_DIR=/srv/wowswarm-private/agents
WOWSWARM_AGENT_INFERENCE_URL=http://<inference-host>:11434/v1
WOWSWARM_MODEL=qwen2.5-coder:14b
# Optional graphical viewer bridge:
# WOWSWARM_VIEWER_BRIDGE_ACCOUNT=VIEWERBRIDGE
# WOWSWARM_VIEWER_BRIDGE_PASSWORD=<private-password>
# WOWSWARM_VIEWER_BRIDGE_CHARACTER=Viewerbridge
# WOWSWARM_VIEWER_TOKEN=<long-random-private-token>
```

The container runs as the host UID/GID selected by `WOWSWARM_UID` and
`WOWSWARM_GID` (default `1000:1000`). Make the private client and agent-state
directories readable or writable by that identity as appropriate.

The agent service overrides `WOWSWARM_HOST=realmd` and
`WOWSWARM_WORLD_HOST=mangosd`, so the realm list can advertise the address used
by human players while containers connect directly on the private Compose
network. The agent overlay requires an explicit `WOWSWARM_AGENT_INFERENCE_URL`, so
it cannot accidentally call a loopback endpoint inside its own container. When
inference runs on the Docker host and uses Ollama, start Ollama on an interface
reachable by Docker, for example
`WOWSWARM_OLLAMA_HOST=0.0.0.0:11434 scripts/inference start`, then set the agent
endpoint to `http://host.docker.internal:11434/v1`. Restrict port 11434 with the
host firewall so only the Docker bridge or private network can reach it.

An optional graphical viewer bridge can run beside the agent supervisor:

```bash
scripts/server viewer up -d --build --wait dashboard viewer-bridge
```

To run it together with the containerized agent supervisor:

```bash
scripts/server all up -d --build --wait agent-swarm dashboard viewer-bridge
```

It uses the same read-only private client mount and one dedicated GM level 2
account configured in `.env`, and listens only on the private Compose network.
See [viewer.md](viewer.md) for the addon and viewer-client setup.

## Start and operate

Start the game stack once, create the SOAP administrator, then add the agent
container:

```bash
scripts/server up
scripts/server bootstrap
scripts/server agents up -d --build --wait agent-swarm
```

The agent container joins the same Compose project and waits for the game
services. It restarts unless explicitly stopped and reconnects to temporary
inference or game-server outages through the normal R18 paths.

| Task | Command |
|---|---|
| Status | `scripts/server agents ps` |
| Agent logs | `scripts/server agents logs -f agent-swarm` |
| Stop agents | `scripts/server agents stop agent-swarm` |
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

The agent image contains only this repository's Python package and locked
dependencies. Client files, runtime configuration, passwords, journals and
memory are mounted at runtime and remain outside every image.
