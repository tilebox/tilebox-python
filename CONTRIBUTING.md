# Contributing to Tilebox Python

Welcome! We're excited that you're interested in contributing to Tilebox Python. This document provides guidelines and information to help you get started.

## Module and package structure

The datasets, workflows, and storage SDKs are separate Python packages under the `tilebox` namespace.
Code shared by the SDKs lives in `tilebox-core`.

## Required tooling

Before starting to work on this repository, make sure you have uv installed. [Install instructions](https://docs.astral.sh/uv/getting-started/installation/).

## Workspace setup

This repository is set up as a [uv workspace](https://docs.astral.sh/uv/concepts/workspaces/).

This means it contains multiple packages, which all share the same virtualenv, and may have interdependencies between
them.

## Useful commands for development

### Initial setup

```bash
uv sync --all-packages
```

### Running tests

```bash
./tests.sh  # helper script for running with coverage

# testing a single package
uv run --package tilebox-datasets pytest tilebox-datasets
uv run --no-sync pytest tilebox-core
```

### Running code analysis

```bash
# formatting and linting:
uv run ruff format . && uv run ruff check --fix .

# type checking:
uv run ty check
```

### Adding dependencies to one of the packages

```bash
uv add --package tilebox-datasets "numpy>=2"
```

### Used code quality tools

- [ruff](https://github.com/astral-sh/ruff) for linting and formatting
- [ty](github.com/astral-sh/ty) for type checking
- [prek](https://prek.j178.dev/) for running all of the above automatically on each git commit

## Updating protobuf files

Make schema changes in the Tilebox API repository. Once the [updated API is published](https://buf.build/tilebox/api),
regenerate the Python files rather than editing them by hand:

```bash
./tools/generate-protobuf.sh
```

## Releasing and deploying a new version

There is a Github CI workflow set up for building the packages and pushing them to the internal `pypi`.
Sibling-package dependencies require at least version 0.68.0 for the Connect migration.
Raise these minimums only when a package needs a newer sibling. Make core available before its dependents,
and datasets before storage. The release workflows run independently; do not announce installation availability
until all packages have published successfully.
Before the first core release, configure PyPI trusted publishing for `tilebox-core` using this repository's
`publish_tilebox_core.yml` workflow.
All that is needed is to create a github release for a given tag. This can be done in the github web UI or on the
command line.

For example, to release a version `0.1.0` via the CLI the following commands could be used:
(this uses [parse-changelog](https://github.com/taiki-e/parse-changelog) for release notes)

```bash
git tag "v0.1.0" -m "Tilebox Python Release v0.1.0"
git push -u origin v0.1.0
gh release create v0.1.0 --notes $(parse-changelog CHANGELOG.md)
# wait a bit until CI pipeline is done and voila!
```
