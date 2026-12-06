"""hashAB helpers: sign, and verify an existing signature (by recovering its nonce).

calcHashAB's output is  03 00 | mix(rnd[23]) | phase2[32]  followed by a byte
permutation and a per-byte bijective mapping. Both are invertible, so the 23-byte
nonce of any signature can be recovered and the signature recomputed — which lets us
check, against files iTunes wrote, that we hash exactly the right bytes with the right
FireWire GUID before we ever write to the iPod.
"""
from __future__ import annotations

import struct

from ipodsync._hashab_py import FINAL_PERM, calc_hashab


def _u8(x):
    return x & 0xFF


_FWD_MAP = []
for _x in range(256):
    _y = _u8(93 ^ _u8(13 * _x))
    if _x % 2 == 1:
        _y ^= 0x80
    _FWD_MAP.append(_y)
_INV_MAP = {y: x for x, y in enumerate(_FWD_MAP)}
_MIX = [_u8(69 * x + 118 * (x & 0x5D) + 17) for x in range(256)]
_INV_MIX = {y: x for x, y in enumerate(_MIX)}
assert len(_INV_MAP) == 256 and len(_INV_MIX) == 256, "hashAB byte maps are not bijective"


def recover_nonce(sig: bytes) -> bytes:
    t = bytearray(sig)
    for i in range(55):
        t[i + 2] = _INV_MAP[t[i + 2]]
    perm = struct.unpack("<55I", FINAL_PERM)
    for i in reversed(range(55)):
        p = perm[i] + 2
        t[p], t[i + 2] = t[i + 2], t[p]
    return bytes(_INV_MIX[b] for b in t[2:25])


def sign(sha1: bytes, guid: bytes, nonce: bytes) -> bytes:
    return calc_hashab(sha1, guid, nonce)


def verify(sig: bytes, sha1: bytes, guid: bytes) -> bool:
    if len(sig) != 57 or sig[:2] != b"\x03\x00":
        return False
    return calc_hashab(sha1, guid, recover_nonce(sig)) == bytes(sig)
