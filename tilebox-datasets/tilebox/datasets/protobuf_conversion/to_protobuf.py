from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from functools import lru_cache
from typing import Any, TypeVar, cast
from uuid import UUID

import numpy as np
import pandas as pd
import xarray as xr
from protobuf import DescField as FieldDescriptor
from protobuf import DescFieldValueList, DescFieldValueMessage, DescMessage, Message

from tilebox.datasets.assets.assets import AssetCollection
from tilebox.datasets.lazy import LazyMessage
from tilebox.datasets.protobuf_conversion.field_types import (
    EncodedMessageField,
    EnumField,
    ProtobufFieldType,
    ProtoFieldValue,
    ScalarProtoFieldValue,
    infer_field_type,
    is_missing,
)
from tilebox.datasets.stac.v1.asset_pb import Assets
from tilebox.datasets.stac.v1.authentication_pb import Authentication
from tilebox.datasets.stac.v1.storage_pb import Storage

Record = Mapping[str, Any]
Column = Sequence[Any] | np.ndarray | pd.Series
ColumnarData = Mapping[str, Column]
IngestionData = ColumnarData | Iterable[Record] | pd.DataFrame | xr.Dataset
DatapointIDs = pd.DataFrame | pd.Series | xr.Dataset | xr.DataArray | np.ndarray | Collection[UUID] | Collection[str]
_MessageT = TypeVar("_MessageT", bound=Message)


def to_messages(
    data: IngestionData,
    message_type: type[_MessageT],
    required_fields: list[str] | None = None,
    ignore_fields: list[str] | None = None,
    *,
    field_types: Mapping[str, ProtobufFieldType] | None = None,
) -> list[_MessageT]:
    """Convert supported ingestion inputs into protobuf messages.

    Mappings are interpreted as column-oriented data. Iterable inputs are
    interpreted as records, with one mapping per datapoint. DataFrames and
    xarray Datasets are adapted to records without passing values through a
    second tabular representation.

    Missing optional values and absent record keys leave the protobuf field
    unset. Required fields must be present and non-missing in every record.
    field_types supplies dataset-specific converters, such as public enum
    vocabularies that cannot be inferred from protobuf descriptors alone.
    """
    required = set(required_fields or [])
    ignore = set(ignore_fields or [])
    field_descriptors_by_name = _fields_by_name(message_type)
    records = _iter_records(data, field_descriptors_by_name, ignore, field_types or {})
    return _records_to_messages(records, message_type, required, ignore, field_types or {})


def marshal_messages(messages: list[Message]) -> list[bytes]:
    return [m.to_binary() for m in messages]


@lru_cache(maxsize=128)
def _fields_by_name(message_type: type[Message]) -> dict[str, FieldDescriptor]:
    return {field.name: field for field in message_type.desc().fields}


def _iter_records(
    data: IngestionData,
    descriptors: Mapping[str, FieldDescriptor],
    ignore: set[str],
    field_types: Mapping[str, ProtobufFieldType],
) -> Iterator[Record]:
    """Adapt each supported input representation to an iterator of records."""
    if isinstance(data, xr.Dataset):
        yield from _xarray_records(data, descriptors, ignore, field_types)
        return
    if isinstance(data, pd.DataFrame):
        yield from _dataframe_records(data, descriptors, ignore)
        return
    if isinstance(data, Mapping):
        yield from _columnar_records(cast(ColumnarData, data), descriptors, ignore)
        return

    for index, record in enumerate(data):
        if not isinstance(record, Mapping):
            raise TypeError(
                f"Record-oriented ingestion data must contain mappings, but record {index} is {type(record).__name__}"
            )
        try:
            _validate_field_names(record, descriptors, ignore)
        except (TypeError, ValueError) as error:
            raise type(error)(f"Record {index}: {error}") from error
        yield record


def _dataframe_records(
    data: pd.DataFrame,
    descriptors: Mapping[str, FieldDescriptor],
    ignore: set[str],
) -> Iterator[Record]:
    """Yield DataFrame rows positionally without coercing object values."""
    all_field_names = list(data.columns)
    field_names = _validate_field_names(data.columns, descriptors, ignore)
    if len(set(field_names)) != len(field_names):
        raise ValueError("Ingestion DataFrame contains duplicate field names")
    positions = [all_field_names.index(field_name) for field_name in field_names]
    for values in data.itertuples(index=False, name=None):
        yield {field_name: values[position] for field_name, position in zip(field_names, positions, strict=True)}


