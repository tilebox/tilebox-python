from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from functools import partial
from uuid import UUID

import xarray as xr
from protobuf import Message
from tqdm.auto import tqdm

from _tilebox.aio.concurrency import async_producer_consumer
from _tilebox.aio.pagination import Pagination as PaginationProtocol
from _tilebox.aio.pagination import paginated_request
from _tilebox.client import AsyncConnection
from _tilebox.tilebox.v1.id_pb import ID
from tilebox.datasets.aio.pagination import with_progressbar, with_time_progress_callback, with_time_progressbar
from tilebox.datasets.data.collection import Collection, CollectionInfo
from tilebox.datasets.data.data_access import (
    QueryFilters,
    QueryTimeExtent,
    SpatialFilter,
    SpatialFilterLike,
    parse_query_extent,
)
from tilebox.datasets.data.datapoint import DATAPOINT_METADATA_FIELDS, AnyMessage, IngestResponse, QueryResultPage
from tilebox.datasets.data.datasets import Dataset
from tilebox.datasets.message_pool import get_message_type
from tilebox.datasets.progress import ProgressCallback
from tilebox.datasets.protobuf_conversion.field_types import (
    ProtobufFieldType,
    encoded_message_field_types,
    enum_field_types,
)
from tilebox.datasets.protobuf_conversion.protobuf_xarray import MessageToXarrayConverter
from tilebox.datasets.protobuf_conversion.to_protobuf import (
    DatapointIDs,
    IngestionData,
    extract_datapoint_ids,
    marshal_messages,
    to_messages,
)
from tilebox.datasets.query.expression import Expression
from tilebox.datasets.query.id_interval import IDInterval, IDIntervalLike
from tilebox.datasets.query.pagination import Pagination
from tilebox.datasets.query.time_interval import TimeInterval, TimeIntervalLike
from tilebox.datasets.representation import dataset_repr
from tilebox.datasets.uuid import as_uuid, must_uuid_to_uuid_message, uuid_to_uuid_message
from tilebox.datasets.v1.collections_connect import CollectionServiceClient
from tilebox.datasets.v1.collections_pb import (
    CreateCollectionRequest,
    DeleteCollectionRequest,
    GetCollectionByNameRequest,
    ListCollectionsRequest,
)
from tilebox.datasets.v1.data_access_connect import DataAccessServiceClient
from tilebox.datasets.v1.data_access_pb import QueryByIDRequest, QueryRequest
from tilebox.datasets.v1.data_ingestion_connect import DataIngestionServiceClient
from tilebox.datasets.v1.data_ingestion_pb import DeleteRequest, IngestRequest
from tilebox.errors import ArgumentError, NotFoundError

# allow private member access: we allow it here because we want to make as much private as possible so that we can
# minimize the publicly facing API (which allows us to change internals later, and also limits to auto-completion)
# ruff: noqa: SLF001


