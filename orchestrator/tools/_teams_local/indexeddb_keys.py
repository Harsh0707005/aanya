"""Chromium IndexedDB backing-store key decoding.

The LevelDB user_key (after stripping the internal 8-byte sequence/type
suffix — see dedup.py) for a real IndexedDB record begins with a
`KeyPrefix` identifying which database/object-store/index it belongs to.
This is NOT three plain varints — per Chromium's own
`content/browser/indexed_db/indexed_db_leveldb_coding.cc`
(`KeyPrefix::Encode`/`KeyPrefix::Decode`), it's a single leading "descriptor"
byte that packs the BYTE WIDTH of each of the three following fields, which
are then each stored as raw big-endian bytes of that width (not varints):

    byte0 = (database_id_bytes-1)<<5 | (object_store_id_bytes-1)<<2 | (index_id_bytes-1)
    database_id_bytes bytes, big-endian, unsigned      (3-bit width field: 1..8 bytes)
    object_store_id_bytes bytes, big-endian, unsigned  (3-bit width field: 1..8 bytes)
    index_id_bytes bytes, big-endian, unsigned         (2-bit width field: 1..4 bytes)

This packing is what keeps the prefix's lexicographic byte order matching
numeric order for the ids, which LevelDB relies on for range scans — the
reason to get this right rather than leaving it as a rough varint guess.

`index_id == 1` (ObjectStoreDataIndexId) marks "this is the object store's
own data" — the actual stored objects, which is what we want for message
extraction. Other small index_ids (0, or >1) are Chromium-internal
metadata/index records, mostly skippable for message extraction (though a
raw-string scan is still applied to them as a fallback elsewhere).
"""

from __future__ import annotations

from dataclasses import dataclass

OBJECT_STORE_DATA_INDEX_ID = 1

# Sanity bounds — Teams' own IndexedDB usage has a handful of databases/
# stores, so implausibly large ids indicate we've misparsed a key that
# isn't actually a plain key-prefix record at all (e.g. a metadata blob).
_MAX_PLAUSIBLE_ID = 10_000


@dataclass
class KeyPrefix:
    database_id: int
    object_store_id: int
    index_id: int
    remainder: bytes  # whatever follows the prefix — the encoded IDB key (+ version, for object-store data)

    @property
    def is_object_store_data(self) -> bool:
        return self.index_id == OBJECT_STORE_DATA_INDEX_ID


def decode_key_prefix(user_key: bytes) -> KeyPrefix | None:
    """Decode the (database_id, object_store_id, index_id) prefix using
    Chromium's real packed-width encoding. Returns None if the key is too
    short or the decoded ids look implausible (almost certainly not a real
    key-prefix record — e.g. a global-metadata row with a different shape)."""
    if not user_key:
        return None
    first = user_key[0]
    db_len = ((first >> 5) & 0x07) + 1
    os_len = ((first >> 2) & 0x07) + 1
    idx_len = (first & 0x03) + 1
    pos = 1
    end = pos + db_len + os_len + idx_len
    if end > len(user_key):
        return None
    database_id = int.from_bytes(user_key[pos : pos + db_len], "big")
    pos += db_len
    object_store_id = int.from_bytes(user_key[pos : pos + os_len], "big")
    pos += os_len
    index_id = int.from_bytes(user_key[pos : pos + idx_len], "big")
    pos += idx_len
    if database_id > _MAX_PLAUSIBLE_ID or object_store_id > _MAX_PLAUSIBLE_ID:
        return None
    return KeyPrefix(database_id, object_store_id, index_id, user_key[pos:])
