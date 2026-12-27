# Type-checked blind Shadow priest review

Repeat two independent reviews with the typed API at 9849f28. Use Qwen3.8 27B Q4_K_M at xhigh, temperature zero, 16K context, up to 8,192 tokens per turn and 24 turns. Keep the general tool instructions and withhold solutions and human hints.

* Fresh uses the original six functions and the two mixed histories from the [first review](../README.md).
* Retry uses the [earlier failed fresh script](../fresh.py.txt), its hypothesis and its six field trials, matching the [untyped retry](../retry/README.md). Neither review sees the other's drafts or results.

Freeze the first eligible submission in each session. Separate compiler rejections and successful corrections from first-try successes, tool errors, declines and exhausted budgets. If neither review gets a type rejection, also replay the old fresh review's own requests through its first compiler error and measure continuation separately. Never resample based on live outcomes.

Run the same six sites on the isolated realm, with fresh disposable level 40 Shadow priests and referees. Compare each distinct submitted field program with its own incumbent. Reverse control order across paired sites. Use two sites per enemy type, three consecutive pulls, 90 seconds per fight and 40 seconds per outside phase. Preserve resources between fights. Report deaths, kills, finished triples, timeouts, supplies, elapsed time, and actual use of the changed behavior. Retry only invalid fixtures. No promotion or deployment.
