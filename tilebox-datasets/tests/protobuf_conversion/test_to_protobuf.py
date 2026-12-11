from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from hypothesis import given
from hypothesis.strategies import lists
from protobuf.wkt.google.protobuf.descriptor_pb import (
    DescriptorProto,
    FieldDescriptorProto,
    FileDescriptorProto,
    FileDescriptorSet,
)
from shapely import Polygon, from_wkb, get_srid, set_srid, to_wkb

from tests.data.datapoint import example_datapoints, example_pandas_datapoints
from tests.example_dataset.schema import ExampleDatapoint
from tilebox.datasets.data.datasets import AnnotatedType
from tilebox.datasets.message_pool import get_message_type
from tilebox.datasets.protobuf_conversion.protobuf_xarray import MessageToXarrayConverter
from tilebox.datasets.protobuf_conversion.to_protobuf import to_messages
from tilebox.datasets.v1.well_known_types_pb import Geometry


def test_ingestion_preserves_fields_with_escaped_python_names() -> None:
    record = {"normal": 3, "class": 5, "from": 7, "desc": 11, "to_binary": 13}
    schema = FileDescriptorProto(
        name="tests/escaped_names.proto",
        package="tests.escaped_names",
        syntax="proto3",
        message_type=[
            DescriptorProto(
                name="Row",
                field=[
                    FieldDescriptorProto(
                        name=name,
                        number=number,
                        type=FieldDescriptorProto.Type.INT64,
                        label=FieldDescriptorProto.Label.OPTIONAL,
                    )
                    for number, name in enumerate(record, start=1)
                ],
            )
        ],
    )
    row = get_message_type(AnnotatedType(FileDescriptorSet(file=[schema]), "tests.escaped_names.Row", []))

    message = to_messages([record], row)[0]

    # Wire field numbers and values must not depend on Python's escaped attribute names.
    assert message.to_binary() == b"\x08\x03\x10\x05\x18\x07\x20\x0b\x28\x0d"


@given(lists(example_datapoints(generated_fields=True, missing_fields=False), min_size=1, max_size=5))
def test_xarray_dataset_to_protobuf_messages(messages: list[ExampleDatapoint]) -> None:
    dataset = _to_dataset(messages)

    ignore_fields = ["id", "ingestion_time"]
    converted = to_messages(dataset, ExampleDatapoint, required_fields=["time"], ignore_fields=ignore_fields)

    assert len(converted) == len(messages)
    for converted_message, expected_message in zip(converted, messages, strict=True):
        for field in expected_message.desc().fields:
            if field.name in ignore_fields:
                assert not converted_message.has_field(field.name)
                continue

            assert getattr(expected_message, field.name) == getattr(converted_message, field.name), (
                f"Field {field.name} mismatch"
            )


@pytest.mark.parametrize("srid", [0, 4326, 3857])
def test_geometry_srid_survives_xarray_ingestion_roundtrip(srid: int) -> None:
    polygon = set_srid(Polygon([(11, 47), (12, 47), (12, 49), (11, 47)]), srid)
    geometry = Geometry(wkb=to_wkb(polygon, include_srid=True))
    message = ExampleDatapoint(geometry=geometry, some_repeated_geometry=[geometry])

    dataset = _to_dataset([message])
    assert get_srid(dataset.geometry.item()) == srid
    converted = to_messages(dataset, ExampleDatapoint)[0]

    for value in [converted.geometry, *converted.some_repeated_geometry]:
        restored = from_wkb(value.wkb)
        assert get_srid(restored) == srid
        assert restored.equals_exact(polygon, tolerance=0)
        if srid == 0:
            assert value.wkb == polygon.wkb


def _to_dataset(datapoints: list[ExampleDatapoint]) -> xr.Dataset:
    converter = MessageToXarrayConverter()
    converter.convert_all(datapoints)
    return converter.finalize("time", ensure_coords=["time", "id", "ingestion_time"])


@given(lists(example_pandas_datapoints(), min_size=1, max_size=5))
def test_pandas_to_protobuf_messages(datapoints: list[pd.DataFrame]) -> None:
    dataframe = pd.concat(datapoints)
    converted = to_messages(dataframe, ExampleDatapoint)
    assert len(converted) == len(datapoints)


def test_record_oriented_data_preserves_absent_fields_and_filters_missing_values() -> None:
    time = datetime(2026, 7, 31, tzinfo=UTC)
    converted = to_messages(
        [
            {
                "time": time,
                "some_bool": True,
                "some_int": 4,
                "some_repeated_int": [1, None, np.nan, 2],
            },
            {"time": time, "some_bool": np.nan},
        ],
        ExampleDatapoint,
        required_fields=["time"],
    )

    assert converted[0].some_bool is True
    assert converted[0].some_int == 4
    assert converted[0].some_repeated_int == [1, 2]
    assert converted[1].some_bool is False
    assert converted[1].some_int == 0


