import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
import xarray as xr
from protobuf.wkt.google.protobuf.descriptor_pb import (
    EnumDescriptorProto,
    EnumValueDescriptorProto,
    FileDescriptorProto,
    FileDescriptorSet,
)
from shapely import Polygon

from _tilebox.replay import Record, Replay
from tests.example_dataset.schema import DESCRIPTOR
from tilebox.datasets import Client, DatasetClient
from tilebox.datasets.aio import DatasetClient as AsyncDatasetClient
from tilebox.datasets.aio.client import Client as AsyncClient
from tilebox.datasets.client import _TILEBOX_API_URL, _TILEBOX_DEV_API_URL
from tilebox.datasets.data.datapoint import QueryResultPage
from tilebox.datasets.data.datasets import AnnotatedType, Dataset, DatasetKind, FieldAnnotation
from tilebox.datasets.query.time_interval import us_to_datetime
from tilebox.errors import ArgumentError, AuthenticationError, InternalServerError, NotFoundError


@pytest.mark.parametrize("client_type", [DatasetClient, AsyncDatasetClient])
@pytest.mark.parametrize("summary", ["", "Synthetic scenes."])
@pytest.mark.parametrize("kind", [DatasetKind.TEMPORAL, DatasetKind.SPATIOTEMPORAL, None])
def test_dataset_representation(
    client_type: type[DatasetClient] | type[AsyncDatasetClient], summary: str, kind: DatasetKind | None
) -> None:
    descriptor = FileDescriptorProto.from_binary(DESCRIPTOR.to_binary())
    descriptor.enum_type.append(
        EnumDescriptorProto(
            name="Level",
            value=[EnumValueDescriptorProto(name=name, number=n) for name, n in [("ZERO", 0), ("A", 17), ("B", 4)]],
        )
    )
    annotations = []
    for field in descriptor.message_type[0].field:
        # Deliberately differ from declaration order to check annotation alignment.
        field.number = 100 - field.number
        if field.name == "some_enum":
            field.type_name = ".tests.scientific.Level"
            annotations.append(
                FieldAnnotation("Hidden description", "Hidden example", queryable=True, enum_values=["L2-SP", '雪"'])
            )
        else:
            annotations.append(FieldAnnotation("", ""))
    schema = AnnotatedType(FileDescriptorSet(file=[descriptor]), "tests.scientific.Datapoint", annotations, kind)
    dataset = Dataset(UUID(int=1), UUID(int=2), schema, "demo", "Scene demo", summary, "", "", slug="tilebox.demo")
    dataset = Dataset.from_message(dataset.to_message())
    client = client_type(MagicMock(), dataset)
    output = repr(client)
    label = {
        DatasetKind.TEMPORAL: "Temporal Dataset",
        DatasetKind.SPATIOTEMPORAL: "Spatiotemporal Dataset",
        None: "Dataset",
    }[kind]
    heading = f"Scene demo [{label}]" + (f": {summary}" if summary else "")
    assert output.splitlines()[:4] == ["tilebox.demo", heading, "", "Fields:"]
    rows = [line.split() for line in output.splitlines()[4:]]
    assert rows[:5] == [
        ["🕒", "time", "Timestamp"],
        ["🔑", "id", "UUID"],
        ["ingestion_time", "Timestamp"],
        ["geometry", "Geometry"],
        ["some_string", "string"],
    ]
    assert ["some_int", "int64"] in rows
    assert ["some_repeated_time", "[]", "Timestamp"] in rows
    assert ["some_repeated_string", "[]", "string"] in rows
    assert ["🔍", "some_enum", "enum", '("L2-SP",', r'"雪\"")'] in rows
    assert "Hidden" not in output

    field = descriptor.message_type[0].field[15]
    field.label = field.Label.REPEATED
    assert '[] enum ("L2-SP", "雪\\"")' in repr(client_type(MagicMock(), dataset))
    legacy = replace(dataset, slug="", type=replace(schema, field_annotations=[]))
    assert repr(client_type(MagicMock(), legacy)).startswith("demo\n")
    assert '[] enum ("ZERO", "A", "B")' in repr(client_type(MagicMock(), legacy))


