"""Hardware volume by device-name hint, against a faked ``amixer`` / ``aplay`` / ``arecord``."""

from __future__ import annotations

import platform
import subprocess
import sys
from collections.abc import Callable
from typing import Any, Literal

import pytest

from palmimo_sdk import MicStream, MixerError, Speaker, TtsEngine, find_mixer, supports_volume
from palmimo_sdk.io import alsa_devices


CARDS = """\
card 0: Mic [USB PnP Audio Device], device 0: USB Audio [USB Audio]
card 2: Composite [USB Composite Device], device 0: USB Audio [USB Audio]
card 3: Codec [Two Output Codec], device 0: Analog [Analog]
card 4: vc4hdmi0 [vc4-hdmi-0], device 0: MAI PCM i2s-hifi-0 [MAI PCM i2s-hifi-0]
"""

CAPTURE_ONLY = """\
Simple mixer control 'Mic',0
  Capabilities: cvolume cvolume-joined cswitch cswitch-joined
  Capture channels: Mono
  Limits: Capture 0 - 496
  Mono: Capture 248 [50%] [15.50dB] [on]
"""

BOTH_DIRECTIONS = """\
Simple mixer control 'PCM',0
  Capabilities: pvolume pswitch pswitch-joined
  Playback channels: Front Left - Front Right
  Limits: Playback 0 - 147
  Mono:
  Front Left: Playback 44 [30%] [-20.00dB] [on]
  Front Right: Playback 59 [40%] [-17.00dB] [on]
Simple mixer control 'Mic',0
  Capabilities: pvolume pvolume-joined cvolume cvolume-joined pswitch pswitch-joined cswitch cswitch-joined
  Playback channels: Mono
  Capture channels: Mono
  Limits: Playback 0 - 31 Capture 0 - 35
  Mono: Playback 3 [10%] [-28.00dB] [off] Capture 25 [71%] [13.00dB] [on]
"""

SEVERAL_CONTROLS = """\
Simple mixer control 'Line, Out',0
  Capabilities: pvolume
  Limits: Playback 0 - 100
  Mono: Playback 60 [60%] [-9.00dB]
Simple mixer control 'Line, Out',1
  Capabilities: pvolume
  Limits: Playback 0 - 100
  Mono: Playback 45 [45%] [-12.00dB]
Simple mixer control 'Source',0
  Capabilities: enum
  Items: 'A' 'B'
  Item0: 'A'
"""


class FakeAlsa:
    """Answers the ALSA tools from listings and records every ``sset``."""

    def __init__(self) -> None:
        self.cards = {"Mic": CAPTURE_ONLY, "Composite": BOTH_DIRECTIONS, "Codec": SEVERAL_CONTROLS, "vc4hdmi0": ""}
        self.calls: list[list[str]] = []
        self.amixer_error: Exception | None = None
        self.amixer_returncode = 0

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv in (["aplay", "-l"], ["arecord", "-l"]):
            return subprocess.CompletedProcess(argv, 0, CARDS, "")
        assert argv[:2] == ["amixer", "-c"], f"unexpected command: {argv}"
        if self.amixer_error is not None:
            raise self.amixer_error
        listing = self.cards[argv[2]]
        if argv[3] == "sget":
            header = f"Simple mixer control {argv[4]}\n"
            listing = listing.split(header)[1].split("Simple mixer control")[0]
        return subprocess.CompletedProcess(argv, self.amixer_returncode, listing, "")

    @property
    def writes(self) -> list[list[str]]:
        return [call[2:] for call in self.calls if "sset" in call]


@pytest.fixture
def alsa(monkeypatch: pytest.MonkeyPatch) -> FakeAlsa:
    fake = FakeAlsa()
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(alsa_devices.subprocess, "run", fake)
    return fake


@pytest.mark.parametrize(
    ("hint", "kind", "controls"),
    [
        ("USB PnP", "capture", ("'Mic',0",)),
        ("USB Composite", "capture", ("'Mic',0",)),
        ("USB Composite", "playback", ("'PCM',0",)),
        ("Two Output", "playback", ("'Line, Out',0", "'Line, Out',1")),
    ],
)
def test_find_mixer_chooses_controls_by_capability(
    alsa: FakeAlsa, hint: str, kind: Literal["playback", "capture"], controls: tuple[str, ...]
) -> None:
    assert find_mixer(hint, kind=kind).controls == controls
    assert supports_volume(hint, kind=kind)
    assert alsa.writes == []


