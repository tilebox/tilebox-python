<h1 align="center">
  <img src="https://assets.tilebox.com/github/tilebox-banner.png" alt="Tilebox Logo">
  <br>
</h1>

<div align="center">
  <a href="https://pypi.org/project/tilebox-storage/">
    <img src="https://img.shields.io/pypi/v/tilebox-storage.svg?style=flat-square&label=version&color=f43f5e" alt="PyPi Latest Release badge"/>
  </a>
  <a href="https://pypi.org/project/tilebox-storage/">
    <img src="https://img.shields.io/pypi/pyversions/tilebox-storage.svg?style=flat-square&logo=python&color=f43f5e&logoColor=f43f5e" alt="Required Python Version badge"/>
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
  <a href="https://tilebox.com/docs/storage/overview"><b>Documentation</b></a>
  |
  <a href="https://console.tilebox.com/"><b>Console</b></a>
</p>

# Tilebox Storage

Access Tilebox-hosted buckets, connected S3, GCS, or Azure storage locations, and Cloud Optimized GeoTIFF dataset assets.

## Install

```bash
pip install tilebox-storage
# optional: GeoBox overlap and reprojection helpers for COGs
pip install "tilebox-storage[geospatial]"
```

Set `TILEBOX_API_KEY` from [console.tilebox.com](https://console.tilebox.com) or pass `Client(token=...)`. Sync and async clients live at `tilebox.storage.Client` and `tilebox.storage.aio.Client`.

## Read and write storage locations

Address objects with `tbx://<slug>/<path>` URIs or scope a handle via `storage.default` or `storage["<slug>"]`. Credentials refresh automatically, and `open_obstore()` returns a native `obstore` store.

```python
from tilebox.storage import Client

storage = Client()
uri = storage.default.write_bytes("outputs/manifest.json", b'{"ok": true}')
data = storage.read_bytes(uri)
link = storage.create_presigned_url(uri)
store = storage.default.open_obstore()
```

You can also provision and manage hosted storage locations with `create_location()`, `update_location()`, and `delete_location()`.

## Read dataset assets and COGs

Resolve and read dataset `Asset` objects from `tilebox-datasets` across S3, GCS, Azure, Planetary Computer, HTTP(S), and `tbx://` locations.

```python
from async_geotiff import Window
from tilebox.datasets.assets import AssetCollection
from tilebox.storage.aio import Client

assets = AssetCollection.from_datapoint(scene)
storage = Client()
image = await storage.assets.open_geotiff(assets["red"])
array = await image.read(window=Window(col_off=0, row_off=0, width=512, height=512))
```

Full API details are in the [Storage documentation](https://tilebox.com/docs/storage/overview).

## Contributing

From the root of the [tilebox-python](https://github.com/tilebox/tilebox-python) workspace:

```bash
uv sync --all-packages
uv run --package tilebox-storage pytest tilebox-storage
uv run ruff format . && uv run ruff check . && uv run ty check
```

See [CONTRIBUTING.md](https://github.com/tilebox/tilebox-python/blob/main/CONTRIBUTING.md) for more details.

## License

Distributed under the MIT License (`The MIT License`).