@pytest.mark.parametrize("client_type", [Client, AsyncClient])
@pytest.mark.parametrize(
    ("environment_url", "explicit_url", "expected_url"),
    [
        (None, None, "https://api.tilebox.com"),
        ("", None, "https://api.tilebox.com"),
        ("https://runner.example.com/", None, "https://runner.example.com"),
        ("https://runner.example.com", "https://explicit.example.com", "https://explicit.example.com"),
        ("https://runner.example.com", "https://api.tilebox.com", "https://api.tilebox.com"),
    ],
)
def test_client_url_environment(
    monkeypatch: pytest.MonkeyPatch,
    client_type: type[Client] | type[AsyncClient],
    environment_url: str | None,
    explicit_url: str | None,
    expected_url: str,
) -> None:
    monkeypatch.delenv("TILEBOX_API_URL", raising=False)
    if environment_url is not None:
        monkeypatch.setenv("TILEBOX_API_URL", environment_url)
    monkeypatch.setenv("TILEBOX_API_KEY", "runner-key")
    connection_type = "AsyncConnection" if client_type is AsyncClient else "Connection"
    with patch(f"{client_type.__module__}.{connection_type}") as connection_mock:
        if explicit_url is None:
            client_type()
        else:
            client_type(url=explicit_url)
        connection_mock.assert_called_once_with(expected_url, "runner-key", None, transport="http2", interceptors=())


