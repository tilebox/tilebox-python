"""Fixture-backed in-memory datasets fake shared between sync and async task clients."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Self
from uuid import UUID, uuid4

from tilebox.errors import NotFoundError

_MISSING: Any = object()


def _as_uuid(value: str | UUID) -> UUID:
    if isinstance(value, UUID):
        return value
    return UUID(value)


def _lookup_in_xarray_dataset(dataset: Any, datapoint_id: UUID) -> Any:
    """Best-effort lookup by ``id`` coordinate on an xarray.Dataset without importing xarray."""
    coords = getattr(dataset, "coords", None)
    data_vars = getattr(dataset, "data_vars", None)
    if coords is None or data_vars is None:
        return _MISSING
    if "id" in coords:
        ids_array = coords["id"]
    elif "id" in data_vars:
        ids_array = data_vars["id"]
    else:
        return _MISSING

    dims = getattr(ids_array, "dims", ())
    if not dims:
        raw_id = ids_array.item() if hasattr(ids_array, "item") else ids_array
        if str(raw_id) == str(datapoint_id):
            return dataset
        return _MISSING

    dim = dims[0]
    values = ids_array.values if hasattr(ids_array, "values") else ids_array
    target = str(datapoint_id)
    for idx, candidate in enumerate(values):
        if str(candidate) == target:
            return dataset.isel({dim: idx})
    return _MISSING


def _estimate_ingest_count(data: Any) -> int:
    sizes = getattr(data, "sizes", None)
    if isinstance(sizes, Mapping) and "time" in sizes:
        return int(sizes["time"])
    if isinstance(data, Mapping):
        if not data:
            return 0
        first = next(iter(data.values()))
        return len(first) if hasattr(first, "__len__") else 1
    if hasattr(data, "__len__") and not isinstance(data, (str, bytes)):
        return len(data)
    return 1


@dataclass(frozen=True, slots=True)
class DatasetQuery:
    """Recorded ``query()`` or ``load()`` call against :class:`InMemoryDatasets`."""

    dataset: str
    collection: str | None
    kwargs: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class DatasetFind:
    """Recorded ``find()`` call against :class:`InMemoryDatasets`."""

    dataset: str
    collection: str | None
    datapoint_id: UUID
    skip_data: bool


@dataclass(frozen=True, slots=True)
class DatasetIngest:
    """Recorded ``ingest()`` call against :class:`InMemoryDatasets`."""

    dataset: str
    collection: str
    data: Any
    allow_existing: bool


class _CollectionFixture:
    def __init__(self, *, query: Any = _MISSING, by_id: Mapping[str | UUID, Any] | None = None) -> None:
        self.query_result = query
        self.by_id: dict[UUID, Any] = {_as_uuid(k): v for k, v in (by_id or {}).items()}


class _DatasetsBacking:
    def __init__(self) -> None:
        self._datasets: dict[str, dict[str, _CollectionFixture]] = {}
        self.queries: list[DatasetQuery] = []
        self.finds: list[DatasetFind] = []
        self.ingested: list[DatasetIngest] = []

    def add(
        self,
        dataset_slug: str,
        collection_name: str,
        *,
        query: Any = _MISSING,
        by_id: Mapping[str | UUID, Any] | None = None,
    ) -> None:
        collections = self._datasets.setdefault(dataset_slug, {})
        existing = collections.get(collection_name)
        if existing is None:
            collections[collection_name] = _CollectionFixture(query=query, by_id=by_id)
        else:
            if query is not _MISSING:
                existing.query_result = query
            if by_id is not None:
                for key, value in by_id.items():
                    existing.by_id[_as_uuid(key)] = value

    def ensure_dataset(self, slug: str) -> dict[str, _CollectionFixture]:
        return self._datasets.setdefault(slug, {})

    def get_dataset(self, slug: str) -> dict[str, _CollectionFixture]:
        collections = self._datasets.get(slug)
        if collections is None:
            raise NotFoundError(
                f"Dataset {slug!r} is not configured in InMemoryDatasets. "
                f"Seed it with datasets.add({slug!r}, collection_name, ...) or pass datasets=... to TestRunner."
            )
        return collections

    def get_collection(self, dataset_slug: str, collection_name: str) -> _CollectionFixture:
        collections = self.get_dataset(dataset_slug)
        fixture = collections.get(collection_name)
        if fixture is None:
            raise NotFoundError(
                f"Collection {collection_name!r} is not configured in dataset {dataset_slug!r}. "
                f"Seed it with datasets.add({dataset_slug!r}, {collection_name!r}, ...)."
            )
        return fixture

    def find_in_collection(
        self, dataset_slug: str, collection_name: str, datapoint_id: str | UUID, *, skip_data: bool = False
    ) -> Any:
        uid = _as_uuid(datapoint_id)
        fixture = self.get_collection(dataset_slug, collection_name)
        self.finds.append(DatasetFind(dataset_slug, collection_name, uid, skip_data))
        if uid in fixture.by_id:
            return fixture.by_id[uid]
        if fixture.query_result is not _MISSING and not callable(fixture.query_result):
            found = _lookup_in_xarray_dataset(fixture.query_result, uid)
            if found is not _MISSING:
                return found
        raise NotFoundError(f"No such datapoint {uid} in {dataset_slug}/{collection_name}")

    def find_in_dataset(
        self,
        dataset_slug: str,
        datapoint_id: str | UUID,
        collections: Sequence[Any] | None = None,
        *,
        skip_data: bool = False,
    ) -> Any:
        uid = _as_uuid(datapoint_id)
        all_collections = self.get_dataset(dataset_slug)
        names = [getattr(c, "name", c) for c in collections] if collections is not None else list(all_collections)
        self.finds.append(DatasetFind(dataset_slug, None, uid, skip_data))
        for name in names:
            fixture = all_collections.get(str(name))
            if fixture is None:
                continue
            if uid in fixture.by_id:
                return fixture.by_id[uid]
            if fixture.query_result is not _MISSING and not callable(fixture.query_result):
                found = _lookup_in_xarray_dataset(fixture.query_result, uid)
                if found is not _MISSING:
                    return found
        raise NotFoundError(f"No such datapoint {uid} in {dataset_slug}")

    def query_collection(self, dataset_slug: str, collection_name: str, kwargs: dict[str, Any]) -> Any:
        fixture = self.get_collection(dataset_slug, collection_name)
        self.queries.append(DatasetQuery(dataset_slug, collection_name, MappingProxyType(dict(kwargs))))
        if fixture.query_result is _MISSING:
            raise RuntimeError(
                f"No query fixture configured for {dataset_slug!r}/{collection_name!r}. "
                f"Pass query=... to datasets.add({dataset_slug!r}, {collection_name!r}, query=...)."
            )
        if callable(fixture.query_result):
            return fixture.query_result(**kwargs)
        return fixture.query_result

    def query_dataset(self, dataset_slug: str, kwargs: dict[str, Any]) -> Any:
        all_collections = self.get_dataset(dataset_slug)
        requested = kwargs.get("collections")
        if requested is None:
            names = list(all_collections)
        elif isinstance(requested, Mapping):
            names = list(requested)
        else:
            names = [str(getattr(c, "name", c)) for c in requested]

        self.queries.append(DatasetQuery(dataset_slug, None, MappingProxyType(dict(kwargs))))
        if len(names) == 1 and names[0] in all_collections:
            fixture = all_collections[names[0]]
            if fixture.query_result is not _MISSING:
                if callable(fixture.query_result):
                    return fixture.query_result(**kwargs)
                return fixture.query_result
        raise RuntimeError(
            f"Dataset-level query on {dataset_slug!r} requires a single seeded collection with query=..., "
            "or a custom datasets fake."
        )

    def ingest(self, dataset_slug: str, collection_name: str, data: Any, *, allow_existing: bool = True) -> list[UUID]:
        self.get_collection(dataset_slug, collection_name)
        recorded = list(data) if isinstance(data, Iterator) else data
        self.ingested.append(DatasetIngest(dataset_slug, collection_name, recorded, allow_existing))
        return [uuid4() for _ in range(_estimate_ingest_count(recorded))]


class InMemoryCollection:
    def __init__(self, backing: _DatasetsBacking, dataset_slug: str, name: str) -> None:
        self._backing = backing
        self._dataset_slug = dataset_slug
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def find(self, datapoint_id: str | UUID, skip_data: bool = False) -> Any:
        return self._backing.find_in_collection(self._dataset_slug, self._name, datapoint_id, skip_data=skip_data)

    def load(
        self,
        temporal_extent: Any,
        *,
        skip_data: bool = False,
        show_progress: Any = False,
    ) -> Any:
        return self.query(temporal_extent=temporal_extent, skip_data=skip_data, show_progress=show_progress)

    def query(self, **kwargs: Any) -> Any:
        return self._backing.query_collection(self._dataset_slug, self._name, kwargs)

    def ingest(self, data: Any, allow_existing: bool = True, *, show_progress: Any = False) -> list[UUID]:  # noqa: ARG002
        return self._backing.ingest(self._dataset_slug, self._name, data, allow_existing=allow_existing)


class InMemoryDataset:
    def __init__(self, backing: _DatasetsBacking, slug: str) -> None:
        self._backing = backing
        self._slug = slug

    @property
    def slug(self) -> str:
        return self._slug

    @property
    def name(self) -> str:
        return self._slug

    def collections(
        self,
        availability: bool | None = None,  # noqa: ARG002
        count: bool | None = None,  # noqa: ARG002
    ) -> dict[str, InMemoryCollection]:
        return {
            name: InMemoryCollection(self._backing, self._slug, name) for name in self._backing.get_dataset(self._slug)
        }

    def collection(self, name: str) -> InMemoryCollection:
        self._backing.get_collection(self._slug, name)
        return InMemoryCollection(self._backing, self._slug, name)

    def get_or_create_collection(self, name: str) -> InMemoryCollection:
        collections = self._backing.get_dataset(self._slug)
        collections.setdefault(name, _CollectionFixture())
        return InMemoryCollection(self._backing, self._slug, name)

    def create_collection(self, name: str) -> InMemoryCollection:
        collections = self._backing.get_dataset(self._slug)
        if name in collections:
            raise ValueError(f"Collection {name!r} already exists in dataset {self._slug!r}")
        collections[name] = _CollectionFixture()
        return InMemoryCollection(self._backing, self._slug, name)

    def delete_collection(self, collection: str | UUID | InMemoryCollection) -> None:
        name = collection.name if isinstance(collection, InMemoryCollection) else str(collection)
        collections = self._backing.get_dataset(self._slug)
        if name not in collections:
            raise NotFoundError(f"Collection {name!r} not found in dataset {self._slug!r}")
        del collections[name]

    def find(
        self,
        datapoint_id: str | UUID,
        collections: Sequence[Any] | None = None,
        skip_data: bool = False,
    ) -> Any:
        return self._backing.find_in_dataset(self._slug, datapoint_id, collections=collections, skip_data=skip_data)

    def query(self, **kwargs: Any) -> Any:
        return self._backing.query_dataset(self._slug, kwargs)


class AsyncInMemoryCollection:
    def __init__(self, backing: _DatasetsBacking, dataset_slug: str, name: str) -> None:
        self._backing = backing
        self._dataset_slug = dataset_slug
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    async def find(self, datapoint_id: str | UUID, skip_data: bool = False) -> Any:
        return self._backing.find_in_collection(self._dataset_slug, self._name, datapoint_id, skip_data=skip_data)

    async def load(
        self,
        temporal_extent: Any,
        *,
        skip_data: bool = False,
        show_progress: Any = False,
    ) -> Any:
        return await self.query(temporal_extent=temporal_extent, skip_data=skip_data, show_progress=show_progress)

    async def query(self, **kwargs: Any) -> Any:
        return self._backing.query_collection(self._dataset_slug, self._name, kwargs)

    async def ingest(self, data: Any, allow_existing: bool = True, *, show_progress: Any = False) -> list[UUID]:  # noqa: ARG002
        return self._backing.ingest(self._dataset_slug, self._name, data, allow_existing=allow_existing)


class AsyncInMemoryDataset:
    def __init__(self, backing: _DatasetsBacking, slug: str) -> None:
        self._backing = backing
        self._slug = slug

    @property
    def slug(self) -> str:
        return self._slug

    @property
    def name(self) -> str:
        return self._slug

    async def collections(
        self,
        availability: bool | None = None,  # noqa: ARG002
        count: bool | None = None,  # noqa: ARG002
    ) -> dict[str, AsyncInMemoryCollection]:
        return {
            name: AsyncInMemoryCollection(self._backing, self._slug, name)
            for name in self._backing.get_dataset(self._slug)
        }

    async def collection(self, name: str) -> AsyncInMemoryCollection:
        self._backing.get_collection(self._slug, name)
        return AsyncInMemoryCollection(self._backing, self._slug, name)

    async def get_or_create_collection(self, name: str) -> AsyncInMemoryCollection:
        collections = self._backing.get_dataset(self._slug)
        collections.setdefault(name, _CollectionFixture())
        return AsyncInMemoryCollection(self._backing, self._slug, name)

    async def create_collection(self, name: str) -> AsyncInMemoryCollection:
        collections = self._backing.get_dataset(self._slug)
        if name in collections:
            raise ValueError(f"Collection {name!r} already exists in dataset {self._slug!r}")
        collections[name] = _CollectionFixture()
        return AsyncInMemoryCollection(self._backing, self._slug, name)

    async def delete_collection(self, collection: str | UUID | AsyncInMemoryCollection) -> None:
        name = collection.name if isinstance(collection, AsyncInMemoryCollection) else str(collection)
        collections = self._backing.get_dataset(self._slug)
        if name not in collections:
            raise NotFoundError(f"Collection {name!r} not found in dataset {self._slug!r}")
        del collections[name]

    async def find(
        self,
        datapoint_id: str | UUID,
        collections: Sequence[Any] | None = None,
        skip_data: bool = False,
    ) -> Any:
        return self._backing.find_in_dataset(self._slug, datapoint_id, collections=collections, skip_data=skip_data)

    async def query(self, **kwargs: Any) -> Any:
        return self._backing.query_dataset(self._slug, kwargs)


class AsyncInMemoryDatasets:
    """Asynchronous view over an :class:`InMemoryDatasets` fixture store."""

    def __init__(self, backing: _DatasetsBacking) -> None:
        self._backing = backing

    async def dataset(self, slug: str) -> AsyncInMemoryDataset:
        self._backing.get_dataset(slug)
        return AsyncInMemoryDataset(self._backing, slug)

    async def create_or_update_dataset(
        self,
        kind: Any,  # noqa: ARG002
        code_name: str,
        fields: Any = None,  # noqa: ARG002
        *,
        name: str | None = None,  # noqa: ARG002
    ) -> AsyncInMemoryDataset:
        self._backing.ensure_dataset(code_name)
        return AsyncInMemoryDataset(self._backing, code_name)

    async def close(self) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class InMemoryDatasets:
    """Fixture-backed stand-in for `tilebox.datasets.Client` shared by sync and async task clients.

    Register collection fixtures with `add(dataset_slug, collection_name, query=..., by_id=...)`,
    access the paired async client via `aio`, and assert on recorded calls via `queries`, `finds`,
    and `ingested`.
    """

    def __init__(self) -> None:
        self._backing = _DatasetsBacking()
        self._aio = AsyncInMemoryDatasets(self._backing)

    @property
    def aio(self) -> AsyncInMemoryDatasets:
        """Asynchronous datasets client sharing the same fixtures and call recordings."""
        return self._aio

    @property
    def queries(self) -> tuple[DatasetQuery, ...]:
        """Recorded ``query()`` and ``load()`` calls in invocation order."""
        return tuple(self._backing.queries)

    @property
    def finds(self) -> tuple[DatasetFind, ...]:
        """Recorded ``find()`` calls in invocation order."""
        return tuple(self._backing.finds)

    @property
    def ingested(self) -> tuple[DatasetIngest, ...]:
        """Recorded ``ingest()`` calls in invocation order."""
        return tuple(self._backing.ingested)

    def add(
        self,
        dataset_slug: str,
        collection_name: str,
        *,
        query: Any = _MISSING,
        by_id: Mapping[str | UUID, Any] | None = None,
    ) -> Self:
        """Seed a collection with a query fixture (value or callable) and/or ``by_id`` lookup map."""
        self._backing.add(dataset_slug, collection_name, query=query, by_id=by_id)
        return self

    def dataset(self, slug: str) -> InMemoryDataset:
        self._backing.get_dataset(slug)
        return InMemoryDataset(self._backing, slug)

    def create_or_update_dataset(
        self,
        kind: Any,  # noqa: ARG002
        code_name: str,
        fields: Any = None,  # noqa: ARG002
        *,
        name: str | None = None,  # noqa: ARG002
    ) -> InMemoryDataset:
        self._backing.ensure_dataset(code_name)
        return InMemoryDataset(self._backing, code_name)

    def close(self) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