def test_set_percent_sets_every_control_in_its_own_direction(alsa: FakeAlsa) -> None:
    find_mixer("Two Output", kind="playback").set_percent(80)
    find_mixer("USB Composite", kind="capture").set_percent(0)

    assert alsa.writes == [
        ["Codec", "sset", "'Line, Out',0", "playback", "80%"],
        ["Codec", "sset", "'Line, Out',1", "playback", "80%"],
        ["Composite", "sset", "'Mic',0", "capture", "0%"],
    ]


@pytest.mark.parametrize(
    ("hint", "kind", "percent"),
    [
        ("USB PnP", "capture", 50),
        ("USB Composite", "capture", 71),
        ("USB Composite", "playback", 30),
        ("Two Output", "playback", 45),
    ],
)
def test_get_percent_reads_the_lowest_level_in_its_own_direction(
    alsa: FakeAlsa, hint: str, kind: Literal["playback", "capture"], percent: int
) -> None:
    assert find_mixer(hint, kind=kind).get_percent() == percent


@pytest.mark.parametrize("percent", [-1, 101])
def test_set_percent_rejects_a_value_outside_the_range(alsa: FakeAlsa, percent: int) -> None:
    mixer = find_mixer("USB PnP", kind="capture")
    with pytest.raises(ValueError, match="0 to 100"):
        mixer.set_percent(percent)
    assert alsa.writes == []


@pytest.mark.parametrize(
    ("hint", "kind", "message"),
    [
        (None, "playback", "hint is required"),
        ("", "playback", "hint is required"),
        ("Nonexistent", "playback", "no playback device matches"),
        ("USB PnP", "playback", "no playback volume control"),
        ("Two Output", "capture", "no capture volume control"),
        ("hdmi", "playback", "no playback volume control"),
    ],
)
def test_find_mixer_raises_when_no_control_qualifies(
    alsa: FakeAlsa, hint: str | None, kind: Literal["playback", "capture"], message: str
) -> None:
    with pytest.raises(MixerError, match=message):
        find_mixer(hint, kind=kind)
    assert not supports_volume(hint, kind=kind)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (FileNotFoundError("amixer"), "amixer not found"),
        (subprocess.TimeoutExpired("amixer", 5.0), "timed out"),
        (PermissionError("denied"), "denied"),
    ],
)
def test_every_operation_raises_mixer_error_when_amixer_cannot_run(
    alsa: FakeAlsa, error: Exception, message: str
) -> None:
    mixer = find_mixer("USB PnP", kind="capture")
    alsa.amixer_error = error
    operations: list[Callable[[], object]] = [
        lambda: find_mixer("USB PnP", kind="capture"),
        mixer.get_percent,
        lambda: mixer.set_percent(50),
    ]
    for operation in operations:
        with pytest.raises(MixerError, match=message):
            operation()


def test_set_percent_raises_when_amixer_exits_with_an_error(alsa: FakeAlsa) -> None:
    mixer = find_mixer("USB PnP", kind="capture")
    alsa.amixer_returncode = 1
    with pytest.raises(MixerError, match="exited 1"):
        mixer.set_percent(50)


def test_find_mixer_raises_when_the_platform_is_not_linux(alsa: FakeAlsa, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    with pytest.raises(MixerError, match="Linux"):
        find_mixer("USB PnP", kind="capture")
    assert alsa.calls == []


def test_run_alsa_tool_tolerates_invalid_utf8_and_asks_for_untranslated_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LC_ALL", "ja_JP.UTF-8")
    script = "import os, sys; sys.stdout.buffer.write(b'\\xff ' + os.environ['LC_ALL'].encode())"
    assert alsa_devices.run_alsa_tool([sys.executable, "-c", script]).stdout == "\ufffd C"


class _SilentVoice:
    def synthesize(self, text: str, wav_file: Any) -> None:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)


class _SilentEngine(TtsEngine):
    name = "silent"

    def preflight(self, lang: str, *, fetch: bool = True) -> None: ...

    def load_voice(self, lang: str) -> _SilentVoice:
        return _SilentVoice()

    def failure_hint(self, error_text: str, lang: str) -> str:
        return ""


class _SilentInput:
    def start(self) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...

    def read(self, frames: int) -> tuple[Any, bool]:
        import numpy as np

        return np.zeros((frames, 1), dtype=np.int16), False


def test_opening_audio_devices_leaves_the_mixer_alone(alsa: FakeAlsa) -> None:
    pytest.importorskip("numpy")
    with Speaker(engine=_SilentEngine()), MicStream(input_stream_factory=lambda *_: _SilentInput(), processors=[]):
        pass
    assert not any(call[0] == "amixer" for call in alsa.calls)
