"""``Store``: the values of one holder, for ``latest``."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from rulfo._types import Value

_MIB = 1024 * 1024
_MAX_KEY = 0xFFFF
_MAX_VERSION = 2**64 - 1

Listener = Callable[[str], None]
"""Called with the key after each change of it."""


@dataclass(frozen=True, slots=True)
class _Entry:
    body: bytes
    version: int
    size: int  # the bytes counted for the key: its own and those of the body


def key_size(key: str) -> int:
    """The bytes of ``key``. Raises ``ValueError`` for a key that is not 1 to 65 535 bytes."""
    size = len(key.encode())  # a str that is not UTF-8 raises a ValueError here
    if not 0 < size <= _MAX_KEY:
        msg = f"a key is 1 to {_MAX_KEY} bytes, not {size}"
        raise ValueError(msg)
    return size


class Values(Protocol):
    """What a ``PeerState`` reads for the watches of the other party. A ``Store`` is one."""

    @property
    def max_value(self) -> int:
        """Largest value that ``get`` can give."""
        ...

    def get(self, key: str) -> Value:
        """What there is for ``key`` now."""
        ...

    def subscribe(self, key: str, listener: Listener) -> None:
        """Calls ``listener(key)`` after each change of ``key``."""
        ...

    def unsubscribe(self, key: str, listener: Listener) -> None:
        """Stops the calls of ``listener`` for ``key``."""
        ...


@dataclass(frozen=True, slots=True)
class NameStores:
    """The values that a ``Server`` holds for each name, and their limits.

    With ``Server(name_stores=NameStores())`` each name has a store of its own. A watch reads
    only the store of the name of its connection. ``Server.put(key, body, name=...)`` sets a
    value for one name.

    The stores by name hold at most ``max_names`` times ``max_bytes``: 1 GiB with the defaults.
    The ``Server`` uses more than that: see "Memory for each client" in the Server page.

    Args:
        max_names: Names that can have a value at one time, connected or not.
        max_keys: Keys of one name that can have a value at one time.
        max_bytes: Bytes of all keys and values of one name together.
        max_value: Largest value. Not above ``Config.max_length`` of the ``Server``, and not
            above the ``Config.max_value`` of a watcher.
        shared_keys: Keys that every name reads from the one shared store of the ``Server``.
            ``Server.put`` sets them without ``name``. The ``presence_key`` is one of them
            without being listed. Every other key is by name. The split never changes.
            Pass a set, a list or a tuple of keys. One key alone is ``{"motd"}``.

    Raises:
        ValueError: A negative limit, or a shared key that is not 1 to 65 535 bytes of UTF-8.
        TypeError: ``shared_keys`` is one ``str`` or ``bytes``, or a key in it is not a ``str``.
    """

    max_names: int = 1024
    max_keys: int = 16
    max_bytes: int = _MIB
    max_value: int = _MIB
    shared_keys: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if min(self.max_names, self.max_keys, self.max_bytes, self.max_value) < 0:
            msg = "a limit of the name stores cannot be negative"
            raise ValueError(msg)
        given: Iterable[object] = self.shared_keys
        if isinstance(given, str | bytes):
            # frozenset("motd") is the four keys m, o, t and d.
            msg = f"shared_keys is a set of keys, not one {type(given).__name__}: {given!r}"
            raise TypeError(msg)
        keys: frozenset[object] = frozenset(given)
        for key in keys:
            if not isinstance(key, str):
                msg = f"a shared key is a str, not {type(key).__name__}: {key!r}"
                raise TypeError(msg)
            key_size(key)
        object.__setattr__(self, "shared_keys", keys)

    def store(self) -> Store:
        """A new, empty store with the limits of one name."""
        return Store(max_keys=self.max_keys, max_bytes=self.max_bytes, max_value=self.max_value)


class NameView:
    """What the watches of one name read: its own store, or the shared one for a shared key.

    Which store a key is read from depends only on the key, and never changes (rule 15 of
    ``latest``). So a watch never moves between two stores, whose versions do not compare.
    """

    def __init__(self, own: Store, shared: Store | None, shared_keys: frozenset[str]) -> None:
        self._own = own
        self._shared = shared
        self._shared_keys = shared_keys

    @property
    def max_value(self) -> int:
        """Largest value of the two stores."""
        shared = 0 if self._shared is None else self._shared.max_value
        return max(self._own.max_value, shared)

    def get(self, key: str) -> Value:
        """What the store of ``key`` has for it now."""
        return self._of(key).get(key)

    def subscribe(self, key: str, listener: Listener) -> None:
        """Calls ``listener(key)`` after each change of ``key`` in its store."""
        self._of(key).subscribe(key, listener)

    def unsubscribe(self, key: str, listener: Listener) -> None:
        """Stops the calls of ``listener`` for ``key``."""
        self._of(key).unsubscribe(key, listener)

    def _of(self, key: str) -> Store:
        if self._shared is not None and key in self._shared_keys:
            return self._shared
        return self._own


class Store:
    """The values of one holder: for each key at most one, with a version.

    Every change gets a version that is higher than every version before it, for any key
    (rule 2 of ``latest`` in the operations page). A removed key keeps nothing: memory is the
    keys that have a value, and their values.

    ``put`` and ``remove`` never wait. They tell the listeners of the key, and return. A call
    that raises changes nothing. Use a store from one thread.

    Args:
        max_keys: Keys that can have a value at one time.
        max_bytes: Bytes of all keys and values together.
        max_value: Largest value. Not above the ``max_length`` of a ``PeerState`` that uses
            the store, and not above the ``Config.max_value`` of a watcher.
    """

    def __init__(
        self, *, max_keys: int = 1024, max_bytes: int = 64 * _MIB, max_value: int = _MIB
    ) -> None:
        if min(max_keys, max_bytes, max_value) < 0:
            msg = "a limit of a store cannot be negative"
            raise ValueError(msg)
        self._max_keys = max_keys
        self._max_bytes = max_bytes
        self._max_value = max_value
        self._entries: dict[str, _Entry] = {}
        self._bytes = 0
        self._top = 0
        # For each key, its listeners in the order they came. A dict is a set that keeps order.
        self._listeners: dict[str, dict[Listener, None]] = {}

    @property
    def max_keys(self) -> int:
        """Keys that can have a value at one time."""
        return self._max_keys

    @property
    def max_bytes(self) -> int:
        """Bytes of all keys and values together."""
        return self._max_bytes

    @property
    def max_value(self) -> int:
        """Largest value."""
        return self._max_value

    @property
    def version(self) -> int:
        """The highest version this store gave. 0 before the first change."""
        return self._top

    @property
    def stored_bytes(self) -> int:
        """Bytes of the keys that have a value, and of their values."""
        return self._bytes

    def __len__(self) -> int:
        """Keys that have a value."""
        return len(self._entries)

    def keys(self) -> tuple[str, ...]:
        """The keys that have a value now, in the order of their first ``put``."""
        return tuple(self._entries)

    def get(self, key: str) -> Value:
        """What the store has for ``key`` now.

        A key with no value gives a ``Value`` whose ``body`` is None and whose version is the
        highest one the store gave: for a key that was removed, and for one that never had a
        value (rule 12).
        """
        entry = self._entries.get(key)
        if entry is None:
            return Value(key, None, self._top)
        return Value(key, entry.body, entry.version)

    def put(self, key: str, body: bytes, *, version: int | None = None) -> int:
        """Sets the value of ``key`` and returns its version.

        Args:
            key: 1 to 65 535 bytes of UTF-8.
            body: The value. It is copied.
            version: The version of this change. It must be higher than ``Store.version``,
                the highest of any key. Without it the store takes the next number.

        Raises:
            ValueError: A bad key, a value above ``max_value``, a new key above ``max_keys``,
                more than ``max_bytes`` in all, or a version that is not higher.
        """
        size_of_key = key_size(key)
        kept = bytes(memoryview(body))
        if len(kept) > self.max_value:
            msg = f"a value of {len(kept)} bytes is above max_value ({self.max_value})"
            raise ValueError(msg)
        old = self._entries.get(key)
        if old is None and len(self._entries) >= self.max_keys:
            msg = f"the store has max_keys ({self.max_keys}) keys"
            raise ValueError(msg)
        size = size_of_key + len(kept)
        total = self._bytes - (old.size if old is not None else 0) + size
        if total > self.max_bytes:
            msg = f"the store would have {total} bytes, above max_bytes ({self.max_bytes})"
            raise ValueError(msg)
        new = self._next(version)
        self._entries[key] = _Entry(kept, new, size)
        self._bytes = total
        self._top = new
        self._tell(key)
        return new

    def remove(self, key: str, *, version: int | None = None) -> int:
        """Removes the value of ``key``. Returns the new version, which watchers get.

        For a key with no value it changes nothing and returns ``Store.version``: no new
        version, and no watcher is told. A ``version`` passed for it is checked and not used.

        Raises:
            ValueError: A bad key, or a version that is not higher than ``Store.version``.
        """
        key_size(key)
        new = self._next(version)
        old = self._entries.pop(key, None)
        if old is None:
            return self._top
        self._bytes -= old.size
        self._top = new
        self._tell(key)
        return new

    def subscribe(self, key: str, listener: Listener) -> None:
        """Calls ``listener(key)`` after each change of ``key``, until ``unsubscribe``.

        The store keeps the listener, and what it refers to, until then. The listener must
        not raise and must not change the store.
        """
        self._listeners.setdefault(key, {})[listener] = None

    def unsubscribe(self, key: str, listener: Listener) -> None:
        """Stops the calls of ``listener`` for ``key``. Does nothing when it is not kept."""
        listeners = self._listeners.get(key)
        if listeners is None:
            return
        listeners.pop(listener, None)
        if not listeners:
            del self._listeners[key]

    def _next(self, version: int | None) -> int:
        new = self._top + 1 if version is None else version
        if not self._top < new <= _MAX_VERSION:
            msg = f"version {new} is not above {self._top}, or is above {_MAX_VERSION}"
            raise ValueError(msg)
        return new

    def _tell(self, key: str) -> None:
        # A copy: a listener can leave while the others are told.
        for listener in tuple(self._listeners.get(key, ())):
            listener(key)
