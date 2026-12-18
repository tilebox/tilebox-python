from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import assert_type

import numpy as np
import pytest
import xarray as xr
from protobuf import Message

from tilebox.datasets import LazyMessage, iter_datapoints
from tilebox.datasets.assets import (
    Asset,
    AssetCollection,
    AssetLocation,
    Band,
    MediaType,
)
from tilebox.datasets.stac.v1.asset_metadata_pb import (
    ClassificationBitField,
    ClassificationClass,
    EOCommonName,
    EOProperties,
    RasterProperties,
)
from tilebox.datasets.stac.v1.asset_pb import (
    Asset as ProtoAsset,
)
from tilebox.datasets.stac.v1.asset_pb import (
    AssetAccessProfile,
    Assets,
    DataType,
    KnownAssetRole,
)
from tilebox.datasets.stac.v1.asset_pb import AssetLocation as ProtoAssetLocation
from tilebox.datasets.stac.v1.asset_pb import Band as ProtoBand
from tilebox.datasets.stac.v1.authentication_pb import (
    Authentication,
    AuthenticationFlow,
    AuthenticationParameter,
    OAuth2Flow,
    SignedURLFlow,
)
from tilebox.datasets.stac.v1.authentication_pb import (
    AuthenticationScheme as AuthenticationSchemeProto,
)
from tilebox.datasets.stac.v1.core_pb import KnownMediaType, Links
from tilebox.datasets.stac.v1.core_pb import MediaType as ProtoMediaType
from tilebox.datasets.stac.v1.sar_pb import (
    SARFrequencyBand,
    SARObservationDirection,
    SARPolarization,
    SARProperties,
)
from tilebox.datasets.stac.v1.storage_pb import KnownStorageType, Storage, StorageScheme

TESTDATA = Path(__file__).parent / "testdata"


def _scalar(*, lazy: bool = False, **variables: object) -> xr.Dataset:
    if lazy:
        variables = {
            name: LazyMessage(type(value), value.to_binary()) if isinstance(value, Message) else value
            for name, value in variables.items()
        }
    return xr.Dataset({name: xr.DataArray(np.array(value, dtype=object)) for name, value in variables.items()})


def _read_real_fixture() -> tuple[Assets, Storage]:
    """Read real Sentinel-2 metadata captured from the public Tilebox dataset.

    These raw protobuf messages are the first result returned on 2026-07-29 by
    ``tilebox dataset query open_data.aws_earth.sentinel2 --last 10Y --limit 1``.
    The datapoint's STAC ID is ``S2A_T33TWM_20161102T100149_L2A``. It has no
    authentication metadata, so no synthetic Authentication fixture is stored.
    """
    assets = Assets.from_binary((TESTDATA / "sentinel2_assets.binpb").read_bytes())
    storage = Storage.from_binary((TESTDATA / "sentinel2_storage.binpb").read_bytes())
    return assets, storage


@pytest.mark.parametrize("lazy", [False, True])
def test_real_sentinel2_fixture_decodes_to_self_contained_assets(lazy: bool) -> None:
    assets_message, storage = _read_real_fixture()
    # An unrelated malformed field must stay lazy during asset discovery.
    links = LazyMessage(Links, b"\x0a\xff")
    datapoint = _scalar(
        catalog=LazyMessage(Assets, assets_message.to_binary()) if lazy else assets_message,
        storage=LazyMessage(Storage, storage.to_binary()) if lazy else storage,
        links=links,
    )
    assets = AssetCollection.from_datapoint(datapoint)
    assert links.to_binary() == b"\x0a\xff"

    assert len(assets) == 23
    red = assets["red"]
    assert red.href.endswith("/S2A_T33TWM_20161102T100149_L2A/B04.tif")
    assert isinstance(red.primary, AssetLocation)
    s3_alternate = red.alternates["s3"]
    assert isinstance(s3_alternate, AssetLocation)
    assert s3_alternate.href == (
        "s3://e84-earth-search-sentinel-data/sentinel-2-c1-l2a/33/T/WM/2016/11/S2A_T33TWM_20161102T100149_L2A/B04.tif"
    )
    assert s3_alternate.storage_schemes["earth-search"].region == "us-west-2"
    assert red.media_type == "image/tiff; application=geotiff; profile=cloud-optimized"
    assert red.roles == frozenset({KnownAssetRole.DATA, KnownAssetRole.REFLECTANCE})
    assert red.raster == RasterProperties(scale=0.0001, offset=-0.1, spatial_resolution=10)
    assert red.bands[0].data_type == DataType.UINT16
    assert red.bands[0].nodata == 0
    assert red.bands[0].raster == red.raster
    assert red.bands[0].eo == EOProperties(
        common_name=EOCommonName.RED,
        center_wavelength=0.665,
        full_width_half_max=0.038,
    )


