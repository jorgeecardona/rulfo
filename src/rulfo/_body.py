"""``Body``: a request body that goes in chunks."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from rulfo._types import RulfoError


class BodyChanged(RulfoError):  # noqa: N818
    """The file of a ``Body`` changed while the body was sent, or cannot be read.

    A receiver that restarted asks for the body from its first byte, so a file that changed
    cannot be sent on.
    """


@dataclass(frozen=True, slots=True, eq=False)
class Body:
    """A request body that goes in chunks, so other messages go between them.

    Pass it as the ``body`` of ``Peer.request`` or ``Server.request``. The call needs
    ``Config.max_bodies`` above 0 on both sides. A ``bytes`` body is always sent in one frame.

    One ``Body`` is one body: it has a tag, and a receiver that holds the first bytes of it goes on
    from there after a reconnect. Make a new ``Body`` for another body.

    Make one with ``Body.of`` or ``Body.file``. The bytes must not change until the request ends.
    """

    size: int
    """The length of the body, 1 or more."""
    tag: int
    """A number that names this body: 8 bytes, chosen when the object is made."""
    _data: bytes | memoryview | None
    _path: str | None
    _stamp: tuple[int, int] | None

    @classmethod
    def of(cls, data: bytes | memoryview) -> Body:
        """A body of bytes that are in memory.

        Raises:
            ValueError: ``data`` is empty, or a memoryview that is writable, has more than one
                dimension or is not made of bytes.
        """
        if isinstance(data, memoryview) and (
            not data.readonly or data.ndim != 1 or data.format != "B" or not data.c_contiguous
        ):
            msg = "a memoryview body is read-only, one-dimensional, contiguous and of bytes"
            raise ValueError(msg)
        if len(data) == 0:
            msg = "a body in chunks has at least one byte"
            raise ValueError(msg)
        return cls(len(data), _new_tag(), data, None, None)

    @classmethod
    def file(cls, path: str | os.PathLike[str]) -> Body:
        """A body that is read from a file, one chunk at a time.

        The file is not kept open. If its size or its modification time changes before the request
        ends, the request fails with ``BodyChanged``.

        Raises:
            ValueError: The file is empty.
            OSError: The file cannot be read.
        """
        name = os.fspath(path)
        info = Path(name).stat()
        if info.st_size == 0:
            msg = "a body in chunks has at least one byte"
            raise ValueError(msg)
        return cls(info.st_size, _new_tag(), None, name, (info.st_size, info.st_mtime_ns))

    def read(self, offset: int, length: int) -> bytes:
        """The ``length`` bytes that start at ``offset``.

        Raises:
            BodyChanged: The file changed, or has fewer bytes.
        """
        if self._data is not None:
            return bytes(self._data[offset : offset + length])
        path = self._path
        if path is None:  # a Body is made with a source: this cannot happen
            raise AssertionError
        try:
            info = Path(path).stat()
            if (info.st_size, info.st_mtime_ns) != self._stamp:
                msg = f"the file changed: {path}"
                raise BodyChanged(msg)
            descriptor = os.open(path, os.O_RDONLY)
            try:
                data = os.pread(descriptor, length, offset)
            finally:
                os.close(descriptor)
        except OSError as error:
            msg = f"the file cannot be read: {path}"
            raise BodyChanged(msg) from error
        if len(data) != length:
            msg = f"the file changed: {path}"
            raise BodyChanged(msg)
        return data


def _new_tag() -> int:
    return int.from_bytes(os.urandom(8), "little")