class DatasetClient:
    """A client for a timeseries dataset."""

    def __init__(
        self,
        connection: AsyncConnection,
        dataset: Dataset,
    ) -> None:
        self._collections = connection.client(CollectionServiceClient)
        self._data_access = connection.client(DataAccessServiceClient)
        self._data_ingestion = connection.client(DataIngestionServiceClient)
        self.name = dataset.name
        self._dataset = dataset
        self._message_type = get_message_type(dataset.type)
        self._field_types = enum_field_types(dataset.type, self._message_type)
        encoded_fields = encoded_message_field_types(self._message_type)
        self._wire_message_type = get_message_type(dataset.type, encoded_fields=encoded_fields)
        self._field_types.update(encoded_fields)

    async def collections(self) -> dict[str, "CollectionClient"]:
        """List all collections in this dataset with availability and datapoint counts populated.

        Returns:
            Mapping from collection name to `CollectionClient`.
        """
        response = await self._collections.list_collections(
            ListCollectionsRequest(
                dataset_id=uuid_to_uuid_message(self._dataset.id), with_availability=True, with_count=True
            )
        )
        collections = [CollectionInfo.from_message(collection) for collection in response.data]

        return {collection.collection.name: CollectionClient(self, collection) for collection in collections}

    async def get_or_create_collection(self, name: str) -> "CollectionClient":
        """Return an existing collection by name, or create an empty one if missing.

        Args:
            name: Collection name within this dataset.

        Returns:
            Client for the existing or newly created collection.
        """
        try:
            collection = await self.collection(name)
        except NotFoundError:
            return await self.create_collection(name)
        return collection

    async def create_collection(self, name: str) -> "CollectionClient":
        """Create a new empty collection in this dataset.

        Args:
            name: Unique collection name within this dataset.

        Returns:
            Client for the newly created collection.
        """
        info = CollectionInfo.from_message(
            await self._collections.create_collection(
                CreateCollectionRequest(dataset_id=uuid_to_uuid_message(self._dataset.id), name=name)
            )
        )
        return CollectionClient(self, info)

    async def collection(self, name: str) -> "CollectionClient":
        """Look up a collection in this dataset by name.

        Args:
            name: Collection name within this dataset.

        Returns:
            Client for the matching collection, with availability and count loaded.

        Raises:
            NotFoundError: If no collection with `name` exists in this dataset.
        """
        try:
            info = CollectionInfo.from_message(
                await self._collections.get_collection_by_name(
                    GetCollectionByNameRequest(
                        dataset_id=uuid_to_uuid_message(self._dataset.id),
                        collection_name=name,
                        with_availability=True,
                        with_count=True,
                    )
                )
            )
        except NotFoundError:
            raise NotFoundError(f"No such collection {name}") from None

        return CollectionClient(self, info)

    async def delete_collection(self, collection: "str | UUID | CollectionClient") -> None:
        """Delete a collection and all of its datapoints from this dataset.

        Args:
            collection: Collection client, collection UUID, or collection name. Passing a name
                looks up the collection ID first.

        Raises:
            NotFoundError: If `collection` is a name or ID that does not exist in this dataset.
        """
        if isinstance(collection, CollectionClient):
            collection_id = collection._collection.id
        elif isinstance(collection, UUID):
            collection_id = collection
        else:  # str
            collection_id = (await self.collection(collection))._collection.id

        await self._collections.delete_collection(
            DeleteCollectionRequest(
                dataset_id=uuid_to_uuid_message(self._dataset.id), collection_id=uuid_to_uuid_message(collection_id)
            )
        )

    async def find(
        self,
        datapoint_id: str | UUID,
        collections: "list[str] | list[UUID] | list[Collection] | list[CollectionInfo] | list[CollectionClient] | None" = None,
        skip_data: bool = False,
    ) -> xr.Dataset:
        """Fetch a single datapoint by ID across one or more collections.

        Args:
            datapoint_id: UUID of the datapoint to fetch.
            collections: Collections to search, given as names, UUIDs, or collection objects.
                When `None`, searches all collections in the dataset.
            skip_data: When `True`, returns only datapoint metadata (`time`, `id`, `ingestion_time`)
                and omits payload fields.

        Returns:
            Scalar `xarray.Dataset` containing the matching datapoint (indexed at `time=0`).

        Raises:
            ValueError: If `datapoint_id` is not a valid UUID or a listed collection does not belong to this dataset.
            NotFoundError: If no datapoint matches `datapoint_id` in the searched collections.
        """
        collection_ids = await self._collection_ids(collections)
        try:
            datapoint = AnyMessage.from_message(
                await self._data_access.query_by_id(
                    QueryByIDRequest(
                        dataset_id=must_uuid_to_uuid_message(self._dataset.id),
                        collection_ids=list(map(must_uuid_to_uuid_message, collection_ids)),
                        id=must_uuid_to_uuid_message(as_uuid(datapoint_id)),
                        skip_data=skip_data,
                    )
                )
            )
        except ArgumentError:
            raise ValueError(f"Invalid datapoint id: {datapoint_id} is not a valid UUID") from None
        except NotFoundError:
            raise NotFoundError(f"No such datapoint {datapoint_id}") from None

        data = self._wire_message_type.from_binary(datapoint.value)

        converter = MessageToXarrayConverter(
            initial_capacity=1,
            fields=DATAPOINT_METADATA_FIELDS if skip_data else None,
            field_types=self._field_types,
        )
        converter.convert(data)
        return converter.finalize("time", skip_empty_fields=skip_data).isel(time=0)

    async def query(  # noqa: PLR0913
        self,
        *,
        collections: "list[str] | list[UUID] | list[Collection] | list[CollectionInfo] | list[CollectionClient] | dict[str, CollectionClient] | None" = None,
        temporal_extent: QueryTimeExtent = None,
        filter: Expression | None = None,  # noqa: A002
        spatial_extent: SpatialFilterLike | None = None,
        skip_data: bool = False,
        show_progress: bool | ProgressCallback = False,
    ) -> xr.Dataset:
        """Query datapoints across collections using temporal, spatial, and field filters.

        Args:
            collections: Collections to query, given as names, UUIDs, collection objects, or the dict
                returned by `collections()`. When `None`, queries all collections in the dataset.
            temporal_extent: Time range to query. Omit for all time; pass a single timestamp to match
                that millisecond, a `(start, end)` pair for half-open `[start, end)` (with `None` for
                either unbounded side), a `TimeInterval`, or an `xarray.DataArray`/`xarray.Dataset`.
            filter: Server-side filter built with `tilebox.datasets.field`.
            spatial_extent: Geometry or dict (`geometry`, `mode`, `coordinate_system`) for spatial
                filtering on spatiotemporal datasets. `mode` defaults to `"intersects"`.
            skip_data: When `True`, returns only datapoint metadata fields and skips payload fields.
            show_progress: Pass `True` to show a progress bar, or a callable receiving completion
                fraction values in `[0.0, 1.0]`.

        Returns:
            Matching datapoints indexed along the `time` dimension, or an empty `xarray.Dataset`
            with no variables when no datapoints match.

        Raises:
            TypeError: If `filter` is not a query `Expression`.
            ValueError: If a listed collection does not belong to this dataset.
        """
        if filter is not None and not isinstance(filter, Expression):
            raise TypeError(f"Expected a query expression, got {type(filter).__name__}")

        collection_ids = await self._collection_ids(collections)
        pages = _iter_query_pages(
            self._data_access,
            self._dataset.id,
            collection_ids,
            temporal_extent,
            spatial_extent,
            skip_data,
            filter_expression=filter,
            dataset_name=self.name,
            message_type=self._wire_message_type,
            show_progress=show_progress,
        )
        return await _convert_to_dataset(pages, skip_empty_fields=skip_data, field_types=self._field_types)

    async def _collection_id(self, collection: "UUID | Collection | CollectionInfo | CollectionClient") -> UUID:
        if isinstance(collection, CollectionClient):
            return collection._collection.id
        if isinstance(collection, CollectionInfo):
            return collection.collection.id
        if isinstance(collection, Collection):
            return collection.id
        return collection

    async def _collection_ids(
        self,
        collections: "list[str] | list[UUID] | list[Collection] | list[CollectionInfo] | list[CollectionClient] | dict[str, CollectionClient] | None",
    ) -> list[UUID]:
        if collections is None:
            return []

        all_collections = [await collection.info() for collection in (await self.collections()).values()]
        # find all valid collection names and ids
        collections_by_name = {c.collection.name: c.collection.id for c in all_collections}
        valid_collection_ids = {c.collection.id for c in all_collections}

        collection_ids: list[UUID] = []
        for collection in collections:
            if isinstance(collection, str):
                try:
                    collection_ids.append(collections_by_name[collection])
                except KeyError:
                    raise ValueError(f"Collection {collection} not found in dataset {self.name}") from None
            else:
                collection_id = await self._collection_id(collection)
                if collection_id not in valid_collection_ids:
                    raise ValueError(f"Collection {collection_id} is not part of the dataset {self.name}")
                collection_ids.append(collection_id)

        return collection_ids

    def __repr__(self) -> str:
        return dataset_repr(self._dataset, self._message_type)