def test_real_sentinel2_fixture_recompiles_to_identical_optimized_fields() -> None:
    """The public AWS Earth Search fixture retains the Go compiler's canonical layout."""
    assets_message, storage = _read_real_fixture()
    decoded = AssetCollection.from_datapoint(_scalar(assets=assets_message, storage=storage))

    fields = AssetCollection.from_assets(decoded.values()).to_fields()

    assert fields["assets"].to_binary() == assets_message.to_binary()
    assert fields["storage"].to_binary() == storage.to_binary()
    assert len(fields["assets"].access_profiles) == 2
    assert len(fields["assets"].band_profiles) == 12


@pytest.mark.parametrize("lazy", [False, True])
def test_asset_authoring_compiles_profiles_registries_and_custom_field_names(lazy: bool) -> None:
    scheme = StorageScheme(known_type=KnownStorageType.AWS_S3, region="eu-central-1")
    authentication_scheme = AuthenticationSchemeProto(name="signed")
    assets = AssetCollection.from_assets(
        [
            Asset(
                key="red",
                primary=AssetLocation(
                    "https://example.com/item/red.tif",
                    storage_schemes={"main": scheme},
                    authentication_schemes={"signed": authentication_scheme},
                ),
                alternates={
                    "s3": AssetLocation(
                        "s3://bucket/item/red.tif",
                        alternate_name="Amazon S3",
                        storage_schemes={"main": scheme},
                        authentication_schemes={"signed": authentication_scheme},
                    )
                },
                media_type="image/tiff; application=geotiff; profile=cloud-optimized",
                roles=frozenset({"data", "custom-role"}),
            ),
            Asset(
                key="green",
                primary=AssetLocation(
                    "https://example.com/item/green.tif",
                    storage_schemes={"main": scheme},
                    authentication_schemes={"signed": authentication_scheme},
                ),
                alternates={
                    "s3": AssetLocation(
                        "s3://bucket/item/green.tif",
                        alternate_name="Amazon S3",
                        storage_schemes={"main": scheme},
                        authentication_schemes={"signed": authentication_scheme},
                    )
                },
            ),
        ]
    )

    fields = assets.to_fields(fields={"assets": "catalog", "storage": "store", "authentication": "auth"})
    root = fields["catalog"]
    assert isinstance(root, Assets)
    assert root.access_profiles == [
        AssetAccessProfile(base_href="https://example.com/item/", storage_refs=["main"], auth_refs=["signed"]),
        AssetAccessProfile(
            alternate_key="s3",
            default_alternate_name="Amazon S3",
            base_href="s3://bucket/item/",
            storage_refs=["main"],
            auth_refs=["signed"],
        ),
    ]
    assert all(not alternate.has_field("href") for asset in root.assets for alternate in asset.alternates)
    assert fields["store"] == Storage(schemes={"main": scheme})
    assert fields["auth"] == Authentication(schemes={"signed": authentication_scheme})
    compiled_red = next(asset for asset in root.assets if asset.key == "red")
    assert assets["red"].roles == frozenset({KnownAssetRole.DATA, "custom-role"})
    assert compiled_red.roles == [KnownAssetRole.DATA]
    assert compiled_red.custom_roles == ["custom-role"]
    decoded = AssetCollection.from_datapoint(
        _scalar(lazy=lazy, catalog=root, store=fields["store"], auth=fields["auth"]),
        fields={"assets": "catalog", "storage": "store", "authentication": "auth"},
    )
    assert decoded == assets
    assert decoded["red"] == assets["red"]
    assert decoded["green"] == assets["green"]


def test_media_type_has_string_enum_semantics_and_compact_encoding() -> None:
    assert isinstance(MediaType.CLOUD_OPTIMIZED_GEOTIFF, str)
    assert str(MediaType.CLOUD_OPTIMIZED_GEOTIFF) == ("image/tiff; application=geotiff; profile=cloud-optimized")
    assert MediaType.JSON == "application/json"
    assert f"{MediaType.JSON}" == "application/json"
    assert f"{MediaType.JSON:>20}" == "    application/json"

    assets = AssetCollection.from_assets(
        [
            Asset(
                key="enum",
                primary=AssetLocation("https://example.com/enum.tif"),
                media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
            ),
            Asset(
                key="known-string",
                primary=AssetLocation("https://example.com/known-string.json"),
                media_type="application/json",
            ),
            Asset(
                key="custom",
                primary=AssetLocation("https://example.com/custom.bin"),
                media_type="application/x-example",
            ),
        ]
    )

    compiled = assets.to_fields()["assets"]
    compiled_by_key = {asset.key: asset for asset in compiled.assets}
    assert compiled_by_key["enum"].media_type == ProtoMediaType(known=KnownMediaType.CLOUD_OPTIMIZED_GEOTIFF)
    assert compiled_by_key["known-string"].media_type == ProtoMediaType(known=KnownMediaType.JSON)
    assert compiled_by_key["custom"].media_type == ProtoMediaType(custom="application/x-example")

    decoded = AssetCollection.from_datapoint(_scalar(assets=compiled))
    assert decoded["enum"].media_type is (MediaType.CLOUD_OPTIMIZED_GEOTIFF)
    assert decoded["known-string"].media_type is MediaType.JSON
    assert decoded["custom"].media_type == "application/x-example"


