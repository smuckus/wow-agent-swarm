# Version-locked game manual (R6a)

`wowswarm.reference` provides read-only search/get access to the 1.12.1 game
manual. The manual is a small static JSON document bundled with the Python
package:

`src/wowswarm/reference/manual-1.12.1.json`

It is locked to game version `1.12.1` and interface build `5875`. Every entry
carries versioned source metadata. The entries document general controls,
combat, items, quests, services, professions, travel modes, social mechanics,
death recovery and how to resolve conflicts with client observations.

```python
from wowswarm.reference import load_manual

manual = load_manual()
hits = manual.search("hearthstone cast cooldown")
entry = manual.get(hits["matches"][0]["id"])

assert manual.version == "1.12.1"
assert entry["entry"]["mechanics"]["hearthstone_cooldown_minutes"] == 60
```

`search(query, category=None, limit=5)` returns compact summaries and entry IDs.
It ranks rare matching terms more strongly than common words, and supports
category browsing through the returned category counts. `get(entry_id)` returns
a detached copy of one entry with its body, mechanics, limitations and source
metadata. Callers should retrieve full entries on demand instead of embedding
the entire manual in a prompt.

The manual deliberately excludes quest walkthroughs, specific travel
connections and schedules, spawn coordinates, current prices, live world
state, other-character state, server/database internals, optimal routes and
recommended plans. It is a mechanics reference, not a live oracle. If its text
conflicts with a client observation, the client observation takes precedence
and the discrepancy can be recorded.

The opt-in live baseline retrieves the manual's consumable and Hearthstone
rules, then verifies them against a disposable character and the real server.
It confirms that using food decrements the observed stack and that Hearthstone
has a 10-second cast and approximately 60-minute server cooldown:

```sh
WOWSWARM_REQUIRE_SERVER=1 uv run pytest --long-scenarios -n 0 -s \
  tests/server/test_m2_game_manual.py
```

Unit coverage validates version locking, compact search ranking, source
provenance, detached read-only results and the manual's content boundaries.