def test_heavy_imports_are_lazy() -> None:
    code = (
        "import sys\n"
        "import tilebox.datasets as datasets\n"
        "assert not {'pandas', 'xarray'} & sys.modules.keys()\n"
        "assert set(datasets.__all__) <= set(dir(datasets))\n"
        "from tilebox.datasets.query.time_interval import TimeInterval\n"
        "from tilebox.datasets.aio import Client as AsyncClient\n"
        "clients = [cls(url='https://example.test') for cls in (datasets.Client, AsyncClient)]\n"
        "assert not {'numpy', 'pandas', 'xarray'} & sys.modules.keys()\n"
        "TimeInterval.parse('2026-01-01')\n"
        "assert 'pandas' in sys.modules\n"
        "assert 'xarray' not in sys.modules\n"
        "client = datasets.Client\n"
        "assert datasets.Client is client\n"
        "assert 'Client' in vars(datasets)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def test_legacy_root_timeseries_aliases_warn_and_preserve_async_identity() -> None:
    code = """
import warnings
import tilebox.datasets as datasets
from tilebox.datasets import aio

for legacy, current in (("TimeseriesDataset", "DatasetClient"), ("TimeseriesCollection", "CollectionClient")):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        alias = getattr(datasets, legacy)
    assert alias is getattr(aio, current)
    assert alias is not getattr(datasets, current)
    assert len(caught) == 1
    assert caught[0].category is DeprecationWarning
    assert f"tilebox.datasets.aio.{current}" in str(caught[0].message)
"""
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


@pytest.mark.parametrize("url", [_TILEBOX_API_URL, _TILEBOX_DEV_API_URL, f"{_TILEBOX_API_URL}/"])
@patch.dict(os.environ, {}, clear=True)
@patch("tilebox.datasets.sync.client.Connection")
def test_tilebox_client_init_uses_public_rpc_prefix_for_tilebox_urls(connection_mock: MagicMock, url: str) -> None:
    Client(url=url, token=None)
    connection_mock.assert_called_once_with(url.removesuffix("/"), None, "/public", transport="http2", interceptors=())


@patch.dict(os.environ, {}, clear=True)
@patch("tilebox.datasets.sync.client.Connection")
def test_tilebox_client_init_skips_public_rpc_prefix_for_custom_urls(connection_mock: MagicMock) -> None:
    Client(url="some-url", token=None)
    connection_mock.assert_called_once_with("some-url", None, None, transport="http2", interceptors=())


def replay_client(replay_file: str, assert_request_matches: bool = True) -> Client:
    replay = Path(__file__).parent / "testdata" / "recordings" / replay_file
    return Client(url="https://api.tilebox.com", interceptors=[Replay(replay, assert_request_matches)])


def record_client(recording_file: str) -> Client:
    recording = Path(__file__).parent / "testdata" / "recordings" / recording_file
    return Client(
        url="https://api.tilebox.com",
        token=os.environ["TILEBOX_OPENDATA_ONLY_API_KEY"],
        interceptors=[Record(recording)],
    )


def test_list_datasets() -> None:
    # we send our package version as client_info, so the outgoing request changes over time, so let's not check it
    client = replay_client("list_datasets.rpcs.bin", assert_request_matches=False)

    datasets = client.datasets()
    # let's check that we can access a dataset
    assert isinstance(datasets.open_data.copernicus.sentinel2_msi, DatasetClient)
    # let's check that the repr contains the summaries of the datasets
    assert "sentinel2_msi" in repr(datasets)
    assert "Sentinel-2 is equipped with an optical instrument payload that samples" in repr(datasets)


def test_list_collections() -> None:
    client = replay_client("list_s2_collections.rpcs.bin")

    s2_dataset = client.dataset("open_data.copernicus.sentinel2_msi")
    collections = s2_dataset.collections()
    assert sorted(collections) == [
        "S2A_S2MSI1C",
        "S2A_S2MSI2A",
        "S2B_S2MSI1C",
        "S2B_S2MSI2A",
        "S2C_S2MSI1C",
        "S2C_S2MSI2A",
    ]


def test_collection_info() -> None:
    client = replay_client("s2_collection_info.rpcs.bin")

    s2_dataset = client.dataset("open_data.copernicus.sentinel2_msi")
    collections = s2_dataset.collections()

    for collection_name in ["S2A_S2MSI1C", "S2A_S2MSI2A"]:
        collection = collections[collection_name]
        info = collection.info()
        assert "Collection S2A_S2MSI" in repr(info)
        assert "[2015-07-04T10:10:06.027 UTC, " in repr(info)


def test_dataset_not_found() -> None:
    client = replay_client("list_dataset_not_found.rpcs.bin")

    with pytest.raises(NotFoundError, match="no such dataset"):
        client.dataset("this.dataset.does.not.exist")


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "error",
    [
        (16, AuthenticationError, "Unauthenticated: denied"),
        (7, AuthenticationError, "Unauthorized: denied"),
        (5, NotFoundError, "denied"),
        (3, ArgumentError, "denied"),
        (13, InternalServerError, "Oops, something went wrong: denied"),
        (12, AuthenticationError, "ListDatasets is only available for authenticated users"),
    ],
)
async def test_public_client_translates_native_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
    error: tuple[int, type[Exception], str],
) -> None:
    """Both public clients translate native failures through the shared connection."""
    monkeypatch.delenv("TILEBOX_API_KEY", raising=False)
    status, error_type, message = error
    recording = tmp_path / "error.bin"
    recording.write_bytes(f"/datasets.v1.DatasetService/ListDatasets\n\n{status}\ndenied\n".encode())
    replay = Replay(recording)
    if asynchronous:
        client = AsyncClient(url=_TILEBOX_API_URL, token=None, interceptors=[replay])
        with pytest.raises(error_type, match=message):
            await client.datasets()
    else:
        sync_client = Client(url=_TILEBOX_API_URL, token=None, interceptors=[replay])
        with pytest.raises(error_type, match=message):
            sync_client.datasets()


