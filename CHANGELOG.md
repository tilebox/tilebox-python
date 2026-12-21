# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.72.0] - 2026-12-21

### Added

- `tilebox-storage`: Added Tilebox-hosted storage support: `storage.default`, `create_location()`, `update_location()`,
  `delete_location()`, `create_presigned_url()` (sync and async, scoped and unscoped), `TileboxHostedBucketReference`,
  `StorageRegion`, `LifecycleRule`, `StorageLocationStats`, and `PresignedURL`. Access sessions now support expiring
  tokenless S3 credentials.
- `tilebox-storage`: Added `storage[location]` (`LocationStorage` and `AsyncLocationStorage`) with `.dir()`, `.uri()`,
  and prefix-scoped `open_obstore()`, plus `parse_tbx_uri()` and `tbx_uri()` helpers for `tbx://<slug>/<path>` URIs.
- `tilebox-storage`: Added `window_from_slices()`, `geobox_overlap()`, `overlap_with_geobox()` (with
  `GeoTIFFOverlap.read()`), and `read_geobox()` in `tilebox.storage.geotiff` for overview-aware COG overlap
  calculation and reprojection onto a target `GeoBox`, along with the optional `tilebox-storage[geospatial]` extra.

### Changed

- `tilebox-storage`: **Breaking:** Replaced `(location, path)` arguments on `Client` methods (`read_bytes`, `iter_bytes`,
  `download`, `write_bytes`, `upload`, `open_obstore`, and async `open_geotiff`) with a single `tbx://<slug>/<path>`
  URI, and renamed `locations()` / `location()` to `list_locations()` / `get_location_info()`. Index `storage[location]`
  for bucket-relative paths; `write_bytes()` and `upload()` now return the written object's canonical `tbx://` URI.
- `tilebox-workflows`: **Breaking:** Replaced `StorageEventTask.once(storage_location, object_key, ...)` with
  `StorageEventTask.once(uri, event_type=...)` taking a single `tbx://<slug>/<path>` URI. `JobClient.submit()` and
  `TestRunner` resolve the location slug automatically.
- `tilebox-workflows`: **Breaking:** `Runner(cache=...)` and `Cache(...)` now take `"tbx://<slug>[/<prefix>]"` URIs for
  string targets instead of bare storage location slugs, and `Cache.prefix` has been removed. Entries are written under
  `<YYYYMMDD>/<job_id>/<name>/` directly beneath the target's path, and `Runner()` / `client.runner()` now default
  lazily to `"tbx://default/cache"` when both `cache` and `caches` are omitted (pass `cache=None` to disable).

### Fixed

- `tilebox-core`: Mapped Connect `FAILED_PRECONDITION` errors to `InvalidRequestError` instead of `InternalServerError`.

## [0.71.0] - 2026-12-17

### Added

- `tilebox-workflows`: `Runner.connect_to()` and `Client.runner()` now load cluster environment variables and secrets
  into `os.environ` during task execution and custom `RunnerContext` init, then restore `os.environ` on exit. Pass
  `load_cluster_environment=False` to opt out (required for backends without `GetClusterRunnerEnvironment`).

### Changed

- `tilebox-datasets`: `Asset.primary` is now typed `str | AssetLocation` and `Asset.alternates` is
  `Mapping[str, str | AssetLocation]`, returning plain URI strings whenever no STAC `storage_schemes`,
  `authentication_schemes`, or `alternate_name` metadata is present, and adding a read-only `Asset.href` property for
  the primary URL string.
- `tilebox-workflows`: `StorageEventTask.once()` now accepts a `StorageLocation` or storage location slug in addition
  to a `UUID`, renaming its first parameter from `storage_location_id` to `storage_location`. Slugs are resolved to a
  `UUID` when submitted through `JobClient.submit()`.

### Removed

- `tilebox-datasets`: Removed `AssetLocation.from_storage()`; pass `"tbx://<slug>/<path>"` URI strings directly to
  `Asset` or `AssetLocation` instead.
- `tilebox-datasets`: Removed deprecated APIs: the `availability` and `count` arguments on `DatasetClient.collections()`
  and `CollectionClient.info()`, `CollectionClient.load()` (use `query()`), the `"contains"` spatial filter mode alias
  (use `"filter_contains_geometry"`), the `TimeseriesDataset` and `TimeseriesCollection` legacy aliases and modules
  (use `DatasetClient` and `CollectionClient`), and `tilebox.datasets.data.TimeInterval` /
  `tilebox.datasets.data.time_interval` (import from `tilebox.datasets.query`).
- `tilebox-workflows`: Removed deprecated APIs: `ExecutionContext.submit_batch()` (use `submit_subtasks()`),
  `JobState.QUEUED` (use `JobState.SUBMITTED`), `Job.canceled` (check `job.state`), and `Job.started_at` (use
  `job.execution_stats.first_task_started_at`).

## [0.70.0] - 2026-12-11

### Added

- `tilebox-storage`: Open saved Tilebox storage locations as `obstore` stores with `Client.open_obstore()` (sync and
  async), with automatic credential renewal. Added `(location, path)` read/write helpers on `Client`, `client.assets`
  helpers with `tbx://<slug>/<path>` resolution, and typed `StorageLocation.reference` dataclasses.
- `tilebox-datasets`: Allow omitting `temporal_extent` (or one bound) in queries for open-ended time ranges. Added
  `AssetLocation.from_storage()` for `tbx://<slug>/<path>` locations, `AssetCollection.from_fields()`, and direct
  `AssetCollection` / `Sequence[Asset]` ingestion.
- `tilebox-workflows`: Expose `datasets`, `storage`, `jobs`, `display`, `job_id`, and async `aio.datasets` /
  `aio.storage` directly on `ExecutionContext` using the runner's credentials.
- `tilebox-workflows`: Configure job-scoped caches on `Runner` or `client.runner()` with `cache=` or named
  `caches={...}` backed by a storage location, local `Path`, `obstore` store, or `tilebox.workflows.Cache`. Tasks read
  and write via `context.cache` / `context.caches` (and `context.aio`) with typed decoding, nested groups, custom
  codecs, and raw `open_store()` access.
