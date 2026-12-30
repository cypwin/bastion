# Decision records

Each record says what was decided, when, what it costs, and what was turned down. A decision
is not rewritten when things turn out differently. A dated note at the top says so instead.

| Record | What it decides | Today |
|---|---|---|
| [005](ADR-005-bastionpanel-data-contract.md) | The dashboard hands each panel its data; panels don't subscribe to the broker | In use |
| [005-B](ADR-005-B-mcp-third-surface.md) | A follow-up to 005: a tool for AI clients would not change that | The decision stands; the tool was never built |
| [006](ADR-006-auth-model.md) | Login with a token; programs on the same machine need none | In use, with the differences its note names |
| [007](ADR-007-mcp-tool-versioning.md) | How tools for AI clients would be named and versioned | Never built |
| [008](ADR-008-policy-audit-log-deferred.md) | No log of its own for decisions that an AI client makes | Deferred; its two log fields were never built |
| [009](ADR-009-tui-deprecation-trigger.md) | What would have to happen before the terminal dashboard is dropped | Never built; the dashboard stays |
| [010](ADR-010-grafana-json-compatibility.md) | How Grafana dashboards would be tested if BASTION shipped any | Never built |
| [011](ADR-011-duty-cycle-pacer.md) | A rest for the card after each answer, off by default | In use as one part of 012 |
| [012](ADR-012-gpu-strain-governor.md) | Short rests for the card under steady work, on by default | In use |
| [013](ADR-013-openai-route-translation.md) | OpenAI's routes are translated into Ollama's own and queued | In use |
| [014](ADR-014-unreadable-gpu-is-unknown.md) | A card that can't be read is "unknown", not "safe" | In use |

There is no record with a number from 001 to 004. Records 005 to 010 name "-B" follow-ups that
would be written if something happened. Only 005-B was.

## Words in the older records

Records 005 to 010 were written in May and June 2026, for readers who knew the plans of that
time.

| Word | What it means |
|---|---|
| Vision A | A broker that watches itself and acts on its own. Never built |
| Vision B | A dashboard in the browser. Never built |
| Vision C | Grafana as the place to look at the broker. The Prometheus metrics exist, the Grafana files don't |
| Vision D | An adapter through which AI clients call the broker as a set of tools. Never built |
| Vision E | All of these side by side, fed by one stream of events. Never built |
| Phase C | The work on the dashboard's panels in May 2026 |
| MCP | Model Context Protocol, a common way for AI programs to call tools |
| TUI | The dashboard in the terminal |
| v0.4, v0.5, v0.7 | The plan for those releases, not what they held in the end |
| Spec, design review | Working papers that are not published. What mattered from them is in the records |