def test_find_datapoint() -> None:
    client = replay_client("find_s2_datapoint.rpcs.bin")

    s2_dataset = client.dataset("open_data.copernicus.sentinel2_msi")
    collection = s2_dataset.collection("S2A_S2MSI1C")

    for skip_data in (False, True):
        datapoint = collection.find("0181f4ef-2040-13e7-ba1f-d5575e2a32a4", skip_data=skip_data)
        assert isinstance(datapoint, xr.Dataset)

        assert datapoint.id.item() == "0181f4ef-2040-13e7-ba1f-d5575e2a32a4"
        assert _dt(datapoint.time.item()) == datetime(2022, 7, 13, 0, 22, 1, 24000, tzinfo=UTC)

        if not skip_data:
            assert datapoint.granule_name.item() == "S2A_MSIL1C_20220713T002201_N0400_R102_T08XNS_20220713T015332.SAFE"
            assert datapoint.processing_level.item() == "L1C"
            assert datapoint.copernicus_id.item() == "65505f82-76dd-5e85-b947-a6c879e07446"
            assert isinstance(datapoint.geometry.item(), Polygon)
        else:
            assert "granule_name" not in datapoint
            assert "processing_level" not in datapoint
            assert "copernicus_id" not in datapoint
            assert "geometry" not in datapoint


def test_datapoint_not_found() -> None:
    client = replay_client("s2_datapoint_not_found.rpcs.bin")

    s2_dataset = client.dataset("open_data.copernicus.sentinel2_msi")
    collection = s2_dataset.collection("S2A_S2MSI1C")

    with pytest.raises(NotFoundError, match=r"No such datapoint.*"):
        collection.find("0181f4ef-2040-101a-1423-d818e4d1895e")  # is in another collection


def test_query() -> None:
    client = replay_client("query_sentinel2.rpcs.bin")

    s2_dataset = client.dataset("open_data.copernicus.sentinel2_msi")
    collection = s2_dataset.collection("S2A_S2MSI1C")

    for skip_data in (False, True):
        data = collection.query(temporal_extent=("2022-07-13", "2022-07-13T02:00"), skip_data=skip_data)
        assert isinstance(data, xr.Dataset)

        assert data.sizes["time"] == 756
        assert data.id[0] == "0181f4ef-2040-1004-5540-5bca22067ac8"
        assert data.id[-1] == "0181f506-51c0-a351-f295-6502e81f8ecf"

        if not skip_data:
            assert data.granule_name[0] == "S2A_MSIL1C_20220713T002201_N0400_R102_T09XWL_20220713T015332.SAFE"
            assert data.granule_name[-1] == "S2A_MSIL1C_20220713T004721_N0400_R102_T53HPV_20220713T021615.SAFE"
        else:
            assert "granule_name" not in data


def test_query_pagination() -> None:
    client = replay_client("query_sentinel2_paging.rpcs.bin")

    s2_dataset = client.dataset("open_data.copernicus.sentinel2_msi")
    collection = s2_dataset.collection("S2A_S2MSI1C")

    pages = list(collection._iter_pages(("2022-07-13", "2022-07-13T02:00"), page_size=10))

    assert len(pages) == 76  # we have 756 datapoints, so 76 pages, and the last page has only 6 datapoints

    for i, page in enumerate(pages):
        assert isinstance(page, QueryResultPage)
        assert str(page.min_id) >= "0181f4ef-2040-1004-5540-5bca22067ac8"
        assert str(page.max_id) <= "0181f506-51c0-a351-f295-6502e81f8ecf"
        is_last_page = i == len(pages) - 1
        expected_len = 6 if is_last_page else 10
        assert page.n_datapoints == expected_len


def _dt(timestamp_nano: int) -> datetime:
    return us_to_datetime(timestamp_nano // 1000)


@pytest.mark.asyncio
async def test_client_close_and_context_manager_warn_deprecated() -> None:
    sync_client = Client(url="https://example.test", token=None)
    with pytest.warns(DeprecationWarning, match=r"Client\.close"):
        sync_client.close()
    with pytest.warns(DeprecationWarning, match="context manager") as sync_warnings, sync_client as entered:
        assert entered is sync_client
    assert len(sync_warnings) == 1

    async_client = AsyncClient(url="https://example.test", token=None)
    with pytest.warns(DeprecationWarning, match=r"Client\.close"):
        await async_client.close()
    with pytest.warns(DeprecationWarning, match="context manager") as async_warnings:
        async with async_client as entered:
            assert entered is async_client
    assert len(async_warnings) == 1