def _xarray_records(
    data: xr.Dataset,
    descriptors: Mapping[str, FieldDescriptor],
    ignore: set[str],
    field_types: Mapping[str, ProtobufFieldType],
) -> Iterator[Record]:
    """Yield xarray datapoints while removing padding from repeated fields."""
    field_names = [*data.data_vars]
    if "time" in data.coords and "time" not in field_names:
        field_names.append("time")
    validated_names = _validate_field_names(field_names, descriptors, ignore)

    columns: dict[str, Column] = {}
    for field_name in validated_names:
        values = data[field_name].to_numpy()
        descriptor = descriptors.get(field_name)
        if descriptor is not None and isinstance(descriptor.value, DescFieldValueList):
            field_type = field_types.get(field_name) or infer_field_type(descriptor)
            scalar_column = (isinstance(field_type, EnumField) and values.ndim == 1) or (
                isinstance(field_type, EncodedMessageField) and not field_type.repeated
            )
            if not scalar_column:
                values = trim_trailing_fill_values(values, field_type.fill_value)
        columns[field_name] = values
    yield from _transpose_columns(columns, validated_names)


def _columnar_records(
    data: ColumnarData,
    descriptors: Mapping[str, FieldDescriptor],
    ignore: set[str],
) -> Iterator[Record]:
    """Transpose column-oriented data into records after checking its shape."""
    field_names = _validate_field_names(data, descriptors, ignore)
    yield from _transpose_columns(data, field_names)


def _transpose_columns(data: ColumnarData, field_names: list[str]) -> Iterator[Record]:
    """Validate and positionally transpose selected columns into records."""
    columns: list[Column] = []
    lengths: dict[int, list[str]] = {}
    for field_name in field_names:
        values = data[field_name]
        if isinstance(values, str | bytes | bytearray) or not isinstance(values, Sequence | np.ndarray | pd.Series):
            raise TypeError(f"Column {field_name!r} must be an ordered sequence of values")
        columns.append(values)
        lengths.setdefault(len(values), []).append(field_name)

    if len(lengths) > 1:
        details = "\n".join(f"- {length}: {', '.join(names)}" for length, names in lengths.items())
        raise ValueError(f"Inconsistent number of datapoints:\n{details}")
    for row in zip(*columns, strict=True):
        yield dict(zip(field_names, row, strict=True))


def _validate_field_names(
    field_names: Iterable[object],
    descriptors: Mapping[str, FieldDescriptor],
    ignore: set[str],
) -> list[str]:
    """Validate dataset field names and return the fields to ingest."""
    result: list[str] = []
    for field_name in field_names:
        if not isinstance(field_name, str):
            raise TypeError(f"Dataset field names must be strings, got {type(field_name).__name__}")
        if field_name in ignore:
            continue
        if field_name not in descriptors:
            raise ValueError(f"{field_name} is not a valid dataset field. Expected one of {', '.join(descriptors)}")
        result.append(field_name)
    return result


def _records_to_messages(
    records: Iterable[Record],
    message_type: type[_MessageT],
    required: set[str],
    ignore: set[str],
    field_types: Mapping[str, ProtobufFieldType],
) -> list[_MessageT]:
    """Convert records and add the record index to conversion errors."""
    return [
        _record_to_message_with_context(indexed_record, message_type, required, ignore, field_types)
        for indexed_record in enumerate(records)
    ]


def _record_to_message_with_context(
    indexed_record: tuple[int, Record],
    message_type: type[_MessageT],
    required: set[str],
    ignore: set[str],
    field_types: Mapping[str, ProtobufFieldType],
) -> _MessageT:
    """Convert one record and add its index to conversion errors."""
    index, record = indexed_record
    try:
        return _record_to_message(record, message_type, required, ignore, field_types)
    except (TypeError, ValueError) as error:
        raise type(error)(f"Record {index}: {error}") from error


