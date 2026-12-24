"""Speaker's progressive playback: a streaming voice piped into the player.

The voice and the player process are fakes, so neither a network nor ``aplay``
is needed. ``test_speaker.py`` covers the queue and the file path.
"""

import io
import logging
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Callable, Iterator
from typing import IO, Any

import pytest

import palmimo_sdk.io.speaker as speaker_module
from palmimo_sdk.io import Speaker, SpeakerConfig
from palmimo_sdk.io.tts import TtsEngine, TtsVoice


@pytest.fixture(autouse=True)
def _on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(speaker_module.platform, "system", lambda: "Linux")


class _FakeStdin(io.RawIOBase):
    """A player's stdin that keeps what it is given; a *full* one blocks until the player dies."""

    def __init__(self, process: "_FakeProcess", *, full: bool) -> None:
        self._process = process
        self._full = full
        self.received = b""

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if self._full:
            self._process.dead.wait()
        if self._process.dead.is_set():
            raise BrokenPipeError
        self.received += bytes(data)
        return len(data)

    def close(self) -> None:
        super().close()
        self._process.input_ended()


class _FakeProcess:
    """Exits when its stdin closes, unless it never *drains* or already *died*."""

    def __init__(self, *, full: bool, drains: bool, died: bool, returncode: int, stderr: bytes) -> None:
        self.stdin = _FakeStdin(self, full=full)
        self.returncode: int | None = None
        self.dead = threading.Event()
        self.exited = threading.Event()
        self.draining = threading.Event()
        self.terminated = False
        self.killed = False
        self._drains = drains
        self._exit = returncode
        self._stderr = stderr
        if died:
            self.dead.set()
            self.exited.set()

    def input_ended(self) -> None:
        self.draining.set()
        if self._drains:
            self.exited.set()

    def communicate(self, input: bytes | None = None, timeout: float | None = None) -> tuple[bytes, bytes]:
        if not self.exited.wait(timeout):
            raise subprocess.TimeoutExpired("aplay", timeout or 0)
        self.returncode = -15 if self.terminated or self.killed else self._exit
        return b"", self._stderr

    def terminate(self) -> None:
        self.terminated = True
        self.dead.set()
        self.exited.set()

    def kill(self) -> None:
        self.killed = True
        self.dead.set()
        self.exited.set()


class _FakePlayer:
    def __init__(
        self,
        *,
        full: bool = False,
        drains: bool = True,
        died: bool = False,
        aplay_missing: bool = False,
        returncode: int = 0,
        stderr: bytes = b"",
    ) -> None:
        self._process_options: dict[str, Any] = {
            "full": full,
            "drains": drains,
            "died": died,
            "returncode": returncode,
            "stderr": stderr,
        }
        self._aplay_missing = aplay_missing
        self.streams: list[tuple[list[str], _FakeProcess]] = []
        self.files: list[list[str]] = []

    def start(self, argv: list[str]) -> _FakeProcess:
        self.files.append(argv)
        process = _FakeProcess(full=False, drains=True, died=False, returncode=0, stderr=b"")
        process.stdin.close()
        return process

    def start_with_stdin(self, argv: list[str]) -> tuple[_FakeProcess, IO[bytes]]:
        if self._aplay_missing:
            raise FileNotFoundError("aplay")
        process = _FakeProcess(**self._process_options)
        self.streams.append((argv, process))
        return process, process.stdin  # type: ignore[return-value]


class _FileVoice:
    def __init__(self) -> None:
        self.synthesized: list[str] = []

    def synthesize(self, text: str, wav_file: wave.Wave_write) -> None:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(24000)
        self.synthesized.append(text)


class _StreamingVoice(_FileVoice):
    """Yields what *source* yields for the text, recording when the iterator is closed."""

    stream_sample_rate = 24000
    supports_concurrent_calls = True

    def __init__(self, source: Callable[[str], Iterator[bytes]]) -> None:
        super().__init__()
        self._source = source
        self.requested: list[str] = []
        self.closed = threading.Event()

    def stream_pcm(self, text: str) -> Iterator[bytes]:
        self.requested.append(text)
        try:
            yield from self._source(text)
        finally:
            self.closed.set()