def test_primary_and_alternate_names_round_trip() -> None:
    assets = AssetCollection.from_assets(
        [
            Asset(
                key="red",
                primary=AssetLocation("https://example.com/red.tif", alternate_name="HTTPS"),
                alternates={
                    "s3": AssetLocation("s3://bucket/red.tif", alternate_name="Amazon S3"),
                },
            ),
            Asset(
                key="green",
                primary=AssetLocation("https://example.com/green.tif", alternate_name="HTTPS"),
                alternates={
                    "s3": AssetLocation("s3://bucket/green.tif", alternate_name="Amazon S3"),
                },
            ),
        ]
    )

    compiled = assets.to_fields()["assets"]
    profiles = {profile.alternate_key: profile for profile in compiled.access_profiles}

    assert profiles[""].default_alternate_name == "HTTPS"
    assert profiles["s3"].default_alternate_name == "Amazon S3"
    assert all(asset.primary is not None and not asset.primary.has_field("alternate_name") for asset in compiled.assets)
    assert AssetCollection.from_datapoint(_scalar(assets=compiled)) == assets

    names_with_no_common_default = AssetCollection.from_assets(
        [
            Asset(
                key="red",
                primary=AssetLocation("https://example.com/red.tif", alternate_name="HTTPS"),
                alternates={"s3": AssetLocation("s3://bucket/red.tif", alternate_name="Amazon S3")},
            ),
            Asset(
                key="green",
                primary=AssetLocation("https://example.com/green.tif"),
                alternates={"s3": AssetLocation("s3://bucket/green.tif", alternate_name="S3 mirror")},
            ),
        ]
    )

    compiled = names_with_no_common_default.to_fields()["assets"]
    assert all(not profile.has_field("default_alternate_name") for profile in compiled.access_profiles)

    decoded = AssetCollection.from_datapoint(_scalar(assets=compiled))
    assert isinstance(decoded["red"].primary, AssetLocation)
    assert decoded["red"].primary.alternate_name == "HTTPS"
    assert decoded["green"].primary == "https://example.com/green.tif"
    assert isinstance(decoded["red"].alternates["s3"], AssetLocation)
    assert decoded["red"].alternates["s3"].alternate_name == "Amazon S3"
    assert isinstance(decoded["green"].alternates["s3"], AssetLocation)
    assert decoded["green"].alternates["s3"].alternate_name == "S3 mirror"


def test_field_names_are_validated_at_runtime() -> None:
    assets = AssetCollection.from_assets([Asset(key="data", primary=AssetLocation("https://example.com/data.tif"))])
    datapoint = _scalar(assets=assets.to_fields()["assets"])

    for fields, error in (
        ({"unknown": "value"}, "unknown asset field names"),
        ({"assets": ""}, "cannot be empty"),
        ({"storage": "assets"}, "must be distinct"),
    ):
        with pytest.raises(ValueError, match=error):
            assets.to_fields(fields=fields)  # ty: ignore[no-matching-overload]
        with pytest.raises(ValueError, match=error):
            AssetCollection.from_datapoint(datapoint, fields=fields)  # ty: ignore[invalid-argument-type]

    with pytest.raises(TypeError, match="must be a string"):
        assets.to_fields(fields={"assets": 1})  # ty: ignore[no-matching-overload]


