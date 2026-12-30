# Inventory decisions in the local planner

The sustained planner compares a vendor visit with other work even when there is still room in the bags. It uses the same private outcome model as [equipment selection](equipment-policy.md). Inventory management here covers keeping or selling carried stacks and traveling to services. Buying supplies and equipping bags retain their previous behavior.

## What the agent knows

The client reports free slots, item properties, sale prices, known recipes and active quest requirements. Every loose stack with a positive observed vendor price and count is a candidate, identified by its exact GUID. Equipped gear and equipped containers are outside the bag sale interface. Spare gear, spare bags, consumables, quest requirements, reagents and higher-quality items can all be sold.

A visible vendor can receive a sale. When none is visible, the planner looks up the two nearest same-map vendor sightings in the agent’s own memory. A sighting only permits travel. Both sales and repairs read the service context’s `last_seen_targets`. The planner previews walkable routes and reobserves the client after the path queries. A rejected route has no travel offer.

## What is learned

- Loot history estimates net slot consumption over 120 seconds. The recorder excludes windows ending with full bags, deaths, sales and equipment changes. While that history accumulates, the estimate uses space changes from looting and time spent fighting, resting and looting.
- Successful movement records estimate seconds per yard. Navmesh path length, visible hostiles, past contact and deaths inform travel cost.
- The generalized outcome model scores each sale from the character’s own history. Free slots, item identity, stack count, remaining quantity, price, equipment and use properties, current quest requirements and recipe ingredients are inputs. The same utility used for other skills scores predicted progress, XP, loot, survival, resource changes and execution time. The planner includes the cost of reaching the vendor and reranks after every sale.

The slot forecast is diagnostic only. No slot target or special value for full bags enters the sale score. The model can learn different results at different starting capacities. Sparse experience may leave it without evidence to justify a vendor trip. Outcome windows overlap, so later progress can be associated with several actions.

The sale receipt still verifies execution and records copper received. Only net earnings beyond sale proceeds count as income toward work. Older sale examples with inseparable cash credit retain their other outcomes, including XP, loot and time.

## Inspecting a decision

Look for `inventory_forecast` on a `local_progress` record and the subsequent `local_plan` options. Travel time is one way. A forecast of zero yards means the vendor is already within interaction range. Verify a sale using the matching `item_sold` event, exact stack GUID and count, money increase and free slot change in the transition record. A completed approach alone does not count as a sale.
