from typing import Literal

from sanic_ext.extensions.openapi import openapi

from src.utils.base import BaseModel


@openapi.component()
class ManagedExtension(BaseModel):
    name: str
    kind: Literal['plugin', 'addon']
    source: dict
    enabled: bool
    strict: bool
    pinned: str | None
    installed: str | None
    state: Literal['installed', 'missing', 'disabled', 'needs_endstone']
    load_problems: list[str] | None  # None until the load check has run (shortly after the server started)


@openapi.component()
class UnmanagedExtension(BaseModel):
    kind: Literal['plugin', 'addon']
    name: str | None
    version: str | None
    location: str | None
    plugins: list[str] = []  # plugin: the Endstone plugins the package provides
    id: str | None = None  # addon: the pack ID the world enables
    missing: bool = False  # addon: enabled by the world, but no such pack is installed


@openapi.component()
class ExtensionList(BaseModel):
    level: str | None
    managed: list[ManagedExtension]
    unmanaged: list[UnmanagedExtension]
