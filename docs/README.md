# AIpdf2md documentation

[Back to the project README](../README.md)

The documentation is divided by task and audience. Start with the project
README for installation and a first end-to-end run, then use the reference
documents below as needed.

## Reading guide

| Document | Audience | Contents |
|---|---|---|
| [Pipeline usage](usage.md) | Pipeline users | Commands, options, stage behavior and safety gates |
| [Configuration](configuration.md) | Operators and integrators | Environment, providers, models and all configuration keys |
| [Data formats](data-formats.md) | Data consumers and operators | Directory contracts, cards, records, audit and failures |
| [Operations](operations.md) | Operators | Resume, retries, concurrency, logs, migration and troubleshooting |
| [Architecture](architecture.md) | Developers and agent integrators | Modules, graphs, judge internals and LangChain tools |
| [Development](development.md) | Contributors | Repository layout, uv, Ruff and documentation checks |

## Recommended paths

- **First run:** [Quickstart](../README.md#quickstart) →
  [Pipeline usage](usage.md).
- **Loading results into a database:** [Data formats](data-formats.md) →
  [Validation](usage.md#validate).
- **Recovering an interrupted run:** [Checkpoints and resume](operations.md#checkpoints-and-resume) →
  [Troubleshooting](operations.md#troubleshooting).
- **Embedding the package in another agent:**
  [Architecture](architecture.md).

Each document owns its topic. Summaries elsewhere link back to these
canonical sections rather than duplicating them.
