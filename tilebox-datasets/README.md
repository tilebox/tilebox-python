<h1 align="center">
  <img src="https://assets.tilebox.com/github/tilebox-banner.png" alt="Tilebox Logo">
  <br>
</h1>

<div align="center">
  <a href="https://pypi.org/project/tilebox-datasets/">
    <img src="https://img.shields.io/pypi/v/tilebox-datasets.svg?style=flat-square&label=version&color=f43f5e" alt="PyPi Latest Release badge"/>
  </a>
  <a href="https://pypi.org/project/tilebox-datasets/">
    <img src="https://img.shields.io/pypi/pyversions/tilebox-datasets.svg?style=flat-square&logo=python&color=f43f5e&logoColor=f43f5e" alt="Required Python Version badge"/>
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
  <a href="https://tilebox.com/docs/datasets/overview"><b>Documentation</b></a>
  |
  <a href="https://console.tilebox.com/"><b>Console</b></a>
</p>

# Tilebox Datasets

Query open Earth observation catalogs and index your own spatio-temporal datasets in [Tilebox](https://tilebox.com).

## Install

```bash
pip install tilebox-datasets
```

Set `TILEBOX_API_KEY` from [console.tilebox.com](https://console.tilebox.com) or pass `Client(token=...)`. An async client is available at `tilebox.datasets.aio.Client`.

## Query a catalog

Filter open or custom catalogs by time, geometry, and field predicates. Queries return xarray Datasets.

```python
from shapely import Polygon
from tilebox.datasets import Client, field

sicily = Polygon([(12.4, 38), (15.6, 38.2), (15.1, 36.7), (12.4, 38)])
sentinel2 = Client().dataset("open_data.aws_earth.sentinel2")
scenes = sentinel2.collection("L2A").query(
    temporal_extent=("2026-09-01", "2026-09-10"),
    spatial_extent=sicily,
    filter=field("cloud_cover") < 5,
)
```

## Index your own catalog

Define a typed schema with queryable fields and ingest records, DataFrames, or xarray Datasets.

```python
from datetime import UTC, datetime
from tilebox.datasets import Client
from tilebox.datasets.data.datasets import DatasetKind

client = Client()
dataset = client.create_or_update_dataset(
    DatasetKind.TEMPORAL,
    "scenes",
    fields=[{"name": "processing_level", "type": "enum", "enum_values": ["L1", "L2A"], "queryable": True}],
)
collection = dataset.get_or_create_collection("default")
collection.ingest([{"time": datetime(2026, 9, 1, 12, tzinfo=UTC), "processing_level": "L2A"}])
```

Full API details are in the [Datasets documentation](https://tilebox.com/docs/datasets/overview).

## Contributing

From the root of the [tilebox-python](https://github.com/tilebox/tilebox-python) workspace:

```bash
uv sync --all-packages
uv run --package tilebox-datasets pytest tilebox-datasets
uv run ruff format . && uv run ruff check . && uv run ty check
```

See [CONTRIBUTING.md](https://github.com/tilebox/tilebox-python/blob/main/CONTRIBUTING.md) for more details.

## License

Distributed under the MIT License (`The MIT License`).
