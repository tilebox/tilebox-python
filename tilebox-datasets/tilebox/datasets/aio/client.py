"""Asynchronous datasets API backed by native Connect clients."""

import warnings
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Self
from uuid import UUID

from _tilebox.client import AsyncConnection, Transport
from tilebox.datasets.client import _construct_root_group, _log_server_message, connection_options
from tilebox.datasets.group import Group
from tilebox.datasets.uuid import as_uuid, uuid_to_uuid_message
from tilebox.datasets.v1.datasets_connect import DatasetServiceClient
from tilebox.datasets.v1.datasets_pb import (
    CreateDatasetRequest,
    GetDatasetRequest,
    ListDatasetsRequest,
    UpdateDatasetRequest,
)
from tilebox.errors import NotFoundError

if TYPE_CHECKING:
    from tilebox.datasets.aio.dataset import DatasetClient
    from tilebox.datasets.data.datasets import DatasetKind, FieldDict


class Client:
    """Asynchronous client for browsing, creating, and querying Tilebox datasets."""

    def __init__(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        warn_if_unauthenticated: bool = True,
        transport: Transport = "http2",
        interceptors: Sequence[Any] = (),
    ) -> None:
        """Connect over HTTP/2 by default, or pass `transport="http1"` to force HTTP/1.1.

        When `token` is `None`, reads `TILEBOX_API_KEY` from the environment and falls back to
        anonymous open-data access against `https://api.tilebox.com`. Pass `token=""` to request
        anonymous access without reading the environment.

        Args:
            url: Tilebox API base URL. Defaults to `TILEBOX_API_URL` or `"https://api.tilebox.com"`.
            token: Tilebox API key. Defaults to `TILEBOX_API_KEY` from the environment; pass `""`
                for anonymous access.
            warn_if_unauthenticated: Print a notice when connecting anonymously to public open data.
            transport: Connect transport protocol: `"http2"` (default), `"http1"`, or legacy alias `"grpc"`.
            interceptors: Connect client interceptors applied to every RPC.
        """
        url, token, prefix = connection_options(url, token, warn_if_unauthenticated)
        self._connection = AsyncConnection(url, token, prefix, transport=transport, interceptors=interceptors)
        self._datasets = self._connection.client(DatasetServiceClient)

    async def close(self) -> None:
        """Deprecated no-op. Clients share a process-wide HTTP transport and no longer need closing."""
        warnings.warn(
            "Client.close() is a deprecated no-op and will be removed in a future release.",
            DeprecationWarning,
            stacklevel=2,
        )

    async def __aenter__(self) -> Self:
        """Deprecated no-op. Use ``Client()`` directly instead of an ``async with`` block."""
        warnings.warn(
            "Using Client as a context manager is deprecated and has no effect; use Client() directly instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        """Deprecated no-op."""

    async def create_or_update_dataset(
        self, kind: "DatasetKind", code_name: str, fields: "list[FieldDict] | None" = None, *, name: str | None = None
    ) -> "DatasetClient":
        """Create a dataset, or update its display name and schema if `code_name` already exists.

        Args:
            kind: Dataset kind (`DatasetKind.TEMPORAL` or `DatasetKind.SPATIOTEMPORAL`).
            code_name: Unique slug identifying the dataset.
            fields: Custom schema field definitions. When omitted, only built-in fields for `kind` are defined.
            name: Human-readable display name. Defaults to `code_name` on create, or keeps the
                existing display name on update.

        Returns:
            Client bound to the created or updated dataset.
        """
        # Imported inline to keep `import tilebox.datasets` lightweight (avoids loading numpy/pandas/xarray at import).
        from tilebox.datasets.aio.dataset import DatasetClient  # noqa: PLC0415
        from tilebox.datasets.data.datasets import Dataset, DatasetType  # noqa: PLC0415

        try:
            existing = Dataset.from_message(await self._datasets.get_dataset(GetDatasetRequest(slug=code_name)))
        except NotFoundError:
            dataset = Dataset.from_message(
                await self._datasets.create_dataset(
                    CreateDatasetRequest(
                        code_name=code_name,
                        name=name or code_name,
                        type=DatasetType.from_fields(kind, fields or []).to_message(),
                    )
                )
            )
        else:
            dataset = Dataset.from_message(
                await self._datasets.update_dataset(
                    UpdateDatasetRequest(
                        id=uuid_to_uuid_message(existing.id),
                        name=name or existing.name,
                        type=DatasetType.from_fields(kind, fields or []).to_message(),
                    )
                )
            )
        return DatasetClient(self._connection, dataset)

    async def datasets(self) -> Group:
        """List all datasets accessible to the current credentials as a navigable tree.

        Returns:
            Root `Group` whose nested attributes resolve to `DatasetClient` instances.
        """
        # Imported inline to keep `import tilebox.datasets` lightweight.
        from tilebox.datasets.aio.dataset import DatasetClient  # noqa: PLC0415
        from tilebox.datasets.data.datasets import ListDatasetsResponse  # noqa: PLC0415

        response = ListDatasetsResponse.from_message(await self._datasets.list_datasets(ListDatasetsRequest()))
        _log_server_message(response)
        return _construct_root_group(
            [DatasetClient(self._connection, dataset) for dataset in response.datasets], response.groups
        )

    async def dataset(self, slug: str) -> "DatasetClient":
        """Look up a single dataset by its slug.

        Args:
            slug: Dataset slug, such as `"open_data.copernicus.sentinel2_msi"`.

        Returns:
            Client bound to the requested dataset.

        Raises:
            NotFoundError: If no accessible dataset matches `slug`.
        """
        # Imported inline to keep `import tilebox.datasets` lightweight.
        from tilebox.datasets.aio.dataset import DatasetClient  # noqa: PLC0415
        from tilebox.datasets.data.datasets import Dataset  # noqa: PLC0415

        return DatasetClient(
            self._connection, Dataset.from_message(await self._datasets.get_dataset(GetDatasetRequest(slug=slug)))
        )

    async def _dataset_by_id(self, dataset_id: str | UUID) -> "DatasetClient":
        # Imported inline to keep `import tilebox.datasets` lightweight.
        from tilebox.datasets.aio.dataset import DatasetClient  # noqa: PLC0415
        from tilebox.datasets.data.datasets import Dataset  # noqa: PLC0415

        return DatasetClient(
            self._connection,
            Dataset.from_message(
                await self._datasets.get_dataset(GetDatasetRequest(id=uuid_to_uuid_message(as_uuid(dataset_id))))
            ),
        )
