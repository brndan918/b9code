"""Pure-Python implementation of DeepSeek's DeepSeekHashV1 PoW challenge.

The web client uses a SHA3-256-style sponge with Keccak-f rounds 1..23
(round 0 is skipped).  This implementation keeps the package self-contained;
solving the current 144,000-iteration challenge can take tens of seconds on
some computers.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from .exceptions import PowError

try:  # numpy 可選：安裝後 PoW 會以向量化方式一次計算上千個 nonce，快非常多
    import numpy as _np
except ImportError:  # pragma: no cover
    _np = None

_MASK64 = (1 << 64) - 1
_RATE = 136  # SHA3-256 rate, in bytes

_ROUND_CONSTANTS = (
    0x0000000000000001,
    0x0000000000008082,
    0x800000000000808A,
    0x8000000080008000,
    0x000000000000808B,
    0x0000000080000001,
    0x8000000080008081,
    0x8000000000008009,
    0x000000000000008A,
    0x0000000000000088,
    0x0000000080008009,
    0x000000008000000A,
    0x000000008000808B,
    0x800000000000008B,
    0x8000000000008089,
    0x8000000000008003,
    0x8000000000008002,
    0x8000000000000080,
    0x000000000000800A,
    0x800000008000000A,
    0x8000000080008081,
    0x8000000000008080,
    0x0000000080000001,
    0x8000000080008008,
)

_ROTATION = (
    0, 1, 62, 28, 27,
    36, 44, 6, 55, 20,
    3, 10, 43, 25, 39,
    41, 45, 15, 21, 8,
    18, 2, 61, 56, 14,
)


def _rol64(value: int, shift: int) -> int:
    if shift == 0:
        return value
    return ((value << shift) | (value >> (64 - shift))) & _MASK64


def _keccak_f_1600_rounds_1_to_23(state: list[int]) -> None:
    """Mutate a 25-lane state using Keccak-f rounds 1 through 23."""
    for round_constant in _ROUND_CONSTANTS[1:]:
        c0 = state[0] ^ state[5] ^ state[10] ^ state[15] ^ state[20]
        c1 = state[1] ^ state[6] ^ state[11] ^ state[16] ^ state[21]
        c2 = state[2] ^ state[7] ^ state[12] ^ state[17] ^ state[22]
        c3 = state[3] ^ state[8] ^ state[13] ^ state[18] ^ state[23]
        c4 = state[4] ^ state[9] ^ state[14] ^ state[19] ^ state[24]

        d0 = c4 ^ _rol64(c1, 1)
        d1 = c0 ^ _rol64(c2, 1)
        d2 = c1 ^ _rol64(c3, 1)
        d3 = c2 ^ _rol64(c4, 1)
        d4 = c3 ^ _rol64(c0, 1)

        for y in range(5):
            offset = y * 5
            state[offset] ^= d0
            state[offset + 1] ^= d1
            state[offset + 2] ^= d2
            state[offset + 3] ^= d3
            state[offset + 4] ^= d4

        b = [0] * 25
        for y in range(5):
            offset = 5 * y
            for x in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rol64(
                    state[offset + x], _ROTATION[offset + x]
                )

        for y in range(5):
            offset = 5 * y
            b0, b1, b2, b3, b4 = b[offset:offset + 5]
            state[offset] = b0 ^ ((~b1) & b2)
            state[offset + 1] = b1 ^ ((~b2) & b3)
            state[offset + 2] = b2 ^ ((~b3) & b4)
            state[offset + 3] = b3 ^ ((~b4) & b0)
            state[offset + 4] = b4 ^ ((~b0) & b1)

        state[0] ^= round_constant


def deepseek_hash_v1(message: bytes) -> bytes:
    """Return the 32-byte DeepSeekHashV1 digest of *message*."""
    if not isinstance(message, bytes):
        raise TypeError("message 必須是 bytes")

    padded = bytearray(message)
    padded.append(0x06)  # SHA3 domain-separation suffix
    padded.extend(b"\x00" * ((_RATE - 1 - len(padded)) % _RATE))
    padded.append(0x80)

    state = [0] * 25
    for block_start in range(0, len(padded), _RATE):
        block = padded[block_start:block_start + _RATE]
        for lane_index in range(_RATE // 8):
            start = lane_index * 8
            state[lane_index] ^= int.from_bytes(block[start:start + 8], "little")
        _keccak_f_1600_rounds_1_to_23(state)

    return b"".join(lane.to_bytes(8, "little") for lane in state)[:32]


_SEARCH_BATCH = 1 << 16   # 每批計算的 nonce 數量


def _rol_np(x, n: int):
    if n == 0:
        return x
    return (x << _np.uint64(n)) | (x >> _np.uint64(64 - n))


def _keccak_rounds_np(state: list) -> None:
    """與 _keccak_f_1600_rounds_1_to_23 相同的運算，但每個 lane 是一個 numpy 陣列（同時處理很多訊息）。"""
    for round_constant in _ROUND_CONSTANTS[1:]:
        c = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol_np(c[(x + 1) % 5], 1) for x in range(5)]
        for i in range(25):
            state[i] = state[i] ^ d[i % 5]
        b = [None] * 25
        for y in range(5):
            for x in range(5):
                idx = x + 5 * y
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rol_np(state[idx], _ROTATION[idx])
        for y in range(5):
            o = 5 * y
            b0, b1, b2, b3, b4 = b[o:o + 5]
            state[o] = b0 ^ (~b1 & b2)
            state[o + 1] = b1 ^ (~b2 & b3)
            state[o + 2] = b2 ^ (~b3 & b4)
            state[o + 3] = b3 ^ (~b4 & b0)
            state[o + 4] = b4 ^ (~b0 & b1)
        state[0] = state[0] ^ _np.uint64(round_constant)


def _search_numpy(prefix: bytes, expected: bytes, difficulty: int) -> int | None:
    """向量化搜尋：回傳最小的 answer，找不到回傳 None。

    每個 answer 的訊息 = prefix + str(answer)，同一位數的訊息長度相同，因此可以整批組成區塊。
    訊息長度必須小於一個 SHA3 區塊（136 bytes，扣掉 padding），本 challenge 的 prefix 約 45 bytes，成立。
    """
    if len(prefix) + 7 >= _RATE - 1:
        return None                      # 超出單一區塊，改用純 Python 版本
    targets = [_np.uint64(int.from_bytes(expected[i:i + 8], "little")) for i in range(0, 32, 8)]
    lo = 0
    while lo < difficulty:
        nd = len(str(lo))                # 同一位數的 answer 一起處理
        hi = min(10 ** nd, difficulty, lo + _SEARCH_BATCH)
        n = hi - lo
        digits = b"".join(str(a).encode("ascii") for a in range(lo, hi))
        block = _np.zeros((n, _RATE), dtype=_np.uint8)
        L = len(prefix) + nd
        block[:, :len(prefix)] = _np.frombuffer(prefix, dtype=_np.uint8)
        block[:, len(prefix):L] = _np.frombuffer(digits, dtype=_np.uint8).reshape(n, nd)
        block[:, L] ^= 0x06              # SHA3 domain-separation suffix
        block[:, _RATE - 1] ^= 0x80      # final padding bit
        lanes = block.view("<u8")        # (n, 17)，小端序，與 Python 版一致
        state = [lanes[:, i].copy() for i in range(lanes.shape[1])]
        state += [_np.zeros(n, dtype=_np.uint64) for _ in range(25 - len(state))]
        _keccak_rounds_np(state)
        match = (state[0] == targets[0]) & (state[1] == targets[1]) & \
                (state[2] == targets[2]) & (state[3] == targets[3])
        hits = _np.flatnonzero(match)
        if hits.size:
            return lo + int(hits[0])     # 批次內依序計算，第一個命中即為最小 answer
        lo = hi
    return None


def solve_challenge(challenge: dict[str, Any]) -> int:
    """Find the nonce matching a server-issued challenge."""
    algorithm = challenge.get("algorithm", "DeepSeekHashV1")
    if algorithm != "DeepSeekHashV1":
        raise PowError(f"不支援的 PoW 演算法：{algorithm}")

    try:
        expected = bytes.fromhex(str(challenge["challenge"]))
        salt = str(challenge["salt"])
        expire_at = int(challenge["expire_at"])
        difficulty = int(challenge["difficulty"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PowError("PoW challenge 欄位不完整或格式錯誤") from exc

    if difficulty <= 0:
        raise PowError("PoW difficulty 必須大於 0")

    prefix = f"{salt}_{expire_at}_".encode("utf-8")
    if _np is not None and len(expected) == 32:
        found = _search_numpy(prefix, expected, difficulty)
        if found is not None:
            return found
        raise PowError(f"在 {difficulty:,} 次嘗試內找不到有效 PoW 解答")

    for answer in range(difficulty):
        if deepseek_hash_v1(prefix + str(answer).encode("ascii")) == expected:
            return answer

    raise PowError(f"在 {difficulty:,} 次嘗試內找不到有效 PoW 解答")


def make_pow_header(challenge: dict[str, Any]) -> str:
    """Solve a challenge and return the Base64 header value."""
    answer = solve_challenge(challenge)
    payload = {
        "algorithm": challenge.get("algorithm", "DeepSeekHashV1"),
        "challenge": challenge["challenge"],
        "salt": challenge["salt"],
        "answer": answer,
        "signature": challenge["signature"],
        "target_path": challenge.get("target_path", "/api/v0/chat/completion"),
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(encoded).decode("ascii")