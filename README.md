# wow-agent-swarm

A private WoW Classic (1.12.1) server populated by a swarm of autonomous LLM agents, each controlling its own game client. Agents start out knowing only what a new player knows, build up long-term memory, and can talk to each other only through `/say` and in-game mail.

Status: M2, M3, M4 and M5 complete. Persistent local-model agents write and debug sandboxed policies, save private reusable skills, survive outages, and coordinate through client-visible `/say` and in-game mail. Five agents concurrently form an in-person party and clear every boss in one shared Ragefire Chasm instance. See [REQUIREMENTS.md](REQUIREMENTS.md) for the plan,
[docs/server-setup.md](docs/server-setup.md) to run the server and tests,
[docs/headless-client.md](docs/headless-client.md) for the game client, and
[docs/policy-api.md](docs/policy-api.md) for policies and their runtime, and
[docs/evaluations.md](docs/evaluations.md) for repeatable local-model metrics.
[docs/cloud-deployment.md](docs/cloud-deployment.md) describes the
provider-neutral Linux/cloud Compose deployment, including the containerized
agent supervisor.
The [player agent](docs/agent.md) runs one persistent character with a local
OpenAI-compatible model, memory and sandboxed policies.
The [character dashboard](docs/dashboard.md) shows client observations at
[localhost:8091](http://localhost:8091).
The [graphical viewer](docs/viewer.md) lets a normal WoW 1.12.1 client follow a
selected agent as an invisible GM, driven by the dashboard and a small addon.

> This repository never contains game client files or data extracted from them.