- `tilebox-workflows`: Add `tilebox.workflows.testing` (`TestRunner` plus in-memory storage, datasets, and job clients)
  for testing tasks and multi-task jobs locally, along with `Runner.tasks`.

### Changed

- `tilebox-storage`: Move dataset asset methods from `Client` onto `client.assets` (sync and async), remove the
  module-level download functions from `tilebox.storage.aio`, make `tilebox.storage.aio.Client.assets.resolve()` async,
  and default `download()` to `overwrite=True` (atomic replacement).
- `tilebox-workflows`: Move storage location lookups and event history onto `tilebox.storage.Client` (`locations()`,
  `location(slug)`, `list_events()`), and remove `create()` / `update()` for storage locations. Storage-event
  automations now take a location slug, and triggered tasks expose `storage_location_id` and `object_key`.
- Reuse HTTP connections across Tilebox RPC clients in the same process. Datasets and storage clients no longer need
  closing; closing a workflows client still flushes its tracing exporter.

### Deprecated

- `tilebox-datasets`: `Client.close()` and using `Client` as a context manager are deprecated no-ops.
- `tilebox-storage`: Passing an `Asset` directly to `Client.read_bytes()`, `iter_bytes()`, `download()`, or
  `open_geotiff()` is deprecated in favor of `client.assets.<method>()`.
- `tilebox-workflows`: `ExecutionContext.current_task` is deprecated in favor of `context.display` and `context.job_id`.
- `tilebox-workflows`: `ExecutionContext.job_cache` and legacy `JobCache` subclasses are deprecated in favor of
  `tilebox.workflows.Cache` with `context.cache` / `context.caches` (and `context.aio`).

## [0.69.0] - 2026-11-09

### Changed

- `tilebox-datasets`: Return compact `LazyMessage` wrappers for `Assets`, `Links`, `Storage`, and
  `Authentication` fields in query and `find()` results, including repeated elements. Call `.get()`
  to decode and cache the generated message; `AssetCollection.from_datapoint()` unwraps these fields
  automatically. Ingestion accepts both wrappers and generated messages, forwarding untouched payloads
  without decoding and preserving edits to decoded messages. Nested decoding errors are deferred until
  decoding. Display uses a formatter to decode sampled cells and show counts such as `Assets(23)`,
  falling back to `Assets(…)` on `ValueError`. Equality comparisons can also trigger decoding. Primitive fields
  keep their existing xarray representation.
- `tilebox-datasets`: Reduce protobuf-to-xarray conversion overhead with batched geometry decoding,
  direct UUID formatting, and a class-check fast path that retains support for dynamic message types.

### Removed

- `tilebox-grpc`: Remove the compatibility package and its release workflow after the 0.68 release.
  Use `tilebox-core` directly instead.

## [0.68.0] - 2026-10-29

### Added

- `tilebox-datasets`: Support scalar and repeated custom enums in schema definitions with `"type": "enum"`,
  `enum_values`, and optional `"repeated": True`. Ingest and query case-sensitive public strings through
  sync and async clients, including pandas and xarray inputs.
- `tilebox-datasets`: Add `field(...).contains()`, `.contains_all()`, and `.contains_any()` filters for
  queryable repeated enums. Empty `contains_all([])` matches every row; `contains_any([])` matches none.
  Negated membership includes untagged rows. Requires a backend supporting enum membership predicates.
- `tilebox-workflows`: Add `workflow` selection by reference or object to job submission and automation creation,
  and `workflows` filters to job queries. Omitting scope preserves unscoped direct-runner behavior.
- `tilebox-workflows`: Preserve task workflow IDs and inherit the executing parent's scope for children.
  Keep child scope inheritance internal to the runner and task discovery and release content unbound.
- `tilebox-workflows`: Expose workflow IDs, references, project slugs, and presence-aware legacy alias policies.
  Retain `.slug` compatibility.

### Changed

- `tilebox-datasets`: Return repeated enums, including built-ins such as SAR polarizations, as one
  `list[str]` per row in xarray object columns, preserving the returned order. Remove their extra
  `n_<field>` dimension and retain empty values as `[]`, even when the entire returned column is empty.
  Update code that indexes the former array dimension to access the per-row list instead.
  Other repeated fields keep their padded arrays.
- `tilebox-workflows`: Always create scoped-only workflows with legacy task aliases disabled.
- `tilebox-workflows`: Use `UnboundTaskIdentifier` for task metadata, runner registries, and release contents;
  keep execution scope in `TaskIdentifier` and resolve each future task's scope before merging submissions.
- `tilebox-workflows`: Rename the `Workflow` constructor field `slug` to `reference`; retain `.slug` as a read-only
  alias. Order workflows by reference, name, and ID (missing IDs first), ignoring other metadata when sorting.
- `tilebox-core`: New package to own shared Connect RPC infrastructure and protobuf-py messages, public
  `tilebox.query` interval/pagination types, and `tilebox.errors` exceptions with a common `TileboxError` base.
- `tilebox-grpc`: Retain an empty compatibility package depending on `tilebox-core>=0.68.0` for one release.
- `tilebox-datasets`, `tilebox-workflows`, and `tilebox-storage`: Depend explicitly on
  `tilebox-core`; datasets retains its scientific and LZ4 dependencies.
- `tilebox-workflows`: Remove the runtime dependency on datasets. Existing public datasets imports
  of shared intervals, pagination, and conversions remain compatible. Task interval serialization is unchanged.
- Parse ordinary Python datetimes without pandas. Strings and scientific datetime values still use pandas;
  workflows-only users need to install pandas explicitly for those inputs. Dataset installations are unchanged.
- Raise `tilebox.errors.RequestCanceledError` for remote request cancellation instead of `KeyboardInterrupt`.
- Require Tilebox sibling dependencies version 0.68.0 or newer. When upgrading from older releases,
  upgrade all installed Tilebox packages together; older releases do not enforce this minimum.
- Use Connect over HTTP/2 by default. Keep `transport="http1"` for proxies that block HTTP/2,
  and accept `transport="grpc"` as a silent alias for `"http2"`.