def _is_scalar_message_field(
    name: str,
    descriptor: FieldDescriptor,
    field_types: Mapping[str, ProtobufFieldType],
    message_type: type[Message],
) -> bool:
    """Return whether a field holds a single (non-repeated) ``message_type`` value.

    Normally, a single nested message field has a ``DescFieldValueMessage``
    descriptor describing the exact protobuf message type. However, for query
    performance ``DatasetClient`` builds a wire-level message type (via
    ``message_pool.get_message_type(..., encoded_fields=...)``) that rewrites
    heavy STAC fields (``Assets``, ``Links``, ``Storage``, ``Authentication``)
    to ``REPEATED BYTES`` so raw serialized bytes can pass through without
    decoding every nested message on every row. Because that wire descriptor no
    longer carries the real message type, ``field_types`` tracks an
    ``EncodedMessageField(message_type, repeated=...)`` alongside it. Check
    ``field_types`` first so both wire-encoded and standard descriptors match.
    """
    field_type = field_types.get(name)
    if isinstance(field_type, EncodedMessageField):
        return not field_type.repeated and field_type.message_type is message_type
    return (
        isinstance(descriptor.value, DescFieldValueMessage)
        and descriptor.value.message.type_name == message_type.desc().type_name
    )


def _is_semantic_assets_value(value: Any) -> bool:
    return isinstance(value, AssetCollection) or (
        isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray)
    )


def _as_registry_message(value: Any, message_type: type[_MessageT]) -> _MessageT | None:
    if is_missing(value):
        return None
    if isinstance(value, LazyMessage) and value.message_type is message_type:
        return value.get()
    if isinstance(value, message_type):
        return value
    if isinstance(value, Message) and value.desc().type_name == message_type.desc().type_name:
        return message_type.from_binary(value.to_binary())
    raise TypeError(f"Expected {message_type.__name__} message but got {type(value)}")


def _require_registry_field(matches: list[str], type_name: str, kind: str, asset_field_name: str) -> str:
    if not matches:
        raise ValueError(
            f"Field {asset_field_name!r}: assets reference STAC {kind} schemes, but this dataset has no {type_name} field"
        )
    if len(matches) > 1:
        raise ValueError(
            f"Field {asset_field_name!r}: ambiguous {type_name} fields ({', '.join(matches)}); "
            "compile assets explicitly with AssetCollection.to_fields(fields=...)"
        )
    return matches[0]


def _expand_asset_fields(
    record: Record,
    descriptors: Mapping[str, FieldDescriptor],
    ignore: set[str],
    field_types: Mapping[str, ProtobufFieldType],
) -> Record:
    """Compile AssetCollection or Sequence[Asset] values into protobuf asset and registry fields."""
    semantic_fields = [
        field_name
        for field_name, value in record.items()
        if field_name not in ignore
        and _is_scalar_message_field(field_name, descriptors[field_name], field_types, Assets)
        and _is_semantic_assets_value(value)
    ]
    if not semantic_fields:
        return record

    storage_matches = [
        name
        for name, desc in descriptors.items()
        if name not in ignore and _is_scalar_message_field(name, desc, field_types, Storage)
    ]
    auth_matches = [
        name
        for name, desc in descriptors.items()
        if name not in ignore and _is_scalar_message_field(name, desc, field_types, Authentication)
    ]

    expanded = dict(record)
    for field_name in semantic_fields:
        existing_storage: Storage | None = None
        if len(storage_matches) == 1 and storage_matches[0] in expanded:
            try:
                existing_storage = _as_registry_message(expanded[storage_matches[0]], Storage)
            except (TypeError, ValueError) as error:
                raise type(error)(f"Field {storage_matches[0]!r}: {error}") from error

        existing_auth: Authentication | None = None
        if len(auth_matches) == 1 and auth_matches[0] in expanded:
            try:
                existing_auth = _as_registry_message(expanded[auth_matches[0]], Authentication)
            except (TypeError, ValueError) as error:
                raise type(error)(f"Field {auth_matches[0]!r}: {error}") from error

        raw_value = expanded[field_name]
        try:
            collection = raw_value if isinstance(raw_value, AssetCollection) else AssetCollection.from_assets(raw_value)
            compiled = collection.to_fields(storage=existing_storage, authentication=existing_auth)
        except (TypeError, ValueError) as error:
            raise type(error)(f"Field {field_name!r}: {error}") from error

        expanded[field_name] = compiled["assets"]
        if "storage" in compiled:
            storage_field = _require_registry_field(storage_matches, "datasets.stac.v1.Storage", "storage", field_name)
            expanded[storage_field] = compiled["storage"]
        if "authentication" in compiled:
            auth_field = _require_registry_field(
                auth_matches, "datasets.stac.v1.Authentication", "authentication", field_name
            )
            expanded[auth_field] = compiled["authentication"]
    return expanded


