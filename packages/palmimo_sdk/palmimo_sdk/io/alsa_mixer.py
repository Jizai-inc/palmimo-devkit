# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jizai Inc.
"""Set and read an audio card's hardware volume, addressed by device-name hint.

The hint is the one :class:`~palmimo_sdk.io.speaker.Speaker`,
:class:`~palmimo_sdk.io.microphone.Microphone` and
:func:`~palmimo_sdk.io.alsa_devices.resolve_alsa_device` take. Controls are
chosen from the capabilities the card reports, never from product or control
names, so any card ALSA exposes a volume for works.

Nothing in the SDK calls this on its own: opening a speaker or a microphone
leaves the mixer as it was, so a level set by hand survives.
"""

from __future__ import annotations

import platform
import re
import subprocess
from dataclasses import dataclass
from typing import Literal

from .alsa_devices import CardLookupError, find_card, run_alsa_tool


_CONTROL_LINE = re.compile(r"^Simple mixer control '(?P<name>.*)',(?P<index>\d+)$")

#: One channel's level, e.g. ``Front Left: Playback 44 [30%] [-20.00dB] [on]``.
#: A control with both directions reports them on the same line.
_LEVEL = {
    "playback": re.compile(r"\bPlayback -?\d+ \[(\d+)%\]"),
    "capture": re.compile(r"\bCapture -?\d+ \[(\d+)%\]"),
}


class MixerError(RuntimeError):
    """A card's hardware volume could not be found, read or set."""


@dataclass(frozen=True)
class AlsaMixer:
    """The volume controls of one card in one direction, from :func:`find_mixer`.

    Attributes:
        card: ALSA card id, which does not move when cards are renumbered.
        kind: ``"playback"`` or ``"capture"``.
        controls: The controls :meth:`set_percent` sets, as ``'<name>',<index>``.
    """

    card: str
    kind: Literal["playback", "capture"]
    controls: tuple[str, ...]

    def get_percent(self) -> int:
        """Return the level the card reports now, from 0 to 100.

        When controls or channels differ this is the lowest, since the
        quietest one limits what is heard.

        Raises:
            MixerError: The level could not be read.
        """
        levels = [
            int(level)
            for control in self.controls
            for level in _LEVEL[self.kind].findall(_amixer(self.card, "sget", control))
        ]
        if not levels:
            raise MixerError(f"card {self.card} reported no {self.kind} level")
        return min(levels)

    def set_percent(self, percent: int) -> None:
        """Set every control in :attr:`controls` to *percent* of its raw range.

        The card rounds to its own steps, so :meth:`get_percent` can differ
        slightly afterwards. Mute switches are left alone: a muted control
        stays muted.

        Raises:
            ValueError: *percent* is outside 0 to 100.
            MixerError: A control could not be set. Controls before it in
                :attr:`controls` have already changed.
        """
        if not 0 <= percent <= 100:
            raise ValueError(f"percent must be within 0 to 100; got {percent!r}")
        for control in self.controls:
            _amixer(self.card, "sset", control, self.kind, f"{percent}%")


def find_mixer(hint: str | None, *, kind: Literal["playback", "capture"]) -> AlsaMixer:
    """Find the hardware volume of the card matching *hint*, without changing it.

    The card is looked up on every call, so call again after a replug.

    Args:
        hint: Matched as in :func:`~palmimo_sdk.io.alsa_devices.resolve_alsa_device`,
            except that it is required: ALSA's default device does not name a card.
        kind: ``"playback"`` for a speaker, ``"capture"`` for a microphone.

    Raises:
        MixerError: There is no hint, no card matches, the card has no volume
            control for *kind*, ``amixer`` is missing or failed, or the
            platform is not Linux.
    """
    if platform.system() != "Linux":
        raise MixerError("hardware volume needs ALSA, which is only available on Linux")
    if not hint:
        raise MixerError("a device-name hint is required to choose a card")
    try:
        card, _ = find_card(hint, kind=kind)
    except CardLookupError as exc:
        raise MixerError(str(exc)) from exc
    controls = _volume_controls(_amixer(card, "scontents"), kind)
    if not controls:
        raise MixerError(f"card {card} has no {kind} volume control")
    return AlsaMixer(card=card, kind=kind, controls=controls)


def supports_volume(hint: str | None, *, kind: Literal["playback", "capture"]) -> bool:
    """Whether :func:`find_mixer` succeeds, for a caller that only needs to know."""
    try:
        find_mixer(hint, kind=kind)
    except MixerError:
        return False
    return True


def _amixer(card: str, *args: str) -> str:
    command = f"amixer {' '.join(args)} on card {card}"
    try:
        result = run_alsa_tool(["amixer", "-c", card, *args])
    except FileNotFoundError as exc:
        raise MixerError("amixer not found") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise MixerError(f"{command} failed ({exc})") from exc
    if result.returncode != 0:
        raise MixerError(f"{command} exited {result.returncode}: {result.stderr.strip()[-300:]}")
    return result.stdout


def _volume_controls(scontents: str, kind: Literal["playback", "capture"]) -> tuple[str, ...]:
    controls: list[str] = []
    current: str | None = None
    for line in scontents.splitlines():
        stripped = line.strip()
        if match := _CONTROL_LINE.match(stripped):
            # Quoted, so that amixer accepts a name containing a comma.
            current = f"'{match['name']}',{match['index']}"
        elif current is not None and stripped.startswith("Capabilities:"):
            if _has_volume(stripped.split()[1:], kind):
                controls.append(current)
            current = None
    return tuple(controls)


def _has_volume(capabilities: list[str], kind: Literal["playback", "capture"]) -> bool:
    if kind == "capture":
        return any(cap.startswith("cvolume") for cap in capabilities)
    # A control that also captures is, on USB devices, the microphone's monitor
    # path into the speaker; raising it can make the speaker howl.
    return any(cap.startswith("pvolume") for cap in capabilities) and not any(
        cap.startswith(("cvolume", "cswitch")) for cap in capabilities
    )
