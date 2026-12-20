---
title: Contributing
layout: default
nav_order: 7
---

# Contributing
{: .no_toc }

## Table of contents
{: .no_toc .text-delta }

1. TOC
{:toc}

---

## Prerequisites

- Python 3.11+
- [Poetry](https://python-poetry.org/) for dependency management
- [tox](https://tox.wiki/) for test automation
- Docker (for integration tests)

## Setup

```bash
# Clone the repository
git clone https://github.com/startreedata/pinot-dbapi.git
cd pinot-dbapi

# Install dependencies
make init
```

## Running Tests

### Unit Tests

Unit tests don't require a running Pinot instance:

```bash
make test-unit
```

### Integration Tests

Integration tests require a running Pinot cluster:

```bash
# Start Pinot (in a separate terminal)
make run-pinot

# Run integration tests
make test-integration
```

### All Tests

```bash
make test
```

### Coverage

```bash
make coverage
```

## Linting

```bash
make lint
```

## Project Structure

```
pinotdb/
├── __init__.py       # Entry points: connect(), connect_async()
├── db.py             # DB-API 2.0 implementation
├── sqlalchemy.py     # SQLAlchemy dialect
├── exceptions.py     # Exception classes
└── keywords.py       # Pinot SQL keywords
```

## Release Process

The preferred release method is the [Pinotdb Pypi Publisher](https://github.com/startreedata/pinot-dbapi/actions/workflows/pinotdb-pypi-publisher.yml) GitHub Actions workflow.

First, run `poetry version <new_version>` and merge the `pyproject.toml` change through a pull request.
Then run the workflow with the same version. It verifies the version at `ref`, builds the package, generates the changelog, and publishes to PyPI before pushing the tag and creating the GitHub Release.

### Workflow Inputs

| Input | Description | Default |
|-------|-------------|---------|
| `ref` | Branch, tag, or commit to release | `master` |
| `version` | Must match `pyproject.toml` at `ref` | -- |

### Required Secrets

| Secret | Description |
|--------|-------------|
| `PYPI_USERNAME` | PyPI username (or `__token__` for API token auth) |
| `PYPI_PASSWORD` | PyPI password or API token |