# always ingest / delete in batches, to avoid timeout issues for very large datasets
_INGEST_CHUNK_SIZE = 8192
_DELETE_CHUNK_SIZE = 8192


class CollectionClient:
    """A client for a datapoint collection in a specific timeseries dataset."""

    def __init__(
        self,
        dataset: DatasetClient,
        info: CollectionInfo,
    ) -> None:
        self._dataset = dataset
        self._collection = info.collection
        self._info: CollectionInfo | None = info

    def __repr__(self) -> str:
        """Human readable representation of the collection."""
        return repr(self._info)

    @property
    def name(self) -> str:
        """The name of the collection."""
        return self._collection.name

    async def info(self) -> CollectionInfo:
        """Return availability window and datapoint count for this collection.

        Returns cached metadata until invalidated by `ingest` or `delete`.

        Returns:
            `CollectionInfo` describing this collection's availability interval and datapoint count.

        Raises:
            NotFoundError: If the collection no longer exists when refreshing invalidated metadata.
        """
        if self._info is None:  # only load collection info if it hasn't been loaded yet (or it has been invalidated)
            try:
                self._info = CollectionInfo.from_message(
                    await self._dataset._collections.get_collection_by_name(
                        GetCollectionByNameRequest(
                            dataset_id=uuid_to_uuid_message(self._dataset._dataset.id),
                            collection_name=self.name,
                            with_availability=True,
                            with_count=True,
                        )
                    )
                )
            except NotFoundError:
                raise NotFoundError(f"No such collection {self.name}") from None

        return self._info

    async def find(self, datapoint_id: str | UUID, skip_data: bool = False) -> xr.Dataset:
        """Fetch a single datapoint in this collection by ID.

        Args:
            datapoint_id: UUID of the datapoint to fetch.
            skip_data: When `True`, returns only datapoint metadata (`time`, `id`, `ingestion_time`)
                and omits payload fields.

        Returns:
            Scalar `xarray.Dataset` containing the matching datapoint (indexed at `time=0`).

        Raises:
            ValueError: If `datapoint_id` is not a valid UUID.
            NotFoundError: If no datapoint matches `datapoint_id` in this collection.
        """
        try:
            datapoint = AnyMessage.from_message(
                await self._dataset._data_access.query_by_id(
                    QueryByIDRequest(
                        dataset_id=must_uuid_to_uuid_message(self._dataset._dataset.id),
                        collection_ids=[must_uuid_to_uuid_message(self._collection.id)],
                        id=must_uuid_to_uuid_message(as_uuid(datapoint_id)),
                        skip_data=skip_data,
                    )
                )
            )
        except ArgumentError:
            raise ValueError(f"Invalid datapoint id: {datapoint_id} is not a valid UUID") from None
        except NotFoundError:
            raise NotFoundError(f"No such datapoint {datapoint_id}") from None

        data = self._dataset._wire_message_type.from_binary(datapoint.value)

        converter = MessageToXarrayConverter(
            initial_capacity=1,
            fields=DATAPOINT_METADATA_FIELDS if skip_data else None,
            field_types=self._dataset._field_types,
        )
        converter.convert(data)
        return converter.finalize("time", skip_empty_fields=skip_data).isel(time=0)

    async def _find_interval(
        self,
        datapoint_id_interval: IDIntervalLike,
        end_inclusive: bool = True,
        *,
        skip_data: bool = False,
        show_progress: bool = False,
    ) -> xr.Dataset:
        """
        Find a range of datapoints in this collection in an interval specified as datapoint ids.

        Args:
            datapoint_id_interval: tuple of two datapoint ids specifying the interval: [start_id, end_id]
            end_inclusive: Flag indicating whether the datapoint with the given end_id should be included in the
                result or not.
            skip_data: Whether to skip the actual data of the datapoint. If True, only datapoint metadata is returned.
            show_progress: Whether to show a progress bar while loading the data.

        Returns:
            The datapoints in the given interval as an xarray dataset
        """
        filters = QueryFilters(temporal_extent=IDInterval.parse(datapoint_id_interval, end_inclusive=end_inclusive))

        async def request(page: PaginationProtocol) -> QueryResultPage:
            return await _query_page(
                self._dataset._data_access,
                self._dataset._dataset.id,
                [self._collection.id],
                filters,
                skip_data,
                page,
                message_type=self._dataset._wire_message_type,
            )

        initial_page = Pagination()
        pages = paginated_request(request, initial_page)
        if show_progress:
            pages = with_progressbar(pages, f"Fetching {self._dataset.name}")

        return await _convert_to_dataset(pages, skip_empty_fields=skip_data, field_types=self._dataset._field_types)

    async def query(
        self,
        *,
        temporal_extent: QueryTimeExtent = None,
        filter: Expression | None = None,  # noqa: A002
        spatial_extent: SpatialFilterLike | None = None,
        skip_data: bool = False,
        show_progress: bool | ProgressCallback = False,
    ) -> xr.Dataset:
        """Query datapoints in this collection using temporal, spatial, and field filters.

        Args:
            temporal_extent: Time range to query. Omit for all time; pass a single timestamp to match
                that millisecond, a `(start, end)` pair for half-open `[start, end)` (with `None` for
                either unbounded side), a `TimeInterval`, or an `xarray.DataArray`/`xarray.Dataset`
                (spanning `[first, last]` inclusive).
            filter: Server-side filter built with `tilebox.datasets.field`.
            spatial_extent: Shapely geometry (`Polygon`, `MultiPolygon`, or `Point`) or dict with
                `geometry`, optional `mode` (`"intersects"`, `"filter_contains_geometry"`, or
                `"geometry_contains_filter"`, defaulting to `"intersects"`), and optional
                `coordinate_system` (`"cartesian"` or `"spherical"`). Supported only on
                spatiotemporal datasets.
            skip_data: When `True`, returns only datapoint metadata fields and skips payload fields.
            show_progress: Pass `True` to show a progress bar, or a callable receiving completion
                fraction values in `[0.0, 1.0]`.

        Returns:
            Matching datapoints indexed along the `time` dimension, or an empty `xarray.Dataset`
            with no variables when no datapoints match.

        Raises:
            TypeError: If `filter` is not a query `Expression`.
        """
        if filter is not None and not isinstance(filter, Expression):
            raise TypeError(f"Expected a query expression, got {type(filter).__name__}")

        pages = _iter_query_pages(
            self._dataset._data_access,
            self._dataset._dataset.id,
            [self._collection.id],
            temporal_extent,
            spatial_extent,
            skip_data,
            filter_expression=filter,
            dataset_name=self._dataset.name,
            message_type=self._dataset._wire_message_type,
            show_progress=show_progress,
        )
        return await _convert_to_dataset(pages, skip_empty_fields=skip_data, field_types=self._dataset._field_types)

    async def _iter_pages(
        self,
        temporal_extent: TimeIntervalLike,
        spatial_extent: SpatialFilterLike | None = None,
        skip_data: bool = False,
        show_progress: bool | ProgressCallback = False,
        page_size: int | None = None,
    ) -> AsyncIterator[QueryResultPage]:
        async for page in _iter_query_pages(
            self._dataset._data_access,
            self._dataset._dataset.id,
            [self._collection.id],
            temporal_extent,
            spatial_extent,
            skip_data,
            dataset_name=self._dataset.name,
            message_type=self._dataset._wire_message_type,
            show_progress=show_progress,
            page_size=page_size,
        ):
            yield page

    async def ingest(
        self,
        data: IngestionData,
        allow_existing: bool = True,
        *,
        show_progress: bool | ProgressCallback = False,
    ) -> list[UUID]:
        """Ingest datapoints into this collection in batches of 8,192.

        Every datapoint must provide a `time` field; any `id` and `ingestion_time` fields in
        `data` are ignored and assigned by the server. Invalidates cached `info()` metadata.

        Args:
            data: Datapoints to ingest as an `xarray.Dataset`, `pandas.DataFrame`, column-oriented
                mapping (`{field: values}`), or iterable of record mappings (`[{field: value}, ...]`).
            allow_existing: When `True`, skips datapoints whose fields exactly match an existing
                datapoint in the collection. When `False`, raises an error if a datapoint already exists.
            show_progress: Pass `True` to show a progress bar, or a callable receiving completion
                fraction values in `[0.0, 1.0]`.

        Returns:
            UUIDs assigned to the ingested datapoints in input order.
        """
        message_type = self._dataset._wire_message_type
        messages = marshal_messages(
            to_messages(
                data,
                message_type,
                required_fields=["time"],
                ignore_fields=["id", "ingestion_time"],
                field_types=self._dataset._field_types,
            )
        )

        disable_progress_bar = callable(show_progress) or (not show_progress)

        ingested_ids = []
        with tqdm(
            total=len(messages),
            desc=f"Ingesting into {self._dataset.name}",
            unit="datapoints",
            disable=disable_progress_bar,
        ) as progress_bar:
            for chunk_start in range(0, len(messages), _INGEST_CHUNK_SIZE):
                chunk = messages[chunk_start : chunk_start + _INGEST_CHUNK_SIZE]
                response = IngestResponse.from_message(
                    await self._dataset._data_ingestion.ingest(
                        IngestRequest(
                            collection_id=uuid_to_uuid_message(self._collection.id),
                            values=chunk,
                            allow_existing=allow_existing,
                        )
                    )
                )
                ingested_ids.extend(response.datapoint_ids)

                progress_bar.update(len(chunk))
                if callable(show_progress):
                    show_progress(len(ingested_ids) / len(messages))
                self._info = None  # invalidate collection info, since we just ingested some data into it
        return ingested_ids

    async def delete(self, datapoints: DatapointIDs, *, show_progress: bool | ProgressCallback = False) -> int:
        """Delete datapoints from this collection by ID in batches of 8,192.

        Invalidates cached `info()` metadata after each deleted batch.

        Args:
            datapoints: Datapoint IDs to delete, passed as an `xarray.Dataset` with an `"id"`
                variable or coordinate, a `pandas.DataFrame` with an `"id"` column, or a sequence
                or array of UUIDs or UUID strings.
            show_progress: Pass `True` to show a progress bar, or a callable receiving completion
                fraction values in `[0.0, 1.0]`.

        Returns:
            Total number of datapoints deleted.

        Raises:
            NotFoundError: If any datapoint ID in a batch does not exist in this collection
                (that batch is aborted without deleting partial entries).
        """
        datapoint_ids = extract_datapoint_ids(datapoints)
        num_deleted = 0

        disable_progress_bar = callable(show_progress) or (not show_progress)

        with tqdm(
            total=len(datapoint_ids),
            desc=f"Deleting from {self._dataset.name}",
            unit="datapoints",
            disable=disable_progress_bar,
        ) as progress_bar:
            for chunk_start in range(0, len(datapoint_ids), _DELETE_CHUNK_SIZE):
                chunk = datapoint_ids[chunk_start : chunk_start + _DELETE_CHUNK_SIZE]
                num_deleted += (
                    await self._dataset._data_ingestion.delete(
                        DeleteRequest(
                            collection_id=uuid_to_uuid_message(self._collection.id),
                            datapoint_ids=[ID(uuid=value.bytes) for value in chunk],
                        )
                    )
                ).num_deleted

                progress_bar.update(len(chunk))
                if callable(show_progress):
                    show_progress(num_deleted / len(datapoint_ids))
                self._info = None  # invalidate collection info, since we just deleted some data from it
        return num_deleted