class _Engine(TtsEngine):
    name = "fake"

    def __init__(self, voice: TtsVoice) -> None:
        self._voice = voice
        self.loads = 0

    def preflight(self, lang: str, *, fetch: bool = True) -> None: ...

    def load_voice(self, lang: str) -> TtsVoice:
        self.loads += 1
        return self._voice


def _speaker(voice: TtsVoice, player: _FakePlayer, *, timeout: float = 5.0) -> Speaker:
    return Speaker(SpeakerConfig(say_timeout_s=timeout), engine=_Engine(voice), player=player)


def test_streaming_voice_reaches_the_player_in_order_with_samples_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(speaker_module, "resolve_alsa_device", lambda *args, **kwargs: "plughw:CARD=Array")
    voice = _StreamingVoice(lambda text: iter([b"\x01", b"\x02\x03\x04\x05", b"", b"\x06\x07"]))
    player = _FakePlayer()
    speaker = _speaker(voice, player)

    handle = speaker.say("hi")
    handle.join(timeout=2)

    assert handle.error is None
    [(argv, process)] = player.streams
    assert argv == ["aplay", "-D", "plughw:CARD=Array", "-t", "raw", "-f", "S16_LE", "-r", "24000", "-c", "1", "-"]
    assert process.stdin.received == b"\x01\x02\x03\x04\x05\x06"  # the unpaired last byte is not a sample
    assert process.stdin.closed
    assert player.files == []
    assert voice.synthesized == []


def test_stop_while_streaming_terminates_the_player_and_stops_reading() -> None:
    started = threading.Event()

    def _endless(text: str) -> Iterator[bytes]:
        while True:
            yield b"\x00\x00"
            started.set()
            time.sleep(0.005)

    voice = _StreamingVoice(_endless)
    player = _FakePlayer()
    speaker = _speaker(voice, player)
    handle = speaker.say("hi")
    assert started.wait(2)

    handle.stop()
    handle.join(timeout=2)

    assert not handle.is_alive()
    assert handle.error is None
    assert player.streams[0][1].terminated
    assert voice.closed.wait(2)


def test_stop_while_draining_terminates_the_player_without_an_error() -> None:
    player = _FakePlayer(drains=False)
    speaker = _speaker(_StreamingVoice(lambda text: iter([b"\x00\x00"])), player)
    handle = speaker.say("hi")
    deadline = time.monotonic() + 2
    while not player.streams and time.monotonic() < deadline:
        time.sleep(0.005)
    process = player.streams[0][1]
    assert process.draining.wait(2)

    handle.stop()
    handle.join(timeout=2)

    assert not handle.is_alive()
    assert handle.error is None
    assert process.terminated


def test_stalled_request_of_a_stopped_utterance_does_not_delay_the_next() -> None:
    stalled, release = threading.Event(), threading.Event()

    def _stall_first(text: str) -> Iterator[bytes]:
        if text == "first":
            stalled.set()
            release.wait(10)
        yield b"\x00\x00"

    player = _FakePlayer()
    speaker = _speaker(_StreamingVoice(_stall_first), player)
    try:
        first = speaker.say("first")
        assert stalled.wait(2)
        first.stop()
        second = speaker.say("second")
        second.join(timeout=2)

        assert not second.is_alive()
        assert second.error is None
        assert player.streams[1][1].stdin.received == b"\x00\x00"
    finally:
        release.set()


@pytest.mark.parametrize(
    ("phase", "voice_reloads"),
    [("receive", True), ("write", False), ("drain", False)],
)
def test_timeout_ends_the_utterance_with_an_error(phase: str, voice_reloads: bool) -> None:
    release = threading.Event()

    def _source(text: str) -> Iterator[bytes]:
        if phase == "receive":
            release.wait(10)
        yield b"\x00\x00"

    player = _FakePlayer(full=phase == "write", drains=phase != "drain")
    engine = _Engine(_StreamingVoice(_source))
    speaker = Speaker(SpeakerConfig(say_timeout_s=0.2), engine=engine, player=player)
    try:
        handle = speaker.say("hi")
        handle.join(timeout=2)

        assert isinstance(handle.error, TimeoutError)
        assert player.streams[0][1].killed
        assert ("en" not in speaker._voices) is voice_reloads
    finally:
        release.set()


