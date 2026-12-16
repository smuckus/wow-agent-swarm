# wow-agent-swarm

A private WoW Classic (1.12.1) server populated by a swarm of autonomous LLM agents, each controlling its own game client. Agents start out knowing only what a new player knows, build up long-term memory, and can talk to each other only through `/say` and in-game mail.

Status: M2 in progress (movement, combat and loot primitives implemented; quests, mail, the `g` API and policy runtime next). See [REQUIREMENTS.md](REQUIREMENTS.md) for the plan,
[docs/server-setup.md](docs/server-setup.md) to run the server and tests, and
[docs/headless-client.md](docs/headless-client.md) for the game client.

> This repository never contains game client files or data extracted from them.
