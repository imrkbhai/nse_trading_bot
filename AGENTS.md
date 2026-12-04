# Repository contribution workflow

- Read the route, service, storage layer, callers, and focused tests that a change can affect before editing.
- Prefer the smallest complete change that fits existing project patterns; reuse installed dependencies and helpers.
- Preserve explicit provider labels, stale-data errors, and validation. Do not silently substitute synthetic or unrelated market data.
- Keep secrets out of source, logs, URLs, and browser storage. New write routes must use the dashboard's existing access guard.
- Preserve the read-only/live-order boundary: this project does not place live orders. Do not add broker execution or autonomous trading as a side effect of an agent task.
- Add a focused test for new non-trivial behavior and run the narrowest relevant tests and linter.
- In the handoff, state what changed, what checks ran, and any material behavior that remains unverified.