- Replace generated `_pb2` modules with native `_pb` modules. User-defined protobuf task
  arguments use protobuf-py messages; existing stored binary task payloads remain compatible.
- Resolve dynamic dataset schemas by descriptor content and compile scientific conversion
  plans per schema, including projected metadata-only queries.
- Bundle native OTEL response types in workflows and convert them directly into log/span
  objects. Keep the official OpenTelemetry SDK and HTTP exporters for telemetry export.
- Serve managed workers over Connect HTTP/1 with independent log streams and task calls.
  Managed workers require a CLI with Connect worker support; that CLI still supports older workers.
- `tilebox-workflows`: Show log levels first, local-time timestamps, and structured attributes in console output,
  omitting `task_id`, `trace_id`, and `span_id` only from the console. Add `disable_console_logging()` to silence
  console output without affecting exports. Rename `configure_console_logging(level=...)` to `filter_level=...`
  and default it to `logging.NOTSET` (no additional console filtering). Use `configure_log_level(logging.DEBUG)`
  to enable task DEBUG logs for both console output and Tilebox's API export.

### Deprecated

- `tilebox-datasets`: Deprecate the root `TimeseriesDataset` and `TimeseriesCollection` aliases.
  They still refer to asynchronous clients. Use `tilebox.datasets.aio.DatasetClient` and
  `CollectionClient` for the same classes, or the root `DatasetClient` and `CollectionClient`
  for synchronous code.

### Fixed

- `tilebox-workflows`: Flush and close client-owned tracing exporters when closing a client,
  without shutting down shared exporters. Release closed clients from the tracing registry.
- `tilebox-datasets`: Count each page's actual datapoints in synchronous query progress bars.

## [0.67.0] - 2026-10-28

### Changed

- `tilebox-datasets`: Require `protobuf-py>=0.7.0,<0.8` and update the protobuf-py code generator to 0.7.0. Introduced
  an upper version constraint to guard against breaking `protobuf-py` releases in the future.
- `tilebox-workflows`: Remove Google SDK Bucket support from `GoogleStorageCache`. Pass a bucket name instead;
  all storage operations use obstore with Google Auth credentials. Remove the `google-cloud-storage` test dependency.

### Fixed

- `tilebox-datasets`: Fix client imports failing with protobuf-py 0.7.0 by regenerating STAC messages
  with fully qualified well-known-type imports. The message schemas are unchanged.

## [0.66.0] - 2026-10-14

### Added

- `tilebox-datasets`: Support STAC classification bitfields on assets and bands, including inheritance,
  shared metadata lifting, and protobuf round trips.
- `tilebox-workflows`: Add workflow summaries and optional presentation metadata.
- `tilebox-storage`: Read Planetary Computer assets with automatic, lazily fetched Azure SAS credentials.
  Reuse container-scoped credentials across assets and refresh them on demand without changing asset URLs.
- `tilebox-storage`: Support Azure `abfs` and `abfss` asset locations alongside `az`, `azure`, and Azure HTTPS locations.

### Changed

- Update generated protobuf code to the latest API.
- `tilebox-workflows`: Change workflow creation to `create(name, summary, description="")`, with a required summary.
  Change updates to `update(workflow_or_slug, name=None, summary=None, description=None)`.
  The positional order is now name, summary, description. For summary and description updates,
  `None` leaves the value unchanged and `""` clears it.
- `tilebox-storage`: Require explicitly configured credential providers through `Client(s3_credentials=...)`
  for S3-authenticated asset locations.
  Asset locations without authentication metadata use unsigned cloud requests, including Azure.
- `tilebox-storage`: Reuse asset stores by backend, namespace, effective options, and credential identity,
  rather than authentication descriptions or other unused metadata.
- `tilebox-storage`: Require obstore 0.11.1 or newer and add Tenacity for bounded asynchronous signing retries.

### Fixed

- `tilebox-storage`: Preserve HTTP query parameters in request URLs instead of encoding them into object keys.
- `tilebox-storage`: Filter unsupported storage, authentication, and signing-flow combinations before checking
  for ambiguous asset access. Reject authentication schemes that are incompatible with the selected backend.

## [0.65.0] - 2026-10-09

### Added

- `tilebox-workflows`: Add `client.storage_locations()` to find, list, create, and rename AWS S3, GCS,
  Azure Blob, and local storage locations.
- `tilebox-workflows`: Format `str(storage_location)` as an S3 or GCS URL, Azure container resource ID,
  or local path.

### Changed

- `tilebox-workflows`: Replace `client.automations().storage_locations()` with `client.storage_locations().all()`.
- `tilebox-workflows`: Rename `StorageType.S3` to `AWS_S3`, `FS` to `LOCAL`, and `AZURE` to `AZURE_BLOB`.
  Rename `S3StorageLocation` to `AWSS3StorageLocation`
  and `AzureStorageLocation` to `AzureBlobStorageLocation`.
- `tilebox-workflows`: Local storage reads raise `ValueError` if the root path is an empty string, missing,
  or not a directory. Empty directories are valid; missing files raise `FileNotFoundError`.

## [0.64.0] - 2026-10-06

### Added

- `tilebox-workflows`: Enable live workflow logs in the Windows CLI and improve local worker startup on Windows and Unix.

### Changed

- `tilebox-workflows`: Remove the legacy CLI log pipe. Older Unix CLIs can still execute workflows, but require an upgrade to receive structured live logs.

### Fixed

- `tilebox-workflows`: Fix logging initialization and workflow startup with OpenTelemetry 1.45 and newer.
- `tilebox-workflows`: Always apply Tilebox service metadata to logs and traces, with explicit resource attributes overriding those defaults. Initialize tracing with the same runtime identity as logging instead of relying on OpenTelemetry's defaults.
- `tilebox-workflows`: Bound the final API log flush so stalled log exports do not delay CLI worker shutdown.
- `tilebox-workflows`: Preserve large integer attributes in live CLI logs as strings instead of dropping the log record.

## [0.63.2] - 2026-10-04

### Fixed

