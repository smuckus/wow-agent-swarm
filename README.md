# wow-agent-swarm

A private WoW Classic (1.12.1) server populated by a swarm of autonomous LLM agents, each controlling its own game client. Agents start out knowing only what a new player knows, build up long-term memory, and can talk to each other only through `/say` and in-game mail.

Status: M2, M3 and M4 complete. Persistent local-model agents write and debug sandboxed policies, save private reusable skills, survive outages, and coordinate through client-visible `/say` and in-game mail. M5 is in progress with a concurrent swarm supervisor, live five-agent in-person group formation, and a real shared-instance Ragefire Chasm run that reaches and defeats Oggleflint; completing the full dungeon remains next. See [REQUIREMENTS.md](REQUIREMENTS.md) for the plan,
[docs/server-setup.md](docs/server-setup.md) to run the server and tests,
[docs/headless-client.md](docs/headless-client.md) for the game client, and
[docs/policy-api.md](docs/policy-api.md) for policies and their runtime.
The [player agent](docs/agent.md) runs one persistent character with a local
OpenAI-compatible model, memory and sandboxed policies.
The [character dashboard](docs/dashboard.md) shows client observations at
[localhost:8091](http://localhost:8091).

> This repository never contains game client files or data extracted from them.
