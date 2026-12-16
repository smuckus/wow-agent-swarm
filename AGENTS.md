# Development invariants

- Keep tests and setup economically neutral (REQUIREMENTS.md R28). Artificial
  money or items belong only to disposable test characters. Fund only what a
  test needs, and verify it is consumed by a normal game sink or removed during
  teardown. A postage allowance consumed by the mail fee is fine.
- Never let artificial test value reach persistent characters, change their
  balances, or change global economic settings such as drop rates or prices
  for test convenience. Use the existing temporary-account cleanup fixtures.