- `tilebox-datasets`: Display the dataset kind in sync and async dataset clients instead of always showing
  "Timeseries Dataset". Preserve the kind returned by the API; use "Dataset" when the kind is unspecified.

## [0.63.1] - 2026-10-03

### Fixed

- `tilebox-workflows`: Restore `GoogleStorageCache` support for Google SDK bucket objects, preserving their
  configured client, credentials, and request settings. Bucket-name strings continue to use obstore.

## [0.63.0] - 2026-10-03

### Added

- Support Python 3.14 across all packages.
- Test the lowest compatible direct dependencies on Python 3.11 in CI.
- `tilebox-workflows`: Read Azure blobs in storage-event tasks. Use the account and container returned by the API.
  Authenticate with Azure Identity, or use an account key or SAS token configured in the environment.
- `tilebox-workflows`: Add `AzureBlobCache(account_name, container, prefix="jobs")` with the same authentication
  as Azure automation reads. Cache groups share the store and credentials.

### Changed

- `tilebox-workflows`: List storage locations through `StorageLocationService`. Read S3, GCS, and Azure objects
  through obstore, with boto3, Google Auth, and Azure Identity handling credentials. Cloud reads now raise
  obstore/Python exceptions instead of AWS/GCP SDK exceptions. Missing objects raise `FileNotFoundError`.
- `tilebox-workflows`: Replace the Google storage SDK dependency with `google-auth[requests]` and add `azure-identity`.
  Import cloud authentication libraries only when needed and reuse cloud storage clients between automation reads.
- `tilebox-workflows`: Use obstore and Google Auth for `GoogleStorageCache`. Pass a bucket name instead of a
  Google SDK bucket object. Cache groups share the same store and credentials.
- `tilebox-workflows`: Use obstore for `AmazonS3Cache`, with the same boto3 session credentials as automation reads.
  Cache groups share the store and credentials instead of creating new S3 clients.
- Require Python 3.11 or newer across all packages, removing Python 3.10 compatibility code and typing backfills.
- `tilebox-storage`: Replace legacy synchronous client patching with explicit wrappers using `asyncio.run()`.
  When called inside a running event loop (including notebooks), run the operation in a worker thread instead.
  Remove the internal `syncify` helper and the `nest-asyncio2` dependency from `tilebox-grpc`.
- Raise dependency minimums to remove obsolete compatibility workarounds: boto3 1.40.2, OpenTelemetry 1.43.0
  (logging instrumentation 0.64b0), and pyqwest 0.7.0.
- `tilebox-datasets`: Require NumPy 1.25, pandas 2.2.2, xarray 2024.6, and Shapely 2.0.6 or newer.
- Require protobuf 6.31.0 for repeated-field descriptors and protobuf-py 0.2.0 for integer-to-float serialization.
- `tilebox-workflows`: Make interactive notebook progress an optional `notebook` extra; without it, jobs display
  as plain text. Move S3 type stubs to development dependencies and use standard-library local timezone conversion.
- Remove unused runtime dependencies: `grpcio-status`, `cftime`, and storage's `folium` and redundant `shapely`
  requirement. Install `cftime` separately if your own xarray processing uses non-standard calendars.

### Fixed

- `tilebox-workflows`: Use S3 bucket regions from API metadata or discover them with `HeadBucket`.
  `AmazonS3Cache` also accepts `region=` to skip discovery. Let botocore refresh temporary credentials.