@pytest.mark.parametrize(
    ("values", "expected"), [([], []), ([np.nan], []), ([None, np.nan], []), ([3, np.nan, 7], [3, 7])]
)
@pytest.mark.parametrize("as_array", [False, True])
def test_required_repeated_field_is_not_a_missing_scalar(
    values: list[float | None], expected: list[int], as_array: bool
) -> None:
    value = np.array(values) if as_array else values
    converted = to_messages([{"some_repeated_int": value}], ExampleDatapoint, required_fields=["some_repeated_int"])

    assert converted[0].some_repeated_int == expected


def test_record_oriented_data_requires_every_record_to_have_required_fields() -> None:
    with pytest.raises(ValueError, match=r"Record 1: Missing required field.*time"):
        to_messages(
            [{"time": datetime(2026, 7, 31, tzinfo=UTC)}, {"some_int": 1}],
            ExampleDatapoint,
            required_fields=["time"],
        )


def test_record_oriented_data_rejects_required_values_that_convert_to_unset() -> None:
    with pytest.raises(ValueError, match="Record 0: Field 'some_identifier': Invalid value for required field"):
        to_messages(
            [{"some_identifier": ""}],
            ExampleDatapoint,
            required_fields=["some_identifier"],
        )


def test_dataframe_missing_values_leave_optional_fields_unset() -> None:
    time = datetime(2026, 7, 31, tzinfo=UTC)
    dataframe = pd.DataFrame([{"time": time, "some_bool": True}, {"time": time}])

    converted = to_messages(dataframe, ExampleDatapoint, required_fields=["time"])

    assert converted[0].some_bool is True
    assert converted[1].some_bool is False


def test_iterable_of_column_tuples_is_rejected_as_invalid_records() -> None:
    with pytest.raises(TypeError, match="record 0 is tuple"):
        to_messages([("time", [datetime(2026, 7, 31, tzinfo=UTC)])], ExampleDatapoint)  # ty: ignore[invalid-argument-type]


def test_ignored_columns_do_not_participate_in_shape_validation() -> None:
    converted = to_messages(
        {"time": [datetime(2026, 7, 31, tzinfo=UTC)], "id": []},
        ExampleDatapoint,
        required_fields=["time"],
        ignore_fields=["id"],
    )

    assert len(converted) == 1


def test_conversion_errors_include_record_and_field_context() -> None:
    with pytest.raises(TypeError, match="Record 0: Field 'some_repeated_int': Expected an iterable"):
        to_messages([{"some_repeated_int": 1}], ExampleDatapoint)


def _stac_message_type(
    name: str,
    *,
    storage_fields: tuple[str, ...] = ("storage",),
    auth_fields: tuple[str, ...] = ("authentication",),
) -> type[Any]:
    fields = [
        FieldDescriptorProto(
            name="assets",
            number=1,
            label=FieldDescriptorProto.Label.OPTIONAL,
            type=FieldDescriptorProto.Type.MESSAGE,
            type_name=".datasets.stac.v1.Assets",
        ),
    ]
    next_num = 2
    for field_name in storage_fields:
        fields.append(
            FieldDescriptorProto(
                name=field_name,
                number=next_num,
                label=FieldDescriptorProto.Label.OPTIONAL,
                type=FieldDescriptorProto.Type.MESSAGE,
                type_name=".datasets.stac.v1.Storage",
            )
        )
        next_num += 1
    for field_name in auth_fields:
        fields.append(
            FieldDescriptorProto(
                name=field_name,
                number=next_num,
                label=FieldDescriptorProto.Label.OPTIONAL,
                type=FieldDescriptorProto.Type.MESSAGE,
                type_name=".datasets.stac.v1.Authentication",
            )
        )
        next_num += 1
    file_descriptor = FileDescriptorProto(
        name=f"tests/protobuf_conversion/{name}.proto",
        package="tests.protobuf_conversion.assets_ingest",
        dependency=[
            "datasets/stac/v1/asset.proto",
            "datasets/stac/v1/authentication.proto",
            "datasets/stac/v1/storage.proto",
        ],
        message_type=[DescriptorProto(name=name, field=fields)],
    )
    schema = AnnotatedType(
        FileDescriptorSet(file=[file_descriptor]), f"tests.protobuf_conversion.assets_ingest.{name}", []
    )
    return get_message_type(schema)


