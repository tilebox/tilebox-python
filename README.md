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
  <a href="https://docs.tilebox.com/"><b>Documentation</b></a>
  |
  <a href="https://console.tilebox.com/"><b>Console</b></a>
</p>

# Tilebox Python

Python SDKs for [Tilebox](https://tilebox.com): query and index geospatial catalogs, read and store imagery in hosted or connected buckets, and run observable workflows on your compute.

## Install

Requires Python 3.11 through 3.14. Set `TILEBOX_API_KEY` from [console.tilebox.com](https://console.tilebox.com) or pass `token=` to any client.

```bash
pip install tilebox
# or with uv
uv add tilebox
```

You can also install individual packages: `tilebox-datasets`, `tilebox-storage`, or `tilebox-workflows` (all share `tilebox-core`).

## Building blocks

### Datasets

Query open Earth observation catalogs or index your own spatio-temporal datasets. See the [Datasets docs](https://tilebox.com/docs/datasets/overview).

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

### Storage

Use Tilebox-hosted buckets, connect your own S3, GCS, or Azure storage, and read Cloud Optimized GeoTIFF assets. See the [Storage docs](https://tilebox.com/docs/storage/overview).

```python
from async_geotiff import GeoTIFF, Window
from tilebox.storage.aio import Client

results_store = await Client().open_obstore("tbx://default/results")
image = await GeoTIFF.open("processing-result.tif", store=results_store)
window = Window(col_off=0, row_off=0, width=512, height=512)
array = await image.read(window=window)
```

### Workflows

Run, inspect, and automate distributed Python tasks on your own compute or hosted runners. See the [Workflows docs](https://tilebox.com/docs/workflows/overview).

```python
from shapely import Polygon
from tilebox.workflows import Client

sicily = Polygon([(12.4, 38), (15.6, 38.2), (15.1, 36.7), (12.4, 38)])
job = (
    Client()
    .jobs()
    .submit(
        "rgb-mosaic",
        BuildRGBMosaic(
            area=sicily,
            time_range=("2026-09-01", "2026-09-10"),
        ),
    )
)
```

## Contributing

This repository is a [uv](https://docs.astral.sh/uv/) workspace containing `tilebox-core`, `tilebox-datasets`, `tilebox-storage`, and `tilebox-workflows`.

```bash
uv sync --all-packages
./tests.sh
uv run ruff format . && uv run ruff check . && uv run ty check
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for details, or join us on [Discord](https://tilebox.com/discord).

## License

Distributed under the MIT License (`The MIT License`).
