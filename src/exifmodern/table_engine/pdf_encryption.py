"""The encryption of protected PDF files, with a password if they need one.

Source: ../exiftool/lib/Image/ExifTool/PDF.pm, subs DecryptInit, GetHash and Crypt.
"""

from __future__ import annotations

lazy import hashlib
lazy import os
lazy import re

lazy from exifmodern.light_dataclasses import dataclass
lazy from exifmodern.table_engine.aes import decrypt, decrypt_padded, encrypt, encrypt_padded
lazy from exifmodern.table_engine.charsets import encoded_text

_PADDING = bytes.fromhex("28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a")
_AES_SALT = b"sAlT"
_NO_VECTOR = bytes(16)
_MAX_PASSWORD_BYTES = 127


def rc4(data: bytes, key: bytes) -> bytes:
    state, j = [*range(256)], 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) & 0xFF
        state[i], state[j] = state[j], state[i]
    result, x, y = bytearray(data), 0, 0
    for index, byte in enumerate(data):
        x = (x + 1) & 0xFF
        one = state[x]
        y = (y + one) & 0xFF
        state[x], state[y] = other, one = state[y], one
        result[index] = byte ^ state[(one + other) & 0xFF]
    return bytes(result)


@dataclass(slots=True)
class Cipher:
    """The key of a file, and what is encrypted with it."""

    key: bytes
    # "aesv2", "aesv3", or empty for RC4
    method: str
    encrypts_strings: bool
    encrypts_streams: bool
    encrypts_metadata: bool
    error: str = ""

    def decrypt(self, data: bytes, reference: str | None) -> bytes:
        """Decrypt data of an object. Without a ``reference`` it is not encrypted.

        The reference is ``none`` for data that is encrypted with the key of the file alone.
        """
        key = None if reference is None else self._key_for(reference)
        if key is None:
            return data
        if not self.method:
            return rc4(data, key)
        data, problem = decrypt_padded(data, key)
        self.error = problem or self.error
        return data

    def encrypt(self, data: bytes, reference: str) -> bytes:
        """Encrypt data for an object. With AES, the result is another one each time."""
        key = self._key_for(reference)
        if key is None:
            return data
        return encrypt_padded(data, key, os.urandom(16)) if self.method else rc4(data, key)

    def _key_for(self, reference: str) -> bytes | None:
        if self.method == "aesv3":
            return self.key
        key = self.key
        if reference != "none":
            match = re.match(r"(?:I\d+ )?(\d+) (\d+)", reference)
            if match is None:
                self.error = "Invalid object reference for encryption"
                return None
            number, generation = (int(part) & 0xFFFFFF for part in match.groups())
            key += number.to_bytes(3, "little") + (generation & 0xFFFF).to_bytes(2, "little")
        if self.method == "aesv2":
            key += _AES_SALT
        return hashlib.md5(key, usedforsecurity=False).digest()[: len(key)]


@dataclass(frozen=True, slots=True)
class Protection:
    """The entries of the Encrypt dictionary that the key depends on."""

    version: int
    revision: int
    owner: bytes
    user: bytes
    permissions: int
    bits: int
    document_id: bytes
    encrypts_metadata: bool
    owner_key: bytes = b""
    user_key: bytes = b""

    def find_key(self, password: str) -> bytes | None:
        """Return the key of the file, or ``None`` for a wrong password."""
        if self.version < 5:
            return self._short_key(encoded_text(password, "PDFDoc"))
        return self._long_key(password)

    def _short_key(self, password: str) -> bytes | None:
        plain = password.encode("utf-8", "surrogateescape")
        key = (plain + _PADDING)[:32] + self.owner
        key += (self.permissions & 0xFFFFFFFF).to_bytes(4, "little") + self.document_id
        repeats, size = 1, 5 if self.version == 1 else self.bits // 8
        if self.revision in {3, 4}:
            key += b"" if self.encrypts_metadata else b"\xff" * 4
            repeats = 51
        for _repeat in range(repeats):
            key = hashlib.md5(key, usedforsecurity=False).digest()[:size]
        if self.revision < 3:
            return key if rc4(_PADDING, key) == self.user else None
        digest = hashlib.md5(_PADDING + self.document_id, usedforsecurity=False).digest()
        for number in range(20):
            digest = rc4(digest, bytes(byte ^ number for byte in key))
        # the rest of the entry is arbitrary
        return key if digest == self.user[:16] else None

    def _long_key(self, password: str) -> bytes | None:
        plain = password.encode("utf-8", "surrogateescape")[:_MAX_PASSWORD_BYTES]
        for entry, vector, key in (
            (self.owner, self.user[:48], self.owner_key),
            (self.user, b"", self.user_key),
        ):
            if self._hash(plain, entry[32:40], vector) == entry[:32]:
                return decrypt(key, self._hash(plain, entry[40:48], vector), _NO_VECTOR)
        return None

    def _hash(self, password: bytes, salt: bytes, vector: bytes) -> bytes:
        """Source: sub GetHash."""
        block = hashlib.sha256(password + salt + vector).digest()
        if self.revision == 5:
            return block
        count = last = 0
        while count < 64 or count < last + 32:
            data = encrypt((password + block + vector) * 64, block[:16], block[16:32])
            kind = ("sha256", "sha384", "sha512")[sum(data[:16]) % 3]
            block = hashlib.new(kind, data).digest()
            count, last = count + 1, data[-1]
        return block[:32]