def test_ingest_accepts_asset_collection_and_sequence_directly() -> None:
    from tilebox.datasets.assets import Asset, AssetCollection, AssetLocation, MediaType  # noqa: PLC0415
    from tilebox.datasets.stac.v1.asset_pb import Assets  # noqa: PLC0415
    from tilebox.datasets.stac.v1.authentication_pb import (  # noqa: PLC0415
        Authentication,
        AuthenticationScheme,
        KnownAuthenticationType,
    )
    from tilebox.datasets.stac.v1.storage_pb import KnownStorageType, Storage, StorageScheme  # noqa: PLC0415

    # Dataset with only an Assets field (no Storage/Authentication columns) works for tbx:// and plain URLs.
    assets_only = _stac_message_type("AssetsOnly", storage_fields=(), auth_fields=())
    tbx_asset = Asset(
        key="ortho",
        primary=AssetLocation.from_storage("drone-bucket", "flights/ortho.tif"),
        media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
    )
    converted = to_messages(
        [{"assets": [tbx_asset]}, {"assets": AssetCollection.from_assets([tbx_asset])}], assets_only
    )
    assert len(converted) == 2
    for message in converted:
        roundtrip = AssetCollection.from_fields(Assets.from_binary(message.assets.to_binary()))
        assert roundtrip == AssetCollection.from_assets([tbx_asset])

    # Columnar and DataFrame inputs accept AssetCollection and list[Asset] per row.
    columnar = to_messages({"assets": [[tbx_asset], AssetCollection.from_assets([tbx_asset])]}, assets_only)
    assert len(columnar) == 2
    frame = pd.DataFrame({"assets": [[tbx_asset], None]})
    from_df = to_messages(frame, assets_only)
    assert from_df[0].has_field("assets")
    assert not from_df[1].has_field("assets")

    # External STAC assets auto-populate custom-named Storage/Authentication fields and merge existing link schemes.
    full_type = _stac_message_type(
        "FullStac",
        storage_fields=("stac_storage",),
        auth_fields=("stac_auth",),
    )
    s3_scheme = StorageScheme(known_type=KnownStorageType.AWS_S3, region="us-west-2")
    link_scheme = StorageScheme(
        known_type=KnownStorageType.GOOGLE_CLOUD_STORAGE, platform="https://storage.googleapis.com"
    )
    s3_auth = AuthenticationScheme(known_type=KnownAuthenticationType.S3)
    ext_asset = Asset(
        key="red",
        primary=AssetLocation(
            "s3://bucket/B04.tif",
            storage_schemes={"aws": s3_scheme},
            authentication_schemes={"s3": s3_auth},
        ),
    )
    merged = to_messages(
        [{"assets": [ext_asset], "stac_storage": Storage(schemes={"gcs": link_scheme})}],
        full_type,
    )[0]
    decoded_storage = Storage.from_binary(merged.stac_storage.to_binary())
    decoded_auth = Authentication.from_binary(merged.stac_auth.to_binary())
    assert set(decoded_storage.schemes) == {"aws", "gcs"}
    assert set(decoded_auth.schemes) == {"s3"}
    assert AssetCollection.from_fields(
        Assets.from_binary(merged.assets.to_binary()),
        storage=decoded_storage,
        authentication=decoded_auth,
    ) == AssetCollection.from_assets([ext_asset])

    # Missing Storage/Authentication columns raise clear errors when assets require them.
    with pytest.raises(ValueError, match=r"no datasets\.stac\.v1\.Storage field"):
        to_messages([{"assets": [ext_asset]}], assets_only)

    # Ambiguous Storage columns raise clear errors when assets require them, but succeed when unneeded.
    ambiguous_type = _stac_message_type("AmbiguousStorage", storage_fields=("s1", "s2"), auth_fields=("a1",))
    assert len(to_messages([{"assets": [tbx_asset]}], ambiguous_type)) == 1
    with pytest.raises(ValueError, match=r"ambiguous datasets\.stac\.v1\.Storage fields"):
        to_messages([{"assets": [ext_asset]}], ambiguous_type)

    # Invalid elements in a sequence fail with record and field context.
    with pytest.raises(TypeError, match="Record 0: Field 'assets': assets must contain Asset instances"):
        to_messages([{"assets": ["not-an-asset"]}], assets_only)

    # Bad values in sibling registry fields report the registry field name, not 'assets'.
    with pytest.raises(TypeError, match="Record 0: Field 'stac_storage': Expected Storage message"):
        to_messages([{"assets": [tbx_asset], "stac_storage": "not-a-storage-msg"}], full_type)

    # Empty asset lists and AssetCollections compile to an empty Assets message.
    empty_msgs = to_messages([{"assets": []}, {"assets": AssetCollection.from_assets([])}], assets_only)
    assert [AssetCollection.from_fields(Assets.from_binary(m.assets.to_binary())) for m in empty_msgs] == [
        AssetCollection.from_assets([]),
        AssetCollection.from_assets([]),
    ]