def _record_to_message(
    record: Record,
    message_type: type[_MessageT],
    required: set[str],
    ignore: set[str],
    field_types: Mapping[str, ProtobufFieldType],
) -> _MessageT:
    """Convert one field-name-validated record into a protobuf message."""
    descriptors = _fields_by_name(message_type)
    record = _expand_asset_fields(record, descriptors, ignore, field_types)
    missing_required = [name for name in required if name not in record or is_missing(record[name])]
    if missing_required:
        raise ValueError(f"Missing required field(s): {', '.join(sorted(missing_required))}")

    values: dict[str, ProtoFieldValue] = {}
    for field_name, value in record.items():
        if field_name in ignore or is_missing(value):
            continue
        descriptor = descriptors[field_name]
        field_type = field_types.get(field_name) or infer_field_type(descriptor)
        try:
            if isinstance(descriptor.value, DescFieldValueList):
                converted = (
                    [field_type.to_proto(value)]
                    if isinstance(field_type, EncodedMessageField) and not field_type.repeated
                    else _convert_repeated_value(value, field_type)
                )
                element = descriptor.value.element
                if isinstance(element, DescMessage):
                    converted = [element.type.from_binary(cast(Message, item).to_binary()) for item in converted]
            else:
                converted = field_type.to_proto(value)
                if isinstance(descriptor.value, DescFieldValueMessage) and converted is not None:
                    converted = descriptor.value.message.type.from_binary(cast(Message, converted).to_binary())
        except (TypeError, ValueError) as error:
            raise type(error)(f"Field {field_name!r}: {error}") from error
        if converted is None:
            if field_name in required:
                raise ValueError(f"Field {field_name!r}: Invalid value for required field")
            continue
        values[descriptor.local_name] = converted
    # Dataset schemas do not support native oneofs, so fields can be passed directly
    # to the constructor without grouping oneof members.
    return message_type(**values)


def _convert_repeated_value(value: Any, field_type: ProtobufFieldType) -> list[ScalarProtoFieldValue]:
    """Convert one repeated field, dropping missing/unrepresentable elements."""
    if isinstance(value, str | bytes | bytearray | Mapping) or not isinstance(value, Iterable):
        raise TypeError("Expected an iterable of values")
    converted = (field_type.to_proto(element) for element in value if not is_missing(element))
    return [cast(ScalarProtoFieldValue, element) for element in converted if element is not None]


def trim_trailing_fill_values(values: np.ndarray, fill_value: Any) -> list[np.ndarray]:
    """
    Strip trailing fill values from a numpy array of datapoints.

    This is necessary because our xarray conversion pads datapoints with trailing fill values to make sure each
    datapoint has the same length (that of the longest datapoint). However, we don't want to include those trailing
    values when ingesting the data.

    Args:
        values: Numpy array of datapoints.
        fill_value: The fill value for the field (inferred from its type).

    Returns:
        List of datapoints, potentially each with different length.
    """
    is_fill_value = np.equal(values, fill_value)
    # special handling for np.nan since (np.nan == np.nan) is False
    if np.issubdtype(values.dtype, np.floating):
        is_fill_value |= np.isnan(values)
    elif np.issubdtype(values.dtype, np.timedelta64) or np.issubdtype(values.dtype, np.datetime64):
        is_fill_value |= np.isnat(values)

    if is_fill_value.ndim == 3:  # nested messages that have a third dimension
        is_fill_value = is_fill_value.all(-1)

    if is_fill_value.ndim != 2:
        raise ValueError(f"Expected a 2D array of fill values, got {is_fill_value.ndim}D")

    if np.all(is_fill_value):
        # we only got fill values, which only makes sense if they really are encoded in the protobuf
        return list(values)

    rows = []
    for row, row_fill_values in zip(values, is_fill_value, strict=True):
        (fill_value_indices,) = np.where(~row_fill_values)
        if len(fill_value_indices) > 0:
            rows.append(row[: np.max(fill_value_indices) + 1])
        else:
            rows.append(row)
    return rows


def extract_datapoint_ids(datapoints: DatapointIDs) -> list[UUID]:
    if isinstance(datapoints, pd.DataFrame | xr.Dataset):
        datapoints = datapoints["id"]

    if isinstance(datapoints, xr.DataArray):
        datapoints = datapoints.to_numpy()

    return [UUID(datapoint) if isinstance(datapoint, str) else datapoint for datapoint in datapoints]
