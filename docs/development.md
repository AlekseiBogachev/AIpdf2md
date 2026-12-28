# Development

[Documentation index](README.md)

## Repository layout

```text
AIpdf2md/
├── src/aipdf2md/
│   ├── cli.py
│   ├── config.py
│   ├── data_layout.py
│   ├── log.py
│   ├── progress.py
│   ├── text.py
│   ├── pdf_parser/
│   └── json_extractor/
├── docs/
│   ├── README.md
│   ├── usage.md
│   ├── configuration.md
│   ├── data-formats.md
│   ├── operations.md
│   ├── architecture.md
│   └── development.md
├── data/               # gitignored workflow data
├── notebooks/          # Jupyter experiments
├── logs/               # gitignored run logs
├── config.yaml
├── .env.example
├── pyproject.toml
├── requirements.txt    # pip-compatible uv lockfile export
├── ruff.toml
└── uv.lock
```

See [Architecture](architecture.md) for module responsibilities and
[Data formats](data-formats.md) for the `data/` layout.

## Environment and dependencies

The project uses Python 3.12 and uv:

```sh
uv sync
uv run aipdf2md --help
```

Add dependencies with `uv add <package>` and development dependencies with
`uv add --dev <package>`. Commit the resulting `uv.lock` changes.
`requirements.txt` is a pip-compatible export of the lockfile, generated
with `uv export`.

JupyterLab is available as a development dependency for notebook
experiments.

## Formatting and linting

Ruff enforces PEP 8, import ordering and NumPy-style docstrings. After every
code change, run in this order:

```sh
uv run ruff format
uv run ruff check --fix
```

Final checks:

```sh
uv run ruff format --check
uv run ruff check --no-cache
git diff --check
```

The Ruff configuration is in `ruff.toml`, including an 80-character line
length and notebook linting. No typechecker or test framework is currently
configured.

## Tests and pilot runs

Use focused unit-style probes for deterministic logic and a couple of pilot
documents or pages for integration checks. Do not start full catalog
conversion, card, repair or extraction batches merely to validate a code or
documentation change.

Mock external model calls when real provider behavior is not under test.
Keep synthetic files in a temporary directory outside `data/` when the test
does not specifically exercise the real data layout.

## Documentation maintenance

Documentation is written in English. Keep the root README focused on the
first run and navigation; use the [documentation index](README.md) as the
map to canonical reference documents.

When code or configuration changes:

1. Update affected docstrings.
2. Update every affected canonical document in the same change.
3. Update the root README only if its summary, Quickstart, CLI table or
   navigation changes.
4. Update `docs/README.md` when adding, moving or renaming a document.
5. Check local Markdown file targets and GitHub-style anchors.
6. Validate changed YAML, JSON and command examples against their source of
   truth.

Do not duplicate a full reference section in several documents. Link to its
canonical location instead. See the repository's `AGENTS.md` for the full
agent-specific project rules.