@pytest.mark.parametrize("reason", ["voice", "platform", "aplay"])
def test_file_playback_is_used_once_when_streaming_is_unavailable(
    reason: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=speaker_module.__name__)
    if reason == "platform":
        monkeypatch.setattr(speaker_module.platform, "system", lambda: "Darwin")
    streaming = _StreamingVoice(lambda text: iter([b"\x00\x00"]))
    voice = _FileVoice() if reason == "voice" else streaming
    player = _FakePlayer(aplay_missing=reason == "aplay")
    speaker = _speaker(voice, player)

    for _ in range(2):
        handle = speaker.say("hi")
        handle.join(timeout=2)
        assert handle.error is None

    assert voice.synthesized == ["hi", "hi"]
    assert len(player.files) == 2
    assert player.streams == []
    assert streaming.requested == []
    assert sum("played from a file" in record.message for record in caplog.records) == 1


@pytest.mark.parametrize("error", [ConnectionResetError("reset by peer"), TimeoutError("read timed out")])
def test_mid_stream_network_failure_is_reported_as_a_voice_error(error: OSError) -> None:
    def _reset(text: str) -> Iterator[bytes]:
        yield b"\x00\x00"
        raise error

    speaker = _speaker(_StreamingVoice(_reset), _FakePlayer())

    handle = speaker.say("hi")
    handle.join(timeout=2)

    assert isinstance(handle.error, RuntimeError)
    assert not isinstance(handle.error, TimeoutError)
    assert "fake voice stream failed" in str(handle.error)
    assert handle.error.__cause__ is error


def test_player_failure_is_reported_with_its_own_message() -> None:
    player = _FakePlayer(returncode=1, stderr=b"audio open error: Device or resource busy")
    speaker = _speaker(_StreamingVoice(lambda text: iter([b"\x00\x00"])), player)

    handle = speaker.say("hi")
    handle.join(timeout=2)

    assert "Device or resource busy" in str(handle.error)
    assert "en" in speaker._voices


def test_player_that_dies_while_the_voice_stalls_is_reported_at_once() -> None:
    release = threading.Event()

    def _stall(text: str) -> Iterator[bytes]:
        release.wait(10)
        yield b"\x00\x00"

    player = _FakePlayer(died=True, returncode=1, stderr=b"audio open error: Device or resource busy")
    speaker = _speaker(_StreamingVoice(_stall), player)
    try:
        handle = speaker.say("hi")
        handle.join(timeout=2)

        assert "Device or resource busy" in str(handle.error)
        assert "en" in speaker._voices
    finally:
        release.set()


def test_each_route_is_logged_once_when_languages_differ(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=speaker_module.__name__)
    engine = _Engine(_FileVoice())
    voices: dict[str, TtsVoice] = {"en": _StreamingVoice(lambda text: iter([b"\x00\x00"])), "ja": _FileVoice()}
    monkeypatch.setattr(engine, "load_voice", voices.__getitem__)
    speaker = Speaker(SpeakerConfig(say_timeout_s=5.0), engine=engine, player=_FakePlayer())

    for lang in ("en", "ja", "en", "ja"):
        handle = speaker.say("hi", lang=lang)
        handle.join(timeout=2)
        assert handle.error is None

    assert sum("fake speech is" in record.message for record in caplog.records) == 2


def test_default_player_feeds_a_real_process_through_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    out = tmp_path / "played.pcm"
    code = f"import sys; open({str(out)!r}, 'wb').write(sys.stdin.buffer.read())"
    monkeypatch.setattr(speaker_module, "_streaming_argv", lambda rate: [sys.executable, "-c", code])
    pcm = bytes(range(256)) * 1024  # more than a pipe holds
    voice = _StreamingVoice(lambda text: (pcm[i : i + 4095] for i in range(0, len(pcm), 4095)))
    speaker = Speaker(SpeakerConfig(say_timeout_s=10.0), engine=_Engine(voice))

    handle = speaker.say("hi")
    handle.join(timeout=10)

    assert handle.error is None
    assert out.read_bytes() == pcm
