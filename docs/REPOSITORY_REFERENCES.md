# External repository references

Reviewed 2026-12-04. These projects are references, not bundled dependencies. The project keeps its existing Flask/Python architecture and does not copy their application code.

## Free-for-dev

[ripienaar/free-for-dev](https://github.com/ripienaar/free-for-dev) is a community-maintained index of services with free developer tiers, not a package or API. It remains a reference for future infrastructure choices; no service from it is connected to this project.

Free-tier eligibility, quotas, regions, and terms change. Treat the upstream list as a discovery index and verify the provider's own current pricing, TLS, data-retention, and privacy terms before adopting anything. No provider from the list is automatically configured or used for trading data here.

## Ponytail

[DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) is an MIT-licensed coding-agent skill, not a runtime library. Its useful ideas for this repository are captured in the local [`AGENTS.md`](../AGENTS.md): inspect the actual call path, reuse existing code, keep changes narrow, retain validation and error handling, and test non-trivial logic. The upstream prompt is not copied into this repository.

## Paperclip

[paperclipai/paperclip](https://github.com/paperclipai/paperclip) is an MIT-licensed standalone Node.js/React agent-orchestration application. It is not embedded in this Flask app. Its approval, budgeting, and audit concepts were considered as references, but the project does not include an agent task board or connect to Paperclip.