def test_band_compilation_lifts_metadata_and_interns_profiles() -> None:
    band = Band(
        name="red",
        data_type=DataType.UINT16,
        nodata=0,
        eo=EOProperties(common_name=EOCommonName.RED, center_wavelength=0.665),
        raster=RasterProperties(scale=0, offset=0, spatial_resolution=10),
    )
    assets = AssetCollection.from_assets(
        Asset(
            key=key,
            primary=AssetLocation(f"https://example.com/{key}.tif"),
            bands=(band,),
        )
        for key in ("red-a", "red-b")
    )

    root = assets.to_fields()["assets"]

    assert len(root.band_profiles) == 1
    assert [asset.band_profile_indices for asset in root.assets] == [[0], [0]]
    assert all(asset.data_type == DataType.UINT16 for asset in root.assets)
    assert all(asset.has_field("nodata") and asset.nodata == 0 for asset in root.assets)
    assert all(asset.raster == RasterProperties(scale=0, offset=0, spatial_resolution=10) for asset in root.assets)
    assert all(asset.eo is None for asset in root.assets)
    assert root.band_profiles[0].eo == band.eo
    decoded = AssetCollection.from_datapoint(_scalar(assets=root))
    assert decoded == assets
    assert decoded["red-a"] == assets["red-a"]
    assert decoded["red-b"] == assets["red-b"]


@pytest.mark.parametrize("placement", ["asset", "inherited", "shared", "override", "distinct"])
def test_classification_bitfields_round_trip(placement: str) -> None:
    cloud = ClassificationBitField(
        offset=0,
        length=2,
        name="cloud",
        description="Cloud confidence",
        roles=["cloud", "quality"],
        classes=[ClassificationClass(value=0, name="clear"), ClassificationClass(value=3, name="high")],
    )
    snow = ClassificationBitField(
        offset=5,
        length=1,
        name="snow",
        classes=[ClassificationClass(value=0, name="absent"), ClassificationClass(value=1, name="present")],
    )
    defaults = (cloud, snow)
    asset_bitfields = defaults if placement in {"asset", "inherited", "override"} else ()
    bands = {
        "asset": (),
        "inherited": (Band(name="qa"), Band(name="qa2")),
        "shared": (Band(name="qa", bitfields=defaults), Band(name="qa2", bitfields=defaults)),
        "override": (Band(name="qa"), Band(name="qa2", bitfields=(snow,))),
        "distinct": (Band(name="qa", bitfields=(cloud,)), Band(name="qa", bitfields=(snow,))),
    }[placement]
    expected_bands = {
        "asset": (),
        "inherited": (defaults, defaults),
        "shared": (defaults, defaults),
        "override": (defaults, (snow,)),
        "distinct": ((cloud,), (snow,)),
    }[placement]
    expected_asset = () if placement == "distinct" else defaults
    authored = AssetCollection.from_assets(
        [Asset(key="qa", primary=AssetLocation("https://example.com/qa.tif"), bitfields=asset_bitfields, bands=bands)]
    )
    assert tuple(band.bitfields for band in authored["qa"].bands) == expected_bands

    compiled = authored.to_fields()["assets"]
    assert tuple(compiled.assets[0].bitfields) == expected_asset
    sparse_bitfields = [compiled.band_profiles[index].bitfields for index in compiled.assets[0].band_profile_indices]
    assert sparse_bitfields == [list(bits) if bits != expected_asset else [] for bits in expected_bands]

    wire = Assets.from_binary(compiled.to_binary())
    if placement != "distinct":
        assert wire.assets[0].bitfields[0].has_field("offset")
        assert wire.assets[0].bitfields[0].offset == 0
        assert wire.assets[0].bitfields[0].classes[0].has_field("value")
    decoded = AssetCollection.from_datapoint(_scalar(assets=wire))
    assert decoded["qa"].bitfields == expected_asset
    assert tuple(band.bitfields for band in decoded["qa"].bands) == expected_bands
    assert decoded == authored


def test_sar_metadata_is_lifted_field_by_field_and_round_trips() -> None:
    def sar_properties(resolution_range: float | None = None) -> SARProperties:
        return SARProperties(
            polarizations=[SARPolarization.VV],
            instrument_mode="IW",
            frequency_band=SARFrequencyBand.C,
            center_frequency=5.405,
            resolution_range=resolution_range,
            looks_range=0,
            observation_direction=SARObservationDirection.RIGHT,
            beam_ids=["beam"],
        )

    assets = AssetCollection.from_assets(
        [
            Asset(
                key="data",
                primary=AssetLocation("https://example.com/data.tif"),
                bands=(
                    Band(name="vv-near", sar=sar_properties(10)),
                    Band(name="vv-far", sar=sar_properties(20)),
                ),
            )
        ]
    )

    root = assets.to_fields()["assets"]
    compiled = root.assets[0]

    assert compiled.sar == sar_properties()
    sar_profiles = [profile.sar for profile in root.band_profiles]
    assert all(profile is not None for profile in sar_profiles)
    assert [profile.resolution_range for profile in sar_profiles if profile is not None] == [20, 10]
    assert all(profile.has_field("resolution_range") for profile in sar_profiles if profile is not None)
    assert all(not profile.has_field("center_frequency") for profile in sar_profiles if profile is not None)
    assert AssetCollection.from_datapoint(_scalar(assets=root)) == assets