def test_ingest_semantic_assets_with_encoded_wire_message_type() -> None:
    """Exercise the exact _wire_message_type + EncodedMessageField path used by CollectionClient.ingest()."""
    from tilebox.datasets.assets import Asset, AssetCollection, AssetLocation, MediaType  # noqa: PLC0415
    from tilebox.datasets.lazy import LazyMessage  # noqa: PLC0415
    from tilebox.datasets.protobuf_conversion.field_types import encoded_message_field_types  # noqa: PLC0415
    from tilebox.datasets.stac.v1.asset_pb import Assets  # noqa: PLC0415
    from tilebox.datasets.stac.v1.authentication_pb import (  # noqa: PLC0415
        Authentication,
        AuthenticationScheme,
        KnownAuthenticationType,
    )
    from tilebox.datasets.stac.v1.storage_pb import KnownStorageType, Storage, StorageScheme  # noqa: PLC0415

    file_descriptor = FileDescriptorProto(
        name="tests/protobuf_conversion/wire_stac.proto",
        package="tests.protobuf_conversion.wire_stac",
        dependency=[
            "datasets/stac/v1/asset.proto",
            "datasets/stac/v1/authentication.proto",
            "datasets/stac/v1/storage.proto",
        ],
        message_type=[
            DescriptorProto(
                name="WireStac",
                field=[
                    FieldDescriptorProto(
                        name="assets",
                        number=1,
                        label=FieldDescriptorProto.Label.OPTIONAL,
                        type=FieldDescriptorProto.Type.MESSAGE,
                        type_name=".datasets.stac.v1.Assets",
                    ),
                    FieldDescriptorProto(
                        name="storage",
                        number=2,
                        label=FieldDescriptorProto.Label.OPTIONAL,
                        type=FieldDescriptorProto.Type.MESSAGE,
                        type_name=".datasets.stac.v1.Storage",
                    ),
                    FieldDescriptorProto(
                        name="authentication",
                        number=3,
                        label=FieldDescriptorProto.Label.OPTIONAL,
                        type=FieldDescriptorProto.Type.MESSAGE,
                        type_name=".datasets.stac.v1.Authentication",
                    ),
                ],
            )
        ],
    )
    schema = AnnotatedType(
        FileDescriptorSet(file=[file_descriptor]), "tests.protobuf_conversion.wire_stac.WireStac", []
    )
    field_types = encoded_message_field_types(get_message_type(schema))
    wire_type: type[Any] = get_message_type(schema, encoded_fields=tuple(field_types))

    s3_scheme = StorageScheme(known_type=KnownStorageType.AWS_S3, region="us-west-2")
    link_scheme = StorageScheme(
        known_type=KnownStorageType.GOOGLE_CLOUD_STORAGE, platform="https://storage.googleapis.com"
    )
    s3_auth = AuthenticationScheme(known_type=KnownAuthenticationType.S3)
    ext_asset = Asset(
        key="red",
        primary=AssetLocation(
            "s3://bucket/B04.tif",
            storage_schemes={"aws": s3_scheme},
            authentication_schemes={"s3": s3_auth},
        ),
        media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
    )
    lazy_link_storage = LazyMessage(Storage, Storage(schemes={"gcs": link_scheme}).to_binary())

    wire_msgs = to_messages(
        [
            {"assets": [ext_asset], "storage": lazy_link_storage},
            {"assets": AssetCollection.from_assets([ext_asset])},
        ],
        wire_type,
        field_types=field_types,
    )
    assert len(wire_msgs) == 2

    decoded_storage_0 = Storage.from_binary(b"".join(wire_msgs[0].storage))
    decoded_auth_0 = Authentication.from_binary(b"".join(wire_msgs[0].authentication))
    assert set(decoded_storage_0.schemes) == {"aws", "gcs"}
    assert set(decoded_auth_0.schemes) == {"s3"}
    assert AssetCollection.from_fields(
        Assets.from_binary(b"".join(wire_msgs[0].assets)),
        storage=decoded_storage_0,
        authentication=decoded_auth_0,
    ) == AssetCollection.from_assets([ext_asset])

    decoded_storage_1 = Storage.from_binary(b"".join(wire_msgs[1].storage))
    assert set(decoded_storage_1.schemes) == {"aws"}
