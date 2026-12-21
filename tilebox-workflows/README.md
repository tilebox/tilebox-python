<h1 align="center">
  <img src="https://assets.tilebox.com/github/tilebox-banner.png" alt="Tilebox Logo">
  <br>
</h1>

<div align="center">
  <a href="https://pypi.org/project/tilebox-workflows/">
    <img src="https://img.shields.io/pypi/v/tilebox-workflows.svg?style=flat-square&label=version&color=f43f5e" alt="PyPi Latest Release badge"/>
  </a>
  <a href="https://pypi.org/project/tilebox-workflows/">
    <img src="https://img.shields.io/pypi/pyversions/tilebox-workflows.svg?style=flat-square&logo=python&color=f43f5e&logoColor=f43f5e" alt="Required Python Version badge"/>
  </a>
  <a href="https://github.com/tilebox/tilebox-python/blob/main/LICENSE">
    <img src="https://img.shields.io/github/license/tilebox/tilebox-python.svg?style=flat-square&color=f43f5e" alt="MIT License"/>
  </a>
  <a href="https://github.com/tilebox/tilebox-python/actions">
    <img src="https://img.shields.io/github/actions/workflow/status/tilebox/tilebox-python/main.yml?style=flat-square&color=f43f5e" alt="Build Status"/>
  </a>
  <a href="https://tilebox.com/discord">
    <img src="https://img.shields.io/badge/Discord-%235865F2.svg?style=flat-square&logo=discord&logoColor=white" alt="Join us on Discord"/>
  </a>
</div>

<p align="center">
  <a href="https://tilebox.com/docs/workflows/overview"><b>Documentation</b></a>
  |
  <a href="https://console.tilebox.com/"><b>Console</b></a>
</p>

# Tilebox Workflows

Define, submit, and run distributed Python tasks across local machines and clusters with built-in job caches and observability.

## Install

```bash
pip install tilebox-workflows
# optional: interactive job progress widgets in Jupyter notebooks
pip install "tilebox-workflows[notebook]"
```

Set `TILEBOX_API_KEY` from [console.tilebox.com](https://console.tilebox.com) or pass `Client(token=...)`.

## Define, submit, and run tasks

Tasks receive an `ExecutionContext` with `context.cache`, `context.storage`, `context.datasets`, `context.jobs`, and async equivalents under `context.aio`. Runners default their job cache lazily to `"tbx://default/cache"`.

```python
from tilebox.workflows import Client, ExecutionContext, Task


class Greet(Task):
    name: str

    def execute(self, context: ExecutionContext) -> None:
        context.cache["greeting"] = f"Hello, {self.name}!"


client = Client()
client.jobs().submit("hello-world", Greet(name="Tilebox"))
client.runner(tasks=[Greet]).run_all()
```

## Test locally without a server

Use `TestRunner` to execute single tasks or full task graphs in memory.

```python
from tilebox.workflows.testing import TestRunner

job = TestRunner().run_job(Greet(name="Tilebox"))
assert job.cache.get("greeting", type=str) == "Hello, Tilebox!"
```

Full API details are in the [Workflows documentation](https://tilebox.com/docs/workflows/overview).

## Contributing

From the root of the [tilebox-python](https://github.com/tilebox/tilebox-python) workspace:

```bash
uv sync --all-packages
uv run --package tilebox-workflows pytest tilebox-workflows
uv run ruff format . && uv run ruff check . && uv run ty check
```

See [CONTRIBUTING.md](https://github.com/tilebox/tilebox-python/blob/main/CONTRIBUTING.md) for more details.

## License

Distributed under the MIT License (`The MIT License`).