def test_asset_authoring_validation_and_registry_merge() -> None:
    location = AssetLocation("https://example.com/data.tif")
    with pytest.raises(ValueError, match="asset key cannot be empty"):
        AssetCollection.from_assets([Asset(key="", primary=location)])
    with pytest.raises(ValueError, match="duplicate asset key"):
        AssetCollection.from_assets([Asset(key="data", primary=location), Asset(key="data", primary=location)])

    scheme = StorageScheme(region="eu-west-1")
    assets = AssetCollection.from_assets(
        [Asset(key="data", primary=AssetLocation(location.href, storage_schemes={"main": scheme}))]
    )
    fields = assets.to_fields(storage=Storage(schemes={"link-only": StorageScheme(region="us-west-2")}))
    assert set(fields["storage"].schemes) == {"main", "link-only"}
    with pytest.raises(ValueError, match="conflicting scheme"):
        assets.to_fields(storage=Storage(schemes={"main": StorageScheme(region="different")}))
    with pytest.raises(ValueError, match="field names must be distinct"):
        assets.to_fields(fields={"storage": "assets"})

    first_auth = AuthenticationSchemeProto(flows=[AuthenticationFlow(oauth2=OAuth2Flow(scopes={"a": "A", "b": "B"}))])
    equal_auth = AuthenticationSchemeProto(flows=[AuthenticationFlow(oauth2=OAuth2Flow(scopes={"b": "B", "a": "A"}))])
    assets_with_auth = AssetCollection.from_assets(
        [
            Asset(
                key="data",
                primary=AssetLocation(location.href, authentication_schemes={"oauth": first_auth}),
            )
        ]
    )
    assert (
        assets_with_auth.to_fields(authentication=Authentication(schemes={"oauth": equal_auth}))[
            "authentication"
        ].schemes["oauth"]
        == equal_auth
    )


def test_nan_and_empty_band_extensions_round_trip_semantically() -> None:
    assets = AssetCollection.from_assets(
        [
            Asset(
                key="data",
                primary=AssetLocation("https://example.com/data.tif"),
                bands=(Band(name="band", nodata=float("nan"), eo=EOProperties()),),
            )
        ]
    )

    packed = assets.to_fields()["assets"]
    reparsed = Assets.from_binary(packed.to_binary())
    decoded = AssetCollection.from_datapoint(_scalar(assets=reparsed))

    assert packed.assets[0].has_field("nodata")
    assert not packed.band_profiles[0].has_field("nodata")
    assert decoded == assets


