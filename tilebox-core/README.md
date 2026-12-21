# Tilebox Core

Shared query types, exceptions, and private Connect RPC transport used by `tilebox-datasets`, `tilebox-storage`, and `tilebox-workflows`. Installed automatically as a dependency.

Public imports live in `tilebox.query` (`TimeInterval`, `IDInterval`, `Pagination`) and `tilebox.errors`. Everything under `_tilebox` is private. Core has no heavy scientific dependencies (`pandas` and `xarray` are optional).

```python
from datetime import UTC, datetime
from tilebox.errors import NotFoundError
from tilebox.query import Pagination, TimeInterval

interval = TimeInterval(
    start=datetime(2026, 9, 1, tzinfo=UTC),
    end=datetime(2026, 9, 10, tzinfo=UTC),
)
page = Pagination(limit=100)
```

## Contributing

From the root of the [tilebox-python](https://github.com/tilebox/tilebox-python) workspace:

```bash
uv sync --all-packages
uv run --no-sync pytest tilebox-core
uv run ruff format . && uv run ruff check . && uv run ty check
```

See [CONTRIBUTING.md](https://github.com/tilebox/tilebox-python/blob/main/CONTRIBUTING.md) for more details.

## License

Distributed under the MIT License (`The MIT License`).
