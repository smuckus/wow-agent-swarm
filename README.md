# wow-agent-swarm

A private WoW Classic (1.12.1) server being rebuilt for a swarm of autonomous
LLM agents, each controlling its own client and character. Agents will start
with only the information a new player receives and communicate only through
in-game channels.

The codebase is at the reset boundary defined in
[docs/codebase-reset.md](docs/codebase-reset.md). The old prompt-driven agent
loop, memory schema, swarm supervisor and policy runtime have been removed.
The retained foundation is ready for the new runtime:

- the VMaNGOS server, navigation service, GM/SOAP and server console tooling;
- the headless 1.12.1 protocol client and its server-verified test harness;
- the character dashboard and optional graphical GM viewer;
- the OpenAI-compatible inference client and its explicit stream observer;
- reusable evaluation metering, disposable-account and anticheat support; and
- map rendering in the client-only perception layer.

See [REQUIREMENTS.md](REQUIREMENTS.md) for the target architecture and roadmap.
The next implementation work starts from clean observation, inference and
real-time skill contracts rather than porting the deleted controller.

## Documentation

- [docs/server-setup.md](docs/server-setup.md) — run VMaNGOS locally and run the
  server-verified tests.
- [docs/headless-client.md](docs/headless-client.md) — the retained protocol
  client and its observations and actions.
- [docs/events.md](docs/events.md) — the observation, derived-condition and
  controller event vocabulary and its consumers.
- [docs/game-manual.md](docs/game-manual.md) — the version-locked 1.12.1
  mechanics reference and its search/get interface.
- [docs/dashboard.md](docs/dashboard.md) — the character telemetry dashboard.
- [docs/viewer.md](docs/viewer.md) — the graphical GM viewer bridge and addon.
- [docs/cloud-deployment.md](docs/cloud-deployment.md) — provider-neutral
  Compose deployment for the server stack and viewer.
- [docs/inference-benchmark.md](docs/inference-benchmark.md) — the measured
  single-RTX-4090 serving budget.

> This repository never contains game client files or data extracted from them.