@pytest.mark.parametrize(
    ("root", "error"),
    [
        (
            Assets(
                access_profiles=[AssetAccessProfile(base_href="https://example.com/")],
                assets=[ProtoAsset(primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"))],
            ),
            "asset key cannot be empty",
        ),
        (
            Assets(
                access_profiles=[AssetAccessProfile(alternate_key="s3", base_href="s3://bucket/")],
                assets=[ProtoAsset(key="data", primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"))],
            ),
            "primary location uses alternate profile",
        ),
        (
            Assets(
                access_profiles=[AssetAccessProfile()],
                assets=[ProtoAsset(key="data", primary=ProtoAssetLocation(access_profile_index=0, href=""))],
            ),
            "primary location href cannot be empty",
        ),
        (
            Assets(
                access_profiles=[AssetAccessProfile(base_href="https://example.com/")],
                assets=[
                    ProtoAsset(
                        key="data",
                        primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"),
                        roles=[KnownAssetRole.UNSPECIFIED],
                    )
                ],
            ),
            "invalid role",
        ),
    ],
)
def test_malformed_assets_messages_are_rejected(root: Assets, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        AssetCollection.from_datapoint(_scalar(assets=root))


@pytest.mark.parametrize(
    "media_type",
    [
        ProtoMediaType(),
        ProtoMediaType(known=KnownMediaType.JSON, custom="application/custom"),
        ProtoMediaType(known=KnownMediaType.UNSPECIFIED),
        ProtoMediaType(custom=""),
    ],
)
def test_malformed_media_types_are_rejected(media_type: ProtoMediaType) -> None:
    root = Assets(
        access_profiles=[AssetAccessProfile(base_href="https://example.com/")],
        assets=[
            ProtoAsset(
                key="data",
                primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"),
                media_type=media_type,
            )
        ],
    )
    with pytest.raises(ValueError, match="media type"):
        AssetCollection.from_datapoint(_scalar(assets=root))


@pytest.mark.parametrize("lazy", [False, True])
def test_discovery_uses_descriptor_type_and_supports_overrides(lazy: bool) -> None:
    root = Assets(
        access_profiles=[AssetAccessProfile(base_href="https://example.com/")],
        assets=[ProtoAsset(key="data", primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"))],
    )
    datapoint = _scalar(lazy=lazy, not_named_assets=root, other=root)
    with pytest.raises(ValueError, match=r"ambiguous datasets\.stac\.v1\.Assets"):
        AssetCollection.from_datapoint(datapoint)

    decoded = AssetCollection.from_datapoint(datapoint, fields={"assets": "other"})
    assert decoded["data"].primary == "https://example.com/data.tif"
    assert decoded["data"].href == "https://example.com/data.tif"
    with pytest.raises(ValueError, match="not present"):
        AssetCollection.from_datapoint(datapoint, fields={"assets": "missing"})


@pytest.mark.parametrize("lazy", [False, True])
def test_context_ambiguity_and_explicit_override(lazy: bool) -> None:
    root = Assets(
        access_profiles=[AssetAccessProfile(base_href="s3://bucket/", storage_refs=["main"])],
        assets=[ProtoAsset(key="data", primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"))],
    )
    first = Storage(schemes={"main": StorageScheme(region="eu-west-1")})
    second = Storage(schemes={"main": StorageScheme(region="us-west-2")})
    # Exercise mixed eager/lazy inputs as well as the existing eager-only case.
    datapoint = _scalar(
        root=LazyMessage(Assets, root.to_binary()) if lazy else root,
        first=first,
        second=LazyMessage(Storage, second.to_binary()) if lazy else second,
    )
    with pytest.raises(ValueError, match=r"ambiguous datasets\.stac\.v1\.Storage"):
        AssetCollection.from_datapoint(datapoint)
    decoded = AssetCollection.from_datapoint(datapoint, fields={"storage": "second"})
    assert isinstance(decoded["data"].primary, AssetLocation)
    assert decoded["data"].primary.storage_schemes["main"].region == "us-west-2"


def test_locations_reuse_generated_storage_and_authentication_messages() -> None:
    root = Assets(
        access_profiles=[AssetAccessProfile(base_href="s3://bucket/", storage_refs=["main"], auth_refs=["signed"])],
        assets=[ProtoAsset(key="data", primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"))],
    )
    scheme_message = StorageScheme(
        known_type=KnownStorageType.CUSTOM_S3,
        bucket="bucket",
        account="account",
    )
    storage = Storage(schemes={"main": scheme_message})
    signed_url = SignedURLFlow(parameters={"token": AuthenticationParameter(required=True)})
    authentication_scheme = AuthenticationSchemeProto(
        flows=[AuthenticationFlow(key="authorizationCode", signed_url=signed_url)]
    )
    authentication = Authentication(schemes={"signed": authentication_scheme})

    location = AssetCollection.from_datapoint(_scalar(root=root, storage=storage, authentication=authentication))[
        "data"
    ].primary
    assert isinstance(location, AssetLocation)
    scheme = location.storage_schemes["main"]
    assert scheme is scheme_message
    assert scheme.bucket == "bucket"
    assert scheme.account == "account"
    assert location.authentication_schemes["signed"] is authentication_scheme
    assert location.authentication_schemes["signed"].flows[0].signed_url == signed_url
    with pytest.raises(TypeError):
        location.storage_schemes["new"] = scheme  # ty: ignore[invalid-assignment]


def test_alternate_href_absent_empty_and_nonempty_are_distinct() -> None:
    root = Assets(
        access_profiles=[
            AssetAccessProfile(base_href="https://primary/"),
            AssetAccessProfile(alternate_key="inherited", base_href="https://inherited/"),
            AssetAccessProfile(alternate_key="empty", base_href="https://empty/"),
            AssetAccessProfile(alternate_key="other", base_href="https://other/"),
        ],
        assets=[
            ProtoAsset(
                key="data",
                primary=ProtoAssetLocation(access_profile_index=0, href="file.tif"),
                alternates=[
                    ProtoAssetLocation(access_profile_index=1),
                    ProtoAssetLocation(access_profile_index=2, href=""),
                    ProtoAssetLocation(access_profile_index=3, href="different.tif"),
                ],
            )
        ],
    )
    decoded = AssetCollection.from_datapoint(_scalar(root=root))["data"]
    assert decoded.alternates["inherited"] == "https://inherited/file.tif"
    assert decoded.alternates["empty"] == "https://empty/"
    assert decoded.alternates["other"] == "https://other/different.tif"


def test_band_inheritance_is_field_by_field() -> None:
    root = Assets(
        access_profiles=[AssetAccessProfile(base_href="file:///")],
        band_profiles=[ProtoBand(name="red", raster=RasterProperties(scale=2))],
        assets=[
            ProtoAsset(
                key="data",
                primary=ProtoAssetLocation(access_profile_index=0, href="tmp/data.tif"),
                band_profile_indices=[0],
                data_type=DataType.UINT16,
                nodata=-1,
                raster=RasterProperties(offset=3, spatial_resolution=10),
            )
        ],
    )
    band = AssetCollection.from_datapoint(_scalar(root=root))["data"].bands[0]
    assert band.data_type == DataType.UINT16
    assert band.nodata == -1
    assert band.raster == RasterProperties(scale=2, offset=3, spatial_resolution=10)


def test_missing_referenced_context_is_rejected() -> None:
    root = Assets(
        access_profiles=[AssetAccessProfile(base_href="s3://bucket/", storage_refs=["missing"])],
        assets=[ProtoAsset(key="data", primary=ProtoAssetLocation(access_profile_index=0, href="data.tif"))],
    )
    with pytest.raises(ValueError, match="missing storage scheme 'missing'"):
        AssetCollection.from_datapoint(_scalar(root=root))


def test_iter_datapoints_and_multi_datapoint_error() -> None:
    data = xr.Dataset({"value": ("time", [1, 2, 3])})
    assert [datapoint.value.item() for datapoint in iter_datapoints(data)] == [1, 2, 3]
    assert list(iter_datapoints(xr.Dataset())) == []
    with pytest.raises(ValueError, match=r"(?s)received 3.*dimension 'time'"):
        AssetCollection.from_datapoint(data)
    with pytest.raises(ValueError, match=r"'sample'.*not present"):
        list(iter_datapoints(data, dimension="sample"))
    data["assets"] = (
        "time",
        [
            LazyMessage(
                Assets,
                Assets(
                    access_profiles=[AssetAccessProfile(base_href="https://example.com/")],
                    assets=[
                        ProtoAsset(
                            key=str(index), primary=ProtoAssetLocation(access_profile_index=0, href=f"{index}.tif")
                        )
                    ],
                ).to_binary(),
            )
            for index in range(3)
        ],
    )
    assert [list(AssetCollection.from_datapoint(row)) for row in iter_datapoints(data)] == [["0"], ["1"], ["2"]]


def test_asset_collection_from_fields_roundtrip() -> None:
    storage_scheme = StorageScheme(
        known_type=KnownStorageType.AWS_S3,
        region="eu-central-1",
        requester_pays=True,
    )
    auth_scheme = AuthenticationSchemeProto(name="s3-creds")
    collection = AssetCollection.from_assets(
        [
            Asset(
                key="red",
                primary=AssetLocation(
                    href="s3://bucket/scene/B04.tif",
                    storage_schemes={"aws": storage_scheme},
                    authentication_schemes={"creds": auth_scheme},
                ),
                alternates={
                    "https": AssetLocation(
                        href="https://example.com/scene/B04.tif",
                        alternate_name="Public HTTPS",
                    )
                },
                media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
                roles=frozenset({KnownAssetRole.DATA}),
                bands=(Band(name="B04", data_type=DataType.UINT16),),
            )
        ]
    )

    compiled = collection.to_fields()
    assert AssetCollection.from_fields(**compiled) == collection

    empty = AssetCollection.from_assets([])
    assert AssetCollection.from_fields(**empty.to_fields()) == empty

    with pytest.raises(TypeError, match="Assets message"):
        AssetCollection.from_fields("not-assets")  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="Storage message"):
        AssetCollection.from_fields(compiled["assets"], storage="not-storage")  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="Authentication message"):
        AssetCollection.from_fields(compiled["assets"], authentication="not-auth")  # ty: ignore[invalid-argument-type]


def test_asset_string_locations_href_and_tbx_validation() -> None:
    s3_alt = AssetLocation("s3://example-bucket/flights/2026-05-01/ortho.tif", alternate_name="AWS S3")
    ortho = Asset(
        key="ortho",
        primary="tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho.tif",
        alternates={"https": "https://cdn.example.com/ortho.tif", "s3": s3_alt},
        media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
    )
    assert_type(ortho.primary, str | AssetLocation)
    assert_type(ortho.alternates, Mapping[str, str | AssetLocation])
    assert_type(ortho.href, str)
    assert ortho.primary == "tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho.tif"
    assert ortho.href == "tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho.tif"
    assert ortho.alternates == {"https": "https://cdn.example.com/ortho.tif", "s3": s3_alt}

    # Asset.href works identically whether primary is a str or an AssetLocation.
    wrapped = Asset(
        key="ortho",
        primary=AssetLocation("tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho.tif"),
        alternates={"https": AssetLocation("https://cdn.example.com/ortho.tif"), "s3": s3_alt},
        media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
    )
    assert wrapped.href == ortho.href

    # Bare AssetLocation normalizes to plain str inside AssetCollection and round-trips identically.
    from_strings = AssetCollection.from_assets([ortho])
    from_wrapped = AssetCollection.from_assets([wrapped])
    assert from_strings == from_wrapped
    assert from_wrapped["ortho"].primary == "tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho.tif"
    assert from_wrapped["ortho"].alternates["https"] == "https://cdn.example.com/ortho.tif"
    assert from_wrapped["ortho"].alternates["s3"] == s3_alt

    replaced = replace(ortho, primary="tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho-v2.tif")
    assert replaced.href == "tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho-v2.tif"

    collection = AssetCollection.from_assets(
        [
            Asset(
                key="ortho",
                primary="tbx://My-Drone-Bucket-01/flights/2026-05-01/ortho.tif",
                alternates={"https": "https://cdn.example.com/ortho.tif"},
                media_type=MediaType.CLOUD_OPTIMIZED_GEOTIFF,
            ),
            Asset(
                key="thumb",
                primary="tbx://My-Drone-Bucket-01/flights/2026-05-01/scene%20%231%3F.png",
                media_type=MediaType.PNG,
            ),
        ]
    )
    fields = collection.to_fields()
    assert set(fields) == {"assets"}
    assert fields["assets"].access_profiles[0].base_href == "tbx://My-Drone-Bucket-01/flights/2026-05-01/"
    roundtrip = AssetCollection.from_fields(**fields)
    assert roundtrip == collection
    assert isinstance(roundtrip["ortho"].primary, str)
    assert isinstance(roundtrip["ortho"].alternates["https"], str)

    with pytest.raises(TypeError, match="must be a string or AssetLocation"):
        AssetCollection.from_assets([Asset(key="bad", primary=123)])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="alternates must be a mapping"):
        AssetCollection.from_assets(
            [Asset(key="bad", primary="https://example.com/a.tif", alternates=["https://example.com/b.tif"])]  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(TypeError, match="alternate key must be a string"):
        AssetCollection.from_assets(
            [Asset(key="bad", primary="https://example.com/a.tif", alternates={1: "https://example.com/b.tif"})]  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(TypeError, match="must be a string or AssetLocation"):
        AssetCollection.from_assets([Asset(key="bad", primary="https://example.com/a.tif", alternates={"alt": 123})])  # ty: ignore[invalid-argument-type]

    for bad_href in (
        "tbx:my-bucket/a.tif",
        "tbx://my-bucket",
        "tbx://my-bucket/",
        "tbx://my-bucket//a.tif",
        "tbx://user@my-bucket/a.tif",
        "tbx://my-bucket:8080/a.tif",
        "tbx://my-bucket/a.tif?",
        "tbx://my-bucket/a.tif#",
        "tbx://my-bucket/a.tif?x=1",
        "tbx://my-bucket/a.tif#frag",
        "tbx://my-bucket/a\nb.tif",
        "tbx://bad_slug/a.tif",
        "tbx://my-bucket/../a.tif",
        "tbx://my-bucket/%2e%2e/a.tif",
        "tbx://my-bucket/%2Fa.tif",
        "tbx://my-bucket/a%00b.tif",
        "tbx://my-bucket/a//b.tif",
        "tbx://my-bucket/a\\b.tif",
        "tbx://my-bucket/dir/",
    ):
        with pytest.raises(ValueError, match=r"tbx://|bucket-relative|storage location slug"):
            AssetCollection.from_assets([Asset(key="bad", primary=bad_href)])

    with pytest.raises(ValueError, match="cannot specify STAC storage or authentication schemes"):
        AssetCollection.from_assets(
            [
                Asset(
                    key="bad",
                    primary=AssetLocation(
                        "tbx://my-bucket/a.tif",
                        storage_schemes={"aws": StorageScheme(known_type=KnownStorageType.AWS_S3)},
                    ),
                )
            ]
        )
    with pytest.raises(ValueError, match="cannot specify STAC storage or authentication schemes"):
        AssetCollection.from_assets(
            [
                Asset(
                    key="bad",
                    primary=AssetLocation(
                        "tbx://my-bucket/a.tif",
                        authentication_schemes={"s3": AuthenticationSchemeProto(name="s3")},
                    ),
                )
            ]
        )
