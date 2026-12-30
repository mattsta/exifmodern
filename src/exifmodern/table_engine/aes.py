"""AES in CBC mode, for protected PDF files.

This is not hardened against timing attacks, so it is for files only.
Source: FIPS 197, and ../exiftool/lib/Image/ExifTool/AES.pm for the padding.
"""

from __future__ import annotations

lazy import struct
lazy from functools import cache

_BLOCK = 16
_KEY_SIZES = frozenset({16, 24, 32})

type _Tables = tuple[list[int], list[int], list[int], list[int]]


def _double(number: int) -> int:
    return (number << 1) ^ (0x11B if number & 0x80 else 0)


@cache
def _boxes() -> tuple[bytes, bytes]:
    """Return the substitutions of bytes for encryption and for decryption."""
    power, inverse = [1], [0] * 256
    for _exponent in range(254):
        power.append(power[-1] ^ _double(power[-1]))
    for exponent, number in enumerate(power):
        inverse[number] = power[-exponent % 255]
    forward, backward = bytearray(256), bytearray(256)
    for number in range(256):
        bits = inverse[number] * 0x101
        mixed = bits ^ bits >> 4 ^ bits >> 5 ^ bits >> 6 ^ bits >> 7
        forward[number] = mixed & 0xFF ^ 0x63
        backward[forward[number]] = number
    return bytes(forward), bytes(backward)


def _rotated(table: list[int]) -> _Tables:
    def turn(size: int) -> list[int]:
        return [word >> size | word << (32 - size) & 0xFFFFFFFF for word in table]

    return table, turn(8), turn(16), turn(24)


@cache
def _encryption_tables() -> _Tables:
    table = []
    for box in _boxes()[0]:
        twice = _double(box)
        table.append(twice << 24 | box << 16 | box << 8 | twice ^ box)
    return _rotated(table)


@cache
def _decryption_tables() -> _Tables:
    table = []
    for box in _boxes()[1]:
        twice = _double(box)
        four = _double(twice)
        eight = _double(four)
        nine = eight ^ box
        table.append((eight ^ four ^ twice) << 24 | nine << 16 | (nine ^ four) << 8 | nine ^ twice)
    return _rotated(table)


def _round_keys(key: bytes) -> list[int]:
    box, size = _boxes()[0], len(key) // 4
    words, constant = [*struct.unpack(f">{size}I", key)], 1
    for index in range(size, 4 * (size + 7)):
        word = words[-1]
        if index % size == 0:
            word = (word << 8 | word >> 24) & 0xFFFFFFFF
        if index % size == 0 or (size > 6 and index % size == 4):
            word = int.from_bytes(bytes(box[byte] for byte in word.to_bytes(4)))
        if index % size == 0:
            word ^= constant << 24
            constant = _double(constant)
        words.append(words[index - size] ^ word)
    return words


def encrypt(data: bytes, key: bytes, vector: bytes) -> bytes:
    """Encrypt whole blocks. The result does not start with ``vector``."""
    keys, box = _round_keys(key), _boxes()[0]
    first, second, third, fourth = _encryption_tables()
    rounds = range(4, len(keys) - 4, 4)
    last = keys[-4:]
    a, b, c, d = struct.unpack(">4I", vector)
    result = []
    for words in struct.iter_unpack(">4I", data):
        a, b, c, d = (
            word ^ before ^ part
            for word, before, part in zip(words, (a, b, c, d), keys, strict=False)
        )
        for at in rounds:
            a, b, c, d = (
                first[a >> 24] ^ second[b >> 16 & 255] ^ third[c >> 8 & 255] ^ fourth[d & 255]
                ^ keys[at],
                first[b >> 24] ^ second[c >> 16 & 255] ^ third[d >> 8 & 255] ^ fourth[a & 255]
                ^ keys[at + 1],
                first[c >> 24] ^ second[d >> 16 & 255] ^ third[a >> 8 & 255] ^ fourth[b & 255]
                ^ keys[at + 2],
                first[d >> 24] ^ second[a >> 16 & 255] ^ third[b >> 8 & 255] ^ fourth[c & 255]
                ^ keys[at + 3],
            )  # fmt: skip
        a, b, c, d = (
            (box[w >> 24] << 24 | box[x >> 16 & 255] << 16 | box[y >> 8 & 255] << 8 | box[z & 255])
            ^ part
            for w, x, y, z, part in zip(
                (a, b, c, d), (b, c, d, a), (c, d, a, b), (d, a, b, c), last, strict=True
            )
        )
        result.append(struct.pack(">4I", a, b, c, d))
    return b"".join(result)


def decrypt(data: bytes, key: bytes, vector: bytes) -> bytes:
    """Decrypt whole blocks, and leave the padding."""
    keys, box = _round_keys(key), _boxes()[1]
    first, second, third, fourth = _decryption_tables()
    forward = _boxes()[0]
    # the inverse cipher uses the same keys, with their columns mixed the other way
    mixed = [
        first[forward[word >> 24]]
        ^ second[forward[word >> 16 & 255]]
        ^ third[forward[word >> 8 & 255]]
        ^ fourth[forward[word & 255]]
        for word in keys
    ]
    rounds = range(len(keys) - 8, 0, -4)
    before = struct.unpack(">4I", vector)
    result = []
    for words in struct.iter_unpack(">4I", data):
        a, b, c, d = (word ^ part for word, part in zip(words, keys[-4:], strict=True))
        for at in rounds:
            a, b, c, d = (
                first[a >> 24] ^ second[d >> 16 & 255] ^ third[c >> 8 & 255] ^ fourth[b & 255]
                ^ mixed[at],
                first[b >> 24] ^ second[a >> 16 & 255] ^ third[d >> 8 & 255] ^ fourth[c & 255]
                ^ mixed[at + 1],
                first[c >> 24] ^ second[b >> 16 & 255] ^ third[a >> 8 & 255] ^ fourth[d & 255]
                ^ mixed[at + 2],
                first[d >> 24] ^ second[c >> 16 & 255] ^ third[b >> 8 & 255] ^ fourth[a & 255]
                ^ mixed[at + 3],
            )  # fmt: skip
        plain = (
            (box[w >> 24] << 24 | box[x >> 16 & 255] << 16 | box[y >> 8 & 255] << 8 | box[z & 255])
            ^ part
            ^ previous
            for w, x, y, z, part, previous in zip(
                *((a, b, c, d), (d, a, b, c), (c, d, a, b), (b, c, d, a)),
                *(keys[:4], before),
                strict=True,
            )
        )
        result.append(struct.pack(">4I", *plain))
        before = words
    return b"".join(result)


def decrypt_padded(data: bytes, key: bytes) -> tuple[bytes, str]:
    """Decrypt data that starts with its vector, and remove the padding.

    The second value returned is ExifTool's message for data that cannot be decrypted, or
    empty. Source: AES.pm, sub Crypt.
    """
    if len(key) not in _KEY_SIZES:
        return data, f"Invalid AES key length ({len(key)})"
    if len(data) % _BLOCK:
        return data, "Invalid AES ciphertext length"
    if len(data) < 2 * _BLOCK:
        return b"", ""
    plain = decrypt(data[_BLOCK:], key, data[:_BLOCK])
    if plain[-1] > _BLOCK:
        return plain, "AES decryption error (invalid pad byte)"
    return plain[: len(plain) - plain[-1]], ""


def encrypt_padded(data: bytes, key: bytes, vector: bytes) -> bytes:
    """Encrypt data of any length. The result starts with ``vector``."""
    missing = _BLOCK - len(data) % _BLOCK
    return vector + encrypt(data + bytes([missing]) * missing, key, vector)