- `tilebox-workflows`: Preserve cloud cache permission, network, and backend errors instead of reporting cache misses.
- Require `grpcio>=1.84.0` for the memory-exhaustion fixes in
  [GHSA-hf3w-6hpw-qp67](https://github.com/grpc/grpc/security/advisories/GHSA-hf3w-6hpw-qp67).
  macOS CLI authentication may still emit native fork diagnostics during successful reads.
- `tilebox-workflows`: Fix GCS automation reads when the API returns a bucket name without a project prefix.
- Explicitly trust system certificates for Connect HTTP/1 transports with pyqwest 0.7 and newer.

## [0.62.0] - 2026-09-16

### Added

- `tilebox-workflows`: Log task-input values, including dataclasses, paths, and geospatial objects, as structured
  attributes through `context.logger`. Unsupported values fall back to text instead of failing task execution.
- `tilebox-workflows`: Disable local console output for direct runners with
  `configure_console_logging(enabled=False)` while continuing to export logs to Tilebox and configured backends.

### Changed

- `tilebox-datasets`, `tilebox-workflows`: Use `TILEBOX_API_URL` as the default API URL when no explicit client URL
  is provided, falling back to production when the environment variable is unset or empty.
- `tilebox-workflows`: Configure runner logging automatically, with release-runner logs available through the CLI
  and direct-runner logs printed to stdout by default.
- `tilebox-workflows`: Control task log verbosity independently of Tilebox diagnostics. Task logs default to `INFO`
  and follow `TILEBOX_LOG_LEVEL` or the CLI's `--log-level`; diagnostics default to `ERROR`, with `TILEBOX_DEBUG=true`
  enabling debug messages. Override both settings in Python with
  `observability.logging.configure_log_level(level, tilebox_debug=False)`.
- `tilebox-workflows`: Export logs to additional OpenTelemetry backends or customize console output without
  interrupting logging to Tilebox or the CLI.
- `tilebox-datasets`: Send user notices to stderr, keeping stdout available for program output. Disable colors
  automatically when output is redirected or `NO_COLOR` is set.

### Deprecated

- `tilebox-workflows`: `Client.configure_logging()` is no longer needed and has no effect. Use
  `observability.logging.configure_log_level()` to change log levels.

## [0.61.0] - 2026-09-04

### Added

- `tilebox-grpc`: Add runtime and execution environment metadata to all API requests using the `Tilebox-Client` header.
- `tilebox-datasets`: Add explicit `filter_contains_geometry` and `geometry_contains_filter` spatial query modes, 
  deprecated the legacy `contains` mode which is an alias for `filter_contains_geometry`.
- `tilebox-workflows`: Add task ID filters to job log and span queries and severity filters to job log queries.
- `tilebox-workflows`: Allow querying jobs without specifying a temporal extent.

### Fixed

- `tilebox-datasets`: Allow `iter_datapoints()` to handle empty query results.
- `tilebox-workflows`: Make built-in worker state safe for concurrent task execution in a shared Python runtime and
  document the concurrency contract for custom runner contexts, caches, and shared task state.

## [0.60.0] - 2026-08-25

### Changed

- `tilebox-datasets`: Dataset queries now return short enum names as strings (for example, `HH`) instead of numeric
  values with a name mapping in the xarray variable attributes. Repeated enum fields can now be queried and
  round-tripped through all supported ingestion inputs.

## [0.59.0] - 2026-08-18

### Added

- `tilebox-workflows`: Added support for asynchronous task `execute()` methods, allowing tasks to await async APIs
  directly.
- `tilebox-workflows`: Added typed task-input serialization for the following types and libraries:
  - Python primitives and containers: `None`, `bool`, `int`, `float`, `str`, `bytes`, `bytearray`, `list`, `tuple`,
    `dict`, `set`, and `frozenset`, including nested dataclasses, enums, unions, and optional values.
  - Python standard-library value types: `datetime`, `date`, `time`, `timedelta`, `UUID`, `Decimal`, `PurePath`
    subclasses such as `Path`, and `ZoneInfo`.
  - Protobuf `Message` types, including messages nested in dataclasses and containers.
  - Shapely geometry types, including points, lines, linear rings, polygons, multi-geometries, and geometry
    collections.
  - `affine.Affine` and `pyproj.CRS`.
  - ODC Geo `CRS`, `Geometry`, `BoundingBox`, `XY`, `Resolution`, `Index2d`, `Shape2d`, `GeoBox`, `GeoboxTiles`, and
    `AnchorEnum`.
  - Tilebox Datasets `TimeInterval`, `IDInterval`, and `SpatialFilter`.
  - Raster windows from Rasterio and async-geotiff when the corresponding optional library is installed.

### Changed

- `tilebox-workflows`: job responses no longer include task summaries.
- `tilebox-workflows`: Use `GetJob` for live notebook progress updates

### Fixed

- `tilebox-workflows`: Propagate the task ID to all OpenTelemetry sub-spans created during task execution.

## [0.58.0] - 2026-07-31

### Added

- `tilebox-datasets`: Added `AssetCollection.from_datapoint()` for resolving STAC assets and their generated metadata,
  storage, and authentication messages from queried datapoints.
- `tilebox-datasets`: Added `Asset`, `Band`, and `AssetLocation` authoring types together with
  `AssetCollection.from_assets()` and `AssetCollection.to_fields()` for compiling optimized STAC asset metadata for
  ingestion, plus common string-valued `MediaType` constants.
- `tilebox-datasets`: Added public schema field types for creating datasets containing supported STAC Assets, Storage,
  Authentication, Links, Provider, and ProcessingSoftware messages, with aliases for Geometry and UUID fields.
- `tilebox-storage`: Added async asset resolution, reading, downloading, and GeoTIFF access backed by object stores.

## [0.57.0] - 2026-07-27

### Added

- `tilebox-datasets`: Added typed server-side dataset query filters with comparison, logical, and null-check
  expressions through `field()` and the `filter` query argument.

### Fixed

- `tilebox-datasets`: Preserve unsupported protobuf message fields, including STAC well-known types, as object-valued
  xarray variables instead of failing dataset queries.

## [0.56.0] - 2026-07-16

### Added

- `tilebox-datasets`: Added dataset field annotations for source JSON pointers, queryable fields, JSON Schema references,
  and semantic roles, including STAC mappings for well-known dataset fields.

### Changed

- `tilebox-workflows`: Reduced import-time overhead for release runners by lazily loading optional heavy dependencies
  such as datasets, pandas, cloud SDKs, notebook widgets, and runtime/observability modules until they are needed.
- `tilebox-datasets`: Reduced import-time overhead by lazily exporting the root and async client APIs and deferring
  pandas/xarray imports in time interval parsing until parsing requires them.
- `tilebox-storage`: Reduced startup overhead by lazily exporting sync storage clients and deferring geospatial,
  notebook, object-store, cloud SDK, HTTP, and progress-display dependencies until storage operations require them.

### Fixed

- `tilebox-workflows`: Allow task `execute()` methods to use a `-> None` return annotation when postponed annotation
  evaluation is enabled.
- `tilebox-datasets` and `tilebox-workflows`: Generate validation-blind protobuf messages without vendoring
  `buf.validate`, avoiding duplicate descriptor conflicts when applications use their own generated validation rules.

## [0.55.0] - 2026-07-01

### Added

- `tilebox-workflows`: Added workflow management client methods for creating, listing, finding, updating, and deleting
  workflows.
- `tilebox-workflows`: Added workflow release deployment client methods for unpublishing, deploying, and undeploying
  releases.
- `tilebox-workflows`: Added `ClusterClient.update()` and optional cluster slugs for `ClusterClient.create()`
- `tilebox-workflows`: Cluster slug filters for `JobClient.query()`.

## [0.54.0] - 2026-06-17

### Added

- `tilebox-datasets` and `tilebox-workflows`: Added optional `transport="http1"` client configuration to use a
  fallback protocol over HTTP/1.1 for networks that do not handle gRPC over HTTP/2 correctly.
- `tilebox-worklows`: Added `runner.connect_to` as updated API for the direct runner mode.

## [0.53.0] - 2026-06-05

### Added

- `tilebox-workflows`: Added worker runtime mode for executing registered tasks over the worker RPC service, backed by a
  shared task executor facade used by both worker and polling runners.

## [0.52.0] - 2026-05-08

### Added

- `tilebox-workflows`: Added automatic OpenTelemetry-based logging and tracing instrumentation to a Tilebox
  observability backend.
- `tilebox-workflows`: Added `ExecutionContext.logger` and `ExecutionContext.tracer` access for task implementations to
  emit structured logs and custom spans during task execution.
- `tilebox-workflows`: Added `JobClient.query_logs()` and `JobClient.query_spans()` to fetch telemetry for a job, with
  list-like results that can be converted to pandas DataFrames via `to_pandas()`.

## [0.51.0] - 2026-04-07

### Changed

- `tilebox-storage`: Replaced `httpx` with `niquests` for ASF HTTP downloads.

### Fixed

- `tilebox-storage`: Fixed an issue with the Copernicus storage client that prevented downloading granules pointing to the Copernicus OData thumbnail endpoint. (All granules ingested from March 2026 onwards).

## [0.50.1] - 2026-04-01

### Added

- `tilebox-datasets`: Allow anonymous access to open data datasets.

## [0.50.0] - 2026-03-06

### Added

- `tilebox-datasets`: Added dataset-level `find` and `query` methods on both sync and async `DatasetClient` to query
  across multiple collections.


## [0.49.0] - 2026-02-19

### Added

- `tilebox-workflows`: Added ability to mark tasks as optional. Optional tasks will not fail the job if they fail and
  tasks that depend on them will still execute even if they fail, allowing for a job to complete even if some tasks fail.
- `tilebox-workflows`: Added a `task_states` parameter to `JobClient.query`, to allow filtering jobs by whether they
  contain tasks in one of the given state.

## [0.48.0] - 2026-01-29

### Added

- `tilebox-storage`: Added a `LocalFileSystemStorageClient` to access data on a local file system, a mounted network file
system or a syncified directory with a remote file system (e.g. Dropbox, Google Drive, etc.).
- `tilebox-workflows`: Added an `ObstoreCache` implementation for the task cache powered by `obstore`.

### Changed

- `tilebox-storage`: Renamed the existing `StorageClient` base class in `tilebox.storage.aio` to `CachingStorageClient`
to accomodate the new `StorageClient` base class that does not provide caching, since `LocalFileSystemStorageClient` is
the first client that does not cache data (since it's already on the local file system).

## [0.47.0] - 2026-01-28

### Added

`tilebox-datasets` and `tilebox-workflows`: Added support for pandas v3.

### Changed

- `tilebox-datasets`: The `create_dataset` method of the `Client` has been removed. Use `create_or_update_dataset` instead.

### Fixed

- `tilebox-storage`: Fixed a bug on Windows, where the `CopernicusStorageClient` and `USGSLandsatStorageClient` were
  unable to download products due to an incorrect path separator in the underlying S3 paths.

## [0.46.0] - 2025-12-04

### Added

- `tilebox-datasets`: Added `create_dataset` method to `Client` to create a new dataset.

## [0.45.0] - 2025-11-17

### Added

- `tilebox-workflows`: Added `execution_stats` to the `Job` object to provide programmatic access to a job's execution
  statistics.
- `tilebox-workflows`: Added query filters to the `JobClient.query` method to filter jobs by multiple automation ids,
  job state, and job name.
- `tilebox-workflows`: Added additional JobState values to indicate a job's current state and progress more accurately.
- `tilebox-workflows`: Removed the restriction of `64` subtasks per task.

### Changed

- `tilebox-workflows`: Deprecated the `job.canceled` property, which will be removed in a future version. The
  equivalent expression behavior for the old `job.canceled` is `(job.state in (JobState.CANCELED, JobState.FAILED)`.
- `tilebox-workflows`: Deprecated the `job.started_at` property, which will be removed in a future version. The
  equivalent information is available in `job.execution_stats.first_task_started_at` instead.
- `tilebox-workflows`: The `JobState.QUEUED` enum value has been renamed in favor of the more accurate
  `JobState.SUBMITTED`. The `QUEUED` value is still available as an alias for `SUBMITTED` for backwards compatibility,
  but will be removed in a future version.
- `tilebox-workflows`: Switched to an updated internal `TaskSubmission` message format that allows for more efficient
  submission of a very large number of tasks.

## [0.44.0] - 2025-09-18

### Added

- `tilebox-workflows`: Added `progress_indicators` to the query response of `JobClient.find` to provide programmatic
  access to a job's progress indicators.
- `tilebox-workflows`: Added an `ipywidgets` based interactive display for Job objects for interactive environments like
  Jupyter notebooks.

## [0.43.0] - 2025-09-12

### Added

- `tilebox-workflows`: Added progress tracking support to the `TaskRunner`.

## [0.42.0] - 2025-08-22

### Added

- `tilebox-storage`: Added `USGSLandsatStorageClient` to download landsat data from the USGS Landsat S3 bucket.
- `tilebox-storage`: Storage client now support concurrent downloads of multiple objects, controlled by the
  `max_concurrent_downloads` parameter.
- `tilebox-storage`: Added `quicklook` and `download_quicklook` methods to the `CopernicusStorageClient` to download and
  display preview images for Sentinel data.

### Fixed

- `tilebox-workflows`: Registering duplicate task identifiers with a task runner now raises a `ValueError` instead of
  overwriting the existing task.
- `tilebox-workflows`: Fixed a bug where the `deserialize_task` function would fail to deserialize nested dataclasses or
  protobuf messages that are wrapped in an `Optional` or `Annotated` type hint.
- `tilebox-workflows`: Calling `configure_otel_tracing` and `configure_otel_logging` multiple times correctly configures
  multiple exporters instead of overwriting the existing ones.

## [0.41.0] - 2025-08-01

### Added

- `tilebox-workflows`: Task runners now support receiving a suggested idling duration from the workflows API

### Fixed

- `tilebox-workflows`: Change task lease extension logging message to `DEBUG` level

## [0.40.0] - 2025-07-29

### Added

- Added `NetworkError` and `NetworkTimeoutError` exceptions classes to indicate network related errors in grpc calls.

### Changed

- Dropped support for `protobuf v5` and below, minimum supported version is now `protobuf>=6`.

### Fixed

- `tilebox-workflows`: Fix opentelemetry logging and tracing initialization on Windows, which was relying on `os.uname`,
  a stdlib function that does not exist on Windows python SDKs.

## [0.39.0] - 2025-07-16

### Added

- `tilebox-workflows`: Added `cancel_jobs` argument to `AutomationClient.delete` to optionally cancel all currently queued or running jobs of the automation.

### Changed

- `tilebox-datasets`: Changed `TimeInterval` and `TimeIntervalLike` imports from `tilebox.datasets.data` to `tilebox.datasets.query`.

## [0.38.0] - 2025-06-24

### Added

- `tilebox-datasets`: Added `delete_collection` method to `DatasetClient` to delete a collection.
- `tilebox-workflows`: Added support for nested dataclasses and protobuf messages inside a `list`, `dict` or `tuple`
  as task arguments.

## [0.37.1] - 2025-06-10

### Fixed

- `tilebox-datasets`: Fixed a bug in `TimeseriesDatasetChunk.from_message` relying on incorrect bool assumptions about
  missing protobuf fields.
- `tilebox-grpc`: More robust parsing of GRPC channel URLs.
- `tilebox-workflows`: Fixed a bug in the timeseries interceptor that resulted in an error when accessing a collection.

## [0.37.0] - 2025-06-06

### Changed

- Dropped support for legacy Tilebox datasets, no longer necessary since all datasets have been migrated on the server.

## [0.36.1] - 2025-06-04

### Changed

- Changed the `runner` method of the `Client` to take an optional `cluster` argument. If not provided, the default cluster will be used.
- Changed the `create_cron_automation` and `create_storage_event_automation` methods of the `AutomationClient` to take an optional `cluster` argument. If not provided, the default cluster will be used.
- Changed the `submit` method of the `JobClient` to take an optional `cluster` argument. If not provided, the default cluster will be used.

## [0.36.0] - 2025-05-27

## Added

- Added `query` method to `JobClient` to query jobs in a given temporal extent and filter by automation id

## [0.35.0] - 2025-04-29

## Added

- Support for ingestion of enum values into datasets
- Pagination support for ingestion / deletion of large numbers of datapoints

## Changed

- Renamed `TimeseriesDataset` to `DatasetClient`
- Renamed `TimeseriesCollection` to `CollectionClient`

## [0.34.0] - 2025-04-15

## Added

- Added spatial-query support via new `query` method in `TimeseriesDatasetCollection`
- Added `submit_subtasks` method to `TaskRunner`
- Added deprecation warning for `submit_batch` method to `TaskRunner`

## [0.33.1] - 2025-04-01

### Changed

- Replaced Job field `completed` by `state`

## [0.33.0] - 2025-03-21

### Added

- Support for custom datasets
- `collection.ingest` method to ingest data into a collection
  - ingest takes data in the form of either a `xarray.Dataset`, a `pandas.DataFrame` or a dictionary of Iterables
    (which will be converted to a `pandas.DataFrame` using its constructor)
- `collection.delete` method to delete datapoints from a collection

## [0.32.1] - 2025-03-11

### Changed

- Update protobuf due to server side refactoring

## [0.32.0] - 2025-03-11

### Added

- Add `get_or_create_collection` and `create_collection` method to timeseries dataset
- Added deprecation warning for `availability` and `count` for collection info
- Add dataset_type protobuf files

## [0.31.0] - 2025-02-12

### Added

- Added `list_objects` method to storage clients to list available objects for a given datapoint.
- Added `download_objects` method to storage clients to download a subset of the available objects for a given datapoint.

## [0.30.2] - 2025-01-27

### Changed

- Renamed recurrent tasks to automations.

## [0.30.1] - 2025-01-10

### Added

- Added `_load_page` method to `TimeseriesCollection` to easily allow individual pages, allowing to not do auto-pagination for use cases where it is not needed.
- Added docstrings to the dataset client constructors.

## [0.30.0] - 2024-11-29

### Changed

- Removed `async` API for `tilebox-workflows`.
- Changed argument order of create recurrent task methods to be consistent with the job client.

## [0.29.0] - 2024-11-14

### Added

- Added support for Python `3.12` and `3.13`

### Fixed

- `tilebox-grpc`: Fixed a dependency version error resulting in an outdated version of the package being installed by `pip` by default.
- `tilebox-workflows`: Fixed a bug where `grpc` errors were not wrapped in Tilebox Python exceptions.

## [0.28.0] - 2024-10-12

### Added

- Added `SubscriptionLimitExceededError` error to indicate subscription rate limiting related errors.

### Changed

- `client.dataset` method of the datasets client now takes a dataset slug instead of an id as input argument
- Changed default value of `count` for the `collection.info` method to `True`, since it's no longer an expensive operation

## [0.27.2] - 2024-10-05

### Added

- Added `format` method to `TimeInterval` to format the interval as a string with custom precision and with or without the endpoint chars.

### Fixed

- `tilebox-workflows`: Fixed a bug where the root logger was not set to DEBUG level, which would cause all DEBUG messages to be discarded.

## [0.27.1] - 2024-10-04

### Fixed

- Properly offload datapoint parsing to a background thread during `load` in the async client.
- Progress callbacks during `load` are now always done from the main thread in the sync client.
  This resolves an issue when using it in `streamlit` to update a progress bar, since interacting with
  streamlit widgets from a background thread is not allowed without setting some streamlit context in the background
  thread.
- Accept any return type for show_progress callbacks in `load`

## [0.27.0] - 2024-10-02

### Changed

- Refactored timeseries dataset to a proper sync / async client containing correct types.

## [0.26.0] - 2024-09-30

### Added

- Create collection RPC stub and service method
- Ingest and delete datapoints RPC stubs and service methods
- Configure a default console logger if `get_logger()` is called without any configured loggers.
- Callback function for reporting progress percentage for timeseries datasets `.load()` method.

### Changed

- Updated TimeInterval and TimeChunk tasks to use protobuf messages from datasets package.

## [0.25.1] - 2024-09-12

### Added

- Added descriptions for the pypi.org pages of the packages.

## [0.25.0] - 2024-08-12

### Added

- Initial version of the tilebox python library
- Released under the [MIT](https://opensource.org/license/mit) license.
- Released packages: `tilebox-datasets`, `tilebox-workflows`, `tilebox-storage`, `tilebox-grpc`

[Unreleased]: https://github.com/tilebox/tilebox-python/compare/v0.72.0...HEAD
[0.72.0]: https://github.com/tilebox/tilebox-python/compare/v0.71.0...v0.72.0
[0.71.0]: https://github.com/tilebox/tilebox-python/compare/v0.70.0...v0.71.0
[0.70.0]: https://github.com/tilebox/tilebox-python/compare/v0.69.0...v0.70.0
[0.69.0]: https://github.com/tilebox/tilebox-python/compare/v0.68.0...v0.69.0
[0.68.0]: https://github.com/tilebox/tilebox-python/compare/v0.67.0...v0.68.0
[0.67.0]: https://github.com/tilebox/tilebox-python/compare/v0.66.0...v0.67.0
[0.65.0]: https://github.com/tilebox/tilebox-python/compare/v0.64.0...v0.65.0
[0.64.0]: https://github.com/tilebox/tilebox-python/compare/v0.63.2...v0.64.0
[0.63.2]: https://github.com/tilebox/tilebox-python/compare/v0.63.1...v0.63.2
[0.63.1]: https://github.com/tilebox/tilebox-python/compare/v0.63.0...v0.63.1
[0.63.0]: https://github.com/tilebox/tilebox-python/compare/v0.62.0...v0.63.0
[0.61.0]: https://github.com/tilebox/tilebox-python/compare/v0.60.0...v0.61.0
[0.60.0]: https://github.com/tilebox/tilebox-python/compare/v0.59.0...v0.60.0
[0.59.0]: https://github.com/tilebox/tilebox-python/compare/v0.58.0...v0.59.0 
[0.58.0]: https://github.com/tilebox/tilebox-python/compare/v0.57.0...v0.58.0 
[0.57.0]: https://github.com/tilebox/tilebox-python/compare/v0.56.0...v0.57.0
[0.56.0]: https://github.com/tilebox/tilebox-python/compare/v0.55.1...v0.56.0
[0.55.1]: https://github.com/tilebox/tilebox-python/compare/v0.55.0...v0.55.1
[0.55.0]: https://github.com/tilebox/tilebox-python/compare/v0.54.0...v0.55.0
[0.54.0]: https://github.com/tilebox/tilebox-python/compare/v0.53.0...v0.54.0
[0.53.0]: https://github.com/tilebox/tilebox-python/compare/v0.52.0...v0.53.0
[0.52.0]: https://github.com/tilebox/tilebox-python/compare/v0.51.0...v0.52.0
[0.51.0]: https://github.com/tilebox/tilebox-python/compare/v0.50.1...v0.51.0
[0.50.1]: https://github.com/tilebox/tilebox-python/compare/v0.50.0...v0.50.1
[0.50.0]: https://github.com/tilebox/tilebox-python/compare/v0.49.0...v0.50.0
[0.49.0]: https://github.com/tilebox/tilebox-python/compare/v0.48.0...v0.49.0
[0.48.0]: https://github.com/tilebox/tilebox-python/compare/v0.47.0...v0.48.0
[0.47.0]: https://github.com/tilebox/tilebox-python/compare/v0.46.0...v0.47.0
[0.46.0]: https://github.com/tilebox/tilebox-python/compare/v0.45.0...v0.46.0
[0.45.0]: https://github.com/tilebox/tilebox-python/compare/v0.44.0...v0.45.0
[0.44.0]: https://github.com/tilebox/tilebox-python/compare/v0.43.0...v0.44.0
[0.43.0]: https://github.com/tilebox/tilebox-python/compare/v0.42.0...v0.43.0
[0.42.0]: https://github.com/tilebox/tilebox-python/compare/v0.41.0...v0.42.0
[0.41.0]: https://github.com/tilebox/tilebox-python/compare/v0.40.0...v0.41.0
[0.40.0]: https://github.com/tilebox/tilebox-python/compare/v0.39.0...v0.40.0
[0.39.0]: https://github.com/tilebox/tilebox-python/compare/v0.38.0...v0.39.0
[0.38.0]: https://github.com/tilebox/tilebox-python/compare/v0.37.1...v0.38.0
[0.37.1]: https://github.com/tilebox/tilebox-python/compare/v0.37.0...v0.37.1
[0.37.0]: https://github.com/tilebox/tilebox-python/compare/v0.36.1...v0.37.0
[0.36.1]: https://github.com/tilebox/tilebox-python/compare/v0.36.0...v0.36.1
[0.36.0]: https://github.com/tilebox/tilebox-python/compare/v0.35.0...v0.36.0
[0.35.0]: https://github.com/tilebox/tilebox-python/compare/v0.34.0...v0.35.0
[0.34.0]: https://github.com/tilebox/tilebox-python/compare/v0.33.1...v0.34.0
[0.33.1]: https://github.com/tilebox/tilebox-python/compare/v0.33.0...v0.33.1
[0.33.0]: https://github.com/tilebox/tilebox-python/compare/v0.32.1...v0.33.0
[0.32.1]: https://github.com/tilebox/tilebox-python/compare/v0.32.0...v0.32.1
[0.32.0]: https://github.com/tilebox/tilebox-python/compare/v0.31.0...v0.32.0
[0.31.0]: https://github.com/tilebox/tilebox-python/compare/v0.30.2...v0.31.0
[0.30.2]: https://github.com/tilebox/tilebox-python/compare/v0.30.1...v0.30.2
[0.30.1]: https://github.com/tilebox/tilebox-python/compare/v0.30.0...v0.30.1
[0.30.0]: https://github.com/tilebox/tilebox-python/compare/v0.29.0...v0.30.0
[0.29.0]: https://github.com/tilebox/tilebox-python/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/tilebox/tilebox-python/compare/v0.27.2...v0.28.0
[0.27.2]: https://github.com/tilebox/tilebox-python/compare/v0.27.1...v0.27.2
[0.27.1]: https://github.com/tilebox/tilebox-python/compare/v0.27.0...v0.27.1
[0.27.0]: https://github.com/tilebox/tilebox-python/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/tilebox/tilebox-python/compare/v0.25.1...v0.26.0
[0.25.1]: https://github.com/tilebox/tilebox-python/compare/v0.25.0...v0.25.1
[0.25.0]: https://github.com/tilebox/tilebox-python/releases/tag/v0.25.0
