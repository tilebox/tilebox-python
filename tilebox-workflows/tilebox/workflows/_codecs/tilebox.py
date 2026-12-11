from base64 import b64decode, b64encode
from datetime import datetime
from typing import Any

import msgspec
from protobuf import Message

from tilebox.workflows._codec import Codec, CodecRegistry


def _protobuf_codec(python_type: type, message_type: type[Message]) -> Codec:
    def encode(value: Any) -> dict[str, Any]:
        return msgspec.json.decode(value.to_message().to_json(use_proto_field_name=True))

    def decode(value: dict[str, Any]) -> Any:
        return python_type.from_message(message_type.from_json(msgspec.json.encode(value)))  # ty: ignore[missing-attribute]

    return Codec(python_type, encode, decode, overrides_native=True)


def _encode_asset_collection(collection: Any) -> dict[str, str]:
    compiled = collection.to_fields()
    encoded = {"assets": b64encode(compiled["assets"].to_binary()).decode("ascii")}
    if "storage" in compiled:
        encoded["storage"] = b64encode(compiled["storage"].to_binary()).decode("ascii")
    if "authentication" in compiled:
        encoded["authentication"] = b64encode(compiled["authentication"].to_binary()).decode("ascii")
    return encoded


def _decode_asset_collection(
    asset_collection_type: type,
    assets_message: type[Message],
    storage_message: type[Message],
    auth_message: type[Message],
    value: Any,
) -> Any:
    if not isinstance(value, dict) or not isinstance(value.get("assets"), str):
        raise TypeError("Invalid AssetCollection encoding: expected object with base64-encoded 'assets' field")
    storage_raw = value.get("storage")
    auth_raw = value.get("authentication")
    if (storage_raw is not None and not isinstance(storage_raw, str)) or (
        auth_raw is not None and not isinstance(auth_raw, str)
    ):
        raise TypeError("Invalid AssetCollection encoding: optional registries must be base64-encoded strings")
    assets = assets_message.from_binary(b64decode(value["assets"]))
    storage = storage_message.from_binary(b64decode(storage_raw)) if storage_raw is not None else None
    authentication = auth_message.from_binary(b64decode(auth_raw)) if auth_raw is not None else None
    return asset_collection_type.from_fields(assets, storage=storage, authentication=authentication)  # ty: ignore[missing-attribute]


def _decode_asset(
    asset_collection_type: type,
    assets_message: type[Message],
    storage_message: type[Message],
    auth_message: type[Message],
    value: Any,
) -> Any:
    collection = _decode_asset_collection(asset_collection_type, assets_message, storage_message, auth_message, value)
    if len(collection) != 1:
        raise ValueError(f"Invalid Asset encoding: expected 1 asset, got {len(collection)}")
    return next(iter(collection.values()))


def _decode_time_interval(time_interval_type: type, message_type: type[Message], value: dict[str, Any]) -> Any:
    """Decode both the legacy JSON wire shape and the current protobuf-JSON shape."""
    if "start" in value or "end" in value:
        return time_interval_type(
            start=datetime.fromisoformat(value["start"]),
            end=datetime.fromisoformat(value["end"]),
            start_exclusive=value.get("start_exclusive", False),
            end_inclusive=value.get("end_inclusive", False),
        )
    return time_interval_type.from_message(message_type.from_json(msgspec.json.encode(value)))  # ty: ignore[missing-attribute]


def register(registry: CodecRegistry, python_type: type) -> None:
    from _tilebox.tilebox.v1.query_pb import IDInterval as IDIntervalMessage  # noqa: PLC0415
    from _tilebox.tilebox.v1.query_pb import TimeInterval as TimeIntervalMessage  # noqa: PLC0415
    from tilebox.query import IDInterval, TimeInterval  # noqa: PLC0415

    registry.register(
        Codec(
            TimeInterval,
            lambda value: msgspec.json.decode(value.to_message().to_json(use_proto_field_name=True)),
            lambda value: _decode_time_interval(TimeInterval, TimeIntervalMessage, value),
            overrides_native=True,
        )
    )
    registry.register(_protobuf_codec(IDInterval, IDIntervalMessage))
    modules = {base.__module__ for base in python_type.__mro__}
    if any(module.startswith("tilebox.datasets.") for module in modules):
        from tilebox.datasets.data.data_access import SpatialFilter  # noqa: PLC0415
        from tilebox.datasets.v1.data_access_pb import SpatialFilter as SpatialFilterMessage  # noqa: PLC0415

        registry.register(_protobuf_codec(SpatialFilter, SpatialFilterMessage))
    if any(module.startswith("tilebox.datasets.assets") for module in modules):
        from tilebox.datasets.assets.assets import Asset, AssetCollection  # noqa: PLC0415
        from tilebox.datasets.stac.v1.asset_pb import Assets  # noqa: PLC0415
        from tilebox.datasets.stac.v1.authentication_pb import Authentication  # noqa: PLC0415
        from tilebox.datasets.stac.v1.storage_pb import Storage  # noqa: PLC0415

        registry.register(
            Codec(
                AssetCollection,
                _encode_asset_collection,
                lambda value: _decode_asset_collection(AssetCollection, Assets, Storage, Authentication, value),
                overrides_native=True,
            )
        )
        registry.register(
            Codec(
                Asset,
                lambda value: _encode_asset_collection(AssetCollection.from_assets([value])),
                lambda value: _decode_asset(AssetCollection, Assets, Storage, Authentication, value),
                overrides_native=True,
            )
        )
