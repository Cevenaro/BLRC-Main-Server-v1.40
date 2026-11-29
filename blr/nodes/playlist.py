"""Packed playlist the server browser draws in the MAP and GAME columns.

Default__FoxGameSettingsCommon.PropertyMappings wire keys (the QueryServers k=v names parsed by
USettings::SetPropertyFromStringByName at 0x6E80C0) and the layout in
FoxDataStore_Playlists.BuildPlaylistInfoBySettings: maps are four per int, 8 bits, value is the
provider index plus 1; modes are eight per int, 4 bits, the same way. Zero is an empty slot.
RPL (RandomPlaylist) 0 is an ordered cycle. The details panel draws the first 10 of the 16 entries.
"""
from __future__ import annotations

MAP_KEYS = ("MI1", "MI2", "MI3", "MI4")
MODE_KEYS = ("GI1", "GI2")
TYPE_KEY = "RPL"


def _pack(indexes: list[int], per_word: int, bits: int, words: int) -> list[int]:
    out = [0] * words
    width = (1 << bits) - 1
    for i, index in enumerate(indexes[: per_word * words]):
        out[i // per_word] |= ((int(index) + 1) & width) << ((i % per_word) * bits)
    return out


def playlist_properties(map_indexes: list[int], mode_indexes: list[int]) -> str:
    """k=v pairs for one server, with no PlaylistName (that name is a cooked playlist, not this list)."""
    maps = _pack(map_indexes, 4, 8, 4)
    modes = _pack(mode_indexes, 8, 4, 2)
    parts = [f"{key}={value}" for key, value in zip(MAP_KEYS, maps)]
    parts += [f"{key}={value}" for key, value in zip(MODE_KEYS, modes)]
    parts.append(f"{TYPE_KEY}=0")
    return ",".join(parts)
