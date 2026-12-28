# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jizai Inc.
"""Resolve an ALSA device string from a device-name hint.

The two shell-out audio paths in this package -- :class:`~palmimo_sdk.io.speaker.Speaker`
(``aplay``) and :class:`~palmimo_sdk.io.microphone.Microphone` (``arecord``) -- address a
device by an ALSA string, not by the PortAudio index
:mod:`~palmimo_sdk.io.mic_stream` resolves. Both need the same thing from a
hint, so it lives here rather than twice.

:func:`resolve_alsa_device` is exported from :mod:`palmimo_sdk` because the
same need arises outside this package: an application that spawns its own
``aplay`` -- the realtime voice runtime plays the model's own audio that way
rather than synthesizing through :class:`~palmimo_sdk.io.speaker.Speaker` --
faces the identical renumbering problem and must not have to reimplement the
lookup or reach into a private module for it.

**Why a hint rather than a fixed device.** ALSA numbers cards in registration
order, so a USB audio device's index depends on whether it was attached before
the kernel enumerated it -- attach the same array after boot and it lands
behind the built-in outputs instead of ahead of them. An index baked into a
default is therefore a property of one machine's boot, not of the hardware.
The card *id* (``ArrayUAC10``) does not move, so this resolves to
``plughw:CARD=<id>,DEV=<n>`` and the caller keeps working across a renumber.

``None`` means "say nothing and let ALSA pick", which is the behaviour of a
command with no ``-D``.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable
from typing import Literal


#: One entry of ``aplay -l`` / ``arecord -l``, e.g.
#: ``card 0: ArrayUAC10 [ReSpeaker 4 Mic Array (UAC1.0)], device 0: USB Audio [USB Audio]``
_CARD_LINE = re.compile(r"^card (?P<index>\d+): (?P<id>\S+) \[(?P<name>[^]]*)\], device (?P<device>\d+):")

_LIST_TIMEOUT_S = 5.0

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class CardLookupError(RuntimeError):
    """No card could be named for a hint; the message says why."""


def run_alsa_tool(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run an ALSA command-line tool and capture its output for parsing.

    ``LC_ALL=C`` because ``aplay -l`` / ``arecord -l`` translate their listing.
    Undecodable bytes are replaced because a card's name comes from the device
    and is not always valid UTF-8.
    """
    return subprocess.run(
        argv,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "LC_ALL": "C"},
        timeout=_LIST_TIMEOUT_S,
        check=False,
    )


def find_card(hint: str, *, kind: Literal["playback", "capture"], run: Runner = run_alsa_tool) -> tuple[str, str]:
    """Return ``(card id, device number)`` of the first card matching *hint*.

    Raises:
        CardLookupError: The listing could not be read, or no card matches.
    """
    argv = ["aplay", "-l"] if kind == "playback" else ["arecord", "-l"]
    try:
        result = run(argv)
    except FileNotFoundError as exc:
        raise CardLookupError(f"{argv[0]} not found") from exc
    except Exception as exc:  # timeout, OSError
        raise CardLookupError(f"{argv[0]} failed ({exc})") from exc
    if result.returncode != 0:
        raise CardLookupError(f"{argv[0]} exited {result.returncode}")
    hint_low = hint.lower()
    for line in (result.stdout or "").splitlines():
        match = _CARD_LINE.match(line.strip())
        if match is None:
            continue
        if hint_low in match.group("id").lower() or hint_low in match.group("name").lower():
            return match.group("id"), match.group("device")
    raise CardLookupError(f"no {kind} device matches hint {hint!r}")


def resolve_alsa_device(
    hint: str | None,
    *,
    kind: Literal["playback", "capture"],
    run: Runner = run_alsa_tool,
    log: logging.Logger | None = None,
) -> str | None:
    """Return the ALSA device string for the card matching *hint*.

    Args:
        hint: Case-insensitive substring, matched against both the card id and
            its long name (``ReSpeaker`` matches ``ArrayUAC10 [ReSpeaker 4 Mic
            Array (UAC1.0)]`` on either). Falsy means "no preference".
        kind: Which device list to read -- ``aplay -l`` for playback,
            ``arecord -l`` for capture. A card can offer one and not the other,
            so the lists are not interchangeable.
        run: Seam for the subprocess call, so the parsing is testable without
            an audio device.
        log: Logger for the warnings this emits; the module logger by default.

    Returns:
        ``plughw:CARD=<id>,DEV=<n>`` for the first matching card, or ``None``
        when there is no hint, no match, or the listing could not be read.
        ``None`` is not a failure: it means the caller should issue its command
        without a device and let ALSA's own default apply.
    """
    logger = log if log is not None else logging.getLogger(__name__)
    if not hint:
        return None
    try:
        card_id, device_number = find_card(hint, kind=kind, run=run)
    except CardLookupError as exc:  # a listing we cannot read is not fatal
        logger.warning("%s; using the ALSA default %s device", exc, kind)
        return None
    device = f"plughw:CARD={card_id},DEV={device_number}"
    logger.info("Selected %s device %s for hint %r", kind, device, hint)
    return device