async def _query_page(  # noqa: PLR0913, PLR0917
    service: DataAccessServiceClient,
    dataset_id: UUID,
    collection_ids: list[UUID] | None,
    filters: QueryFilters,
    skip_data: bool,
    page: PaginationProtocol | None = None,
    *,
    message_type: type[Message],
) -> QueryResultPage:
    query_page = Pagination(page.limit, page.starting_after) if page else Pagination()
    return replace(
        QueryResultPage.from_message(
            await service.query(
                QueryRequest(
                    dataset_id=must_uuid_to_uuid_message(dataset_id),
                    collection_ids=list(map(must_uuid_to_uuid_message, collection_ids or [])),
                    filters=filters.to_message(),
                    skip_data=skip_data,
                    page=query_page.to_message(),
                )
            )
        ),
        message_type=message_type,
    )


async def _iter_query_pages(  # noqa: PLR0913, PLR0917
    service: DataAccessServiceClient,
    dataset_id: UUID,
    collection_ids: list[UUID] | None,
    temporal_extent: QueryTimeExtent,
    spatial_extent: SpatialFilterLike | None = None,
    skip_data: bool = False,
    *,
    filter_expression: Expression | None = None,
    dataset_name: str,
    message_type: type[Message],
    show_progress: bool | ProgressCallback = False,
    page_size: int | None = None,
) -> AsyncIterator[QueryResultPage]:
    time_interval = parse_query_extent(temporal_extent)
    filters = QueryFilters(
        time_interval,
        SpatialFilter.parse(spatial_extent) if spatial_extent else None,
        filter_expression,
    )

    request = partial(_query_page, service, dataset_id, collection_ids, filters, skip_data, message_type=message_type)

    initial_page = Pagination(limit=page_size)
    pages = paginated_request(request, initial_page)

    if not isinstance(time_interval, TimeInterval) or time_interval.start == time_interval.end:
        if show_progress is True:
            pages = with_progressbar(pages, f"Fetching {dataset_name}")
        async for page in pages:
            yield page
        if callable(show_progress):
            show_progress(1.0)
        return
    if callable(show_progress):
        pages = with_time_progress_callback(pages, time_interval, show_progress)
    elif show_progress:
        pages = with_time_progressbar(pages, time_interval, f"Fetching {dataset_name}")

    async for page in pages:
        yield page


