"""Internal STAC asset URI parsers, authentication plugins, and obstore builders."""

from tilebox.storage.assets.registry import Registry, StoreSpec, uri_scheme

__all__ = ["Registry", "StoreSpec", "uri_scheme"]
