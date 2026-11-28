"""
Lossless text form of Altium .SchLib / .PcbLib files (vendored from the altium-text tool).

It works on the OLE compound file directly, so unlike an object model it can show every byte of a library, including
what altium-monkey cannot parse.
"""

from __future__ import annotations

from . import cfb, store

GEN = 6  # bump when the text rendering changes


def dump_bytes(buf: bytes, name: str, verify: bool = False, models: str = "expand") -> dict[str, bytes]:
    """Text files of a library: `<component>.txt` per footprint/symbol, `_root.txt`, `_blobs/**` and the layout manifests."""
    return store.dump(buf, name, verify=verify, tag="gen=%d models=%s" % (GEN, models), expand_models=models == "expand")


__all__ = ["cfb", "store", "dump_bytes"]