async def _convert_to_dataset(
    pages: AsyncIterator[QueryResultPage],
    skip_empty_fields: bool = False,
    *,
    field_types: Mapping[str, ProtobufFieldType] | None = None,
) -> xr.Dataset:
    """
    Convert an async iterator of QueryResultPages into a single xarray Dataset

    Parses each incoming page while in parallel already requesting and waiting for the next page from the server.

    Args:
        pages: Async iterator of QueryResultPages to convert
        skip_empty_fields: Whether to omit fields from the output dataset in case no values are set

    Returns:
        The datapoints from the individual pages converted and combined into a single xarray dataset
    """
    converter = MessageToXarrayConverter(
        fields=DATAPOINT_METADATA_FIELDS if skip_empty_fields else None,
        field_types=field_types,
    )

    def convert_page(page: QueryResultPage) -> None:
        if not page.data.value:
            return
        if page.message_type is None:
            raise ValueError("Query page is not bound to a dataset schema")
        messages = [page.message_type.from_binary(v) for v in page.data.value]
        converter.convert_all(messages)

    # lets parse the incoming pages already while we wait for the next page from the server
    # we solve this using a classic producer/consumer with a queue of pages for communication
    # this would also account for the case where the server sends pages faster than we are converting
    # them to xarray
    await async_producer_consumer(pages, convert_page)
    return converter.finalize("time", skip_empty_fields=skip_empty_fields)
