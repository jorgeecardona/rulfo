"""``PeerState`` replays runs of the link check model on the C core.

Each walk takes random actions of the model that are not the work of a side: time passes, a side
pauses or goes on, a side crashes, the connection is cut. After each one, both the model and the
two ``PeerState`` do all that is due: they read what arrived, send the PINGs and close what is
silent. After every step both agree on which side reported silence.

Not replayed:

- large frames, and two sides with different ping times (one model tick is one step of both);
- the order "close before reading": each side here reads what arrived before it looks at the
  time;
- a PING behind a large frame.
"""

from __future__ import annotations

import random

import pytest
from musil import Action

from link_check import Rules, World, link_check_model
from rulfo import Closed, Config, Event, PeerState

PING = 4  # ticks: a step is a quarter of the ping time, so a tick is one step
TICK = 25  # milliseconds
OWN = ("send_ping", "read_ping", "close_silent")
CHOSEN = ("tick", "stop", "resume", "crash", "cut")


class Run:
    """The two ``PeerState`` of one walk, and the bytes on the way."""

    def __init__(self, rules: Rules) -> None:
        self.now = 0
        self.cut = False
        self.running = [True, True]
        self.alive = [True, True]
        self.silent = [False, False]
        self.sides = [
            PeerState(Config(ping=PING * TICK / 1000, silence=rules.silence(i) * TICK / 1000))
            for i in range(2)
        ]
        self.wires = [bytearray(), bytearray()]  # wires[i]: from side i
        for side in self.sides:
            side.connected(0)
        first = [side.data_to_send() for side in self.sides]  # the prefaces
        for i, side in enumerate(self.sides):
            side.receive(first[1 - i], 0)
        second = [side.data_to_send() for side in self.sides]  # CLOCK, then the first PING
        for i, side in enumerate(self.sides):
            assert second[1 - i][4] == 0x04
            side.receive(second[1 - i][:32], 0)
            self.wires[1 - i] += second[1 - i][32:]
            assert side.ready
            assert side.checked

    def _send(self, i: int) -> bool:
        """Puts what side ``i`` wants sent on the wire. True when something was put."""
        data = self.sides[i].data_to_send()
        if self.cut:
            return False
        self.wires[i] += data
        return bool(data)

    def settle(self) -> None:
        """Each side that runs reads what arrived, then does what is due."""
        busy = True
        while busy:
            busy = False
            for i, side in enumerate(self.sides):
                if not (self.alive[i] and self.running[i]):
                    continue
                events: list[Event] = []
                if self.wires[1 - i]:
                    data, self.wires[1 - i] = bytes(self.wires[1 - i]), bytearray()
                    events += side.receive(data, self.now)
                    busy = True
                events += side.poll(self.now)
                sent = self._send(i)
                busy = busy or (sent and self.alive[1 - i] and self.running[1 - i])
                if events:
                    assert events == [Closed("RF_ERR_SILENT")]
                    self.silent[i] = True
                    self.alive[i] = False
                    if not self.cut:  # the other side is told that the connection ended
                        self.alive[1 - i] = False

    def apply(self, name: str) -> None:
        kind, _, number = name.partition("_")
        if kind == "tick":
            self.now += TICK
        elif kind == "cut":
            self.cut = True
            self.wires = [bytearray(), bytearray()]
        elif kind in ("stop", "resume"):
            self.running[int(number)] = kind == "resume"
        else:
            self.alive[int(number)] = False  # a crash


def _enabled(
    actions: list[Action[World]], world: World, names: tuple[str, ...]
) -> list[Action[World]]:
    return [a for a in actions if a.name.startswith(names) and a.enabled(world)]


def _walk(rules: Rules, seed: int, seen: set[str]) -> None:
    model = link_check_model(rules)
    chooser = random.Random(seed)  # noqa: S311
    run = Run(rules)
    actions = list(model.actions)
    world = model.init
    assert isinstance(world, World)
    for _ in range(120):
        while own := _enabled(actions, world, OWN):
            reads = [a for a in own if a.name.startswith("read")]
            world = (reads or own)[0].apply(world)
        run.settle()
        gone = [side.gone == "silent" for side in world.sides]
        assert run.silent == gone, f"seed {seed} at {run.now} ms: {world}"
        for i in range(2):
            if gone[i]:
                seen.add("after a cut" if world.cut else "other")
                if world.sides[1 - i].crashed:
                    seen.add("after a crash")
                if world.sides[1 - i].stopped_long:
                    seen.add("after a pause of the other")
            if world.sides[i].stopped_long and world.sides[i].active:
                seen.add("goes on after a pause")
        choices = _enabled(actions, world, CHOSEN)
        if not choices:
            return
        # Time passes far more often than anything else happens.
        weights = [
            30 if a.name == "tick" else 4 if a.name.startswith("resume") else 1 for a in choices
        ]
        action = chooser.choices(choices, weights)[0]
        world = action.apply(world)
        run.apply(action.name)


@pytest.mark.parametrize(
    "rules",
    [
        Rules(ping_a=PING, ping_b=PING, silence_a=8, silence_b=8, stops=3),
        Rules(ping_a=PING, ping_b=PING, silence_a=8, silence_b=20, stops=2),
    ],
    ids=["equal", "one-side-waits-longer"],
)
def test_peer_state_replays_the_link_check_model(rules: Rules) -> None:
    seen: set[str] = set()
    for seed in range(1500):
        _walk(rules, seed, seen)
    assert seen >= {
        "after a cut",
        "after a crash",
        "after a pause of the other",
        "goes on after a pause",
    }
