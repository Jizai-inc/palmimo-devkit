# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jizai Inc.
"""Head camera I/O resource — the single owner of the head camera's UVC capture.

Mirrors the servo I/O layer (:mod:`palmimo_sdk.io.dynamixel`): the SDK owns the
hardware resource, and higher layers consume it instead of opening OpenCV
themselves.

The head camera only delivers the full field of view at its native 4:3
mode (``capture_width`` x ``capture_height``, MJPG). Any smaller / 16:9 request
is served as a top-left corner crop — a narrow, off-center "looking down" view,
not a scaled-down full frame. So :meth:`HeadCamera.read` always grabs the full
sensor and downscales every frame in software to fit within ``proc_width`` x
``proc_height``, keeping the frame's own aspect ratio: the head camera's
2592x1944 becomes 1296x972, and a camera whose native mode is 16:9 1920x1080
(configured via ``capture_width`` / ``capture_height``) becomes 1296x729. The
head camera is mounted upside down, so frames are rotated by ``rotation``
degrees (180 by default) to come out upright.

Decoding a full-sensor JPEG only to shrink it is most of the cost of a frame,
so :meth:`HeadCamera.read` asks the backend for the undecoded MJPG buffer and
lets libjpeg scale while decoding, as far as the result still covers the output
size. A camera or backend that does not deliver usable buffers gets the
backend's own full-size decode instead; the output size is the same either way.
``max_decode_hz`` additionally limits how many of the sensor's frames are
decoded at all.

Two independent lifecycles:

  - **cv2 device** — :meth:`open` (idempotent) / :meth:`read` (auto-opens) /
    :meth:`close`. A single consumer running its own tracking loop drives
    this directly and nothing else runs in the background.
  - **Background drain** — :meth:`start_drain` / :meth:`stop_drain` (both
    idempotent), opt-in for fanning one physical camera out to several
    readers (e.g. an on-demand still capture and a continuous frame watcher
    sharing one :class:`HeadCamera` instead of opening ``/dev/video`` twice).
    A daemon thread calls :meth:`read` in a loop, keeps the newest frame for
    :meth:`latest`, and dispatches every frame to callbacks registered via
    :meth:`add_consumer` (consumer exceptions are logged and swallowed so one
    bad detector never stops the read loop). :meth:`latest` lazily starts the
    drain if it isn't running yet, so a standalone caller (no owner calling
    :meth:`start_drain` up front) still works — until :meth:`close`, after
    which only an explicit :meth:`open` re-arms the drain (a late
    :meth:`latest` returns ``None`` instead of silently reopening the device).

Thread safety: a single ``threading.Lock`` (``_cap_lock``) serializes every
call into the underlying ``cv2.VideoCapture`` — :meth:`read`'s grab and
:meth:`close`'s release can never run concurrently. :meth:`close` always calls
:meth:`stop_drain` first; if the drain thread is mid-grab when
:meth:`stop_drain`'s ``join`` times out, :meth:`close` still cannot race it —
it waits on ``_cap_lock`` until that in-flight ``read()`` returns, and the
drain loop checks its stop flag (set before the join, so before any lock
contention) before ever grabbing again. The wait is bounded
(``_CLOSE_LOCK_TIMEOUT_S``): a read wedged at the USB level past the budget
makes :meth:`close` leak the handle (logged) rather than block forever — the
release is serialized after the read, including deferred cleanup when a
close times out, never concurrent with it. Teardown stays bounded either way.

``cv2`` (OpenCV) is an optional dependency (``palmimo-sdk[vision]``), imported
lazily so importing this module stays hardware-free for compute-only use,
matching :class:`~palmimo_sdk.io.dynamixel.DynamixelDriver`.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..reservation import Reservation, ReservationError, acquire_resource


if TYPE_CHECKING:
    import cv2


_ROTATIONS = (0, 90, 180, 270)

# Bounded-teardown budgets. stop_drain waits this long for the drain thread to
# exit; close() then waits this long for the device lock. Both bounded so a
# camera wedged in a USB-level read can never stall Palmimo.disconnect() (which
# must go on to release the servo driver).
_DRAIN_JOIN_TIMEOUT_S = 2.0
_CLOSE_LOCK_TIMEOUT_S = 3.0

# Undecodable raw buffers in a row before the backend decodes instead. One bad
# buffer is an ordinary transfer glitch; a run of them means raw mode is unusable.
_RAW_FAILURE_LIMIT = 3


@dataclass(frozen=True)
class HeadCameraConfig:
    """Capture settings for the head camera.

    ``proc_width`` x ``proc_height`` is the bounding box :meth:`HeadCamera.read`
    downscales into, before ``rotation`` is applied; the aspect ratio of the
    captured frame is kept, so one side may come out shorter than the box
    (never larger). Frames that already fit are passed through unscaled.

    ``rotation`` is degrees clockwise applied after downscaling; it generalizes
    the upside-down head mount (180). It is mount-dependent — verify the value
    against the camera's final mounted orientation, it is not a fixed property
    of the sensor.

    ``max_decode_hz`` limits how often :meth:`HeadCamera.read` decodes. Frames
    in between are dequeued and dropped, so the decoded one is still the
    newest, but ``read`` blocks until the next decode is due and
    :meth:`HeadCamera.add_consumer` callbacks fire no more often than that.
    ``None`` decodes every frame.
    """

    device: int | str = 0
    capture_width: int = 2592
    capture_height: int = 1944
    proc_width: int = 1296
    proc_height: int = 972
    rotation: int = 180
    max_decode_hz: float | None = None

    def __post_init__(self) -> None:
        if self.rotation not in _ROTATIONS:
            raise ValueError(f"rotation must be one of {_ROTATIONS}, got {self.rotation}")
        if self.max_decode_hz is not None and not (math.isfinite(self.max_decode_hz) and self.max_decode_hz > 0):
            raise ValueError(f"max_decode_hz must be a positive number or None, got {self.max_decode_hz}")


class HeadCamera:
    """OpenCV-backed head camera that owns one ``cv2.VideoCapture``.

    Lifecycle: :meth:`open` (idempotent) / :meth:`read` (auto-opens) /
    :meth:`close`. Usable as a context manager. On POSIX systems, only one
    process may hold the device at a time, so a single :class:`HeadCamera` instance is the intended
    owner per session.

    An optional background drain (:meth:`start_drain` / :meth:`stop_drain` /
    :meth:`add_consumer` / :meth:`latest`) lets several readers share that one
    instance instead of each opening their own device — see the module
    docstring for the concurrency contract.
    """

    def __init__(self, config: HeadCameraConfig | None = None) -> None:
        self.config = config or HeadCameraConfig()
        self._cap: cv2.VideoCapture | None = None
        self._reservation: Reservation | None = None
        self._close_pending = False
        # Serializes every cv2.VideoCapture call (open/read/release) so the
        # drain thread's read() and a caller's close() can never touch the
        # capture object at the same time.
        self._cap_lock = threading.Lock()
        # Per-open decode state, reset when the capture is released.
        self._raw_mjpg: bool | None = None  # None until the first read negotiates it
        self._raw_mjpg_failures = 0
        self._next_decode_at = -math.inf

        # Background drain state (opt-in — see start_drain/stop_drain).
        self._latest_lock = threading.Lock()
        self._latest: Any | None = None
        # Guards _consumers: registration and the drain loop's fan-out run on
        # different threads. CPython's GIL happens to make the bare list safe
        # today, but the discipline should not depend on it (free-threaded
        # builds won't have it).
        self._consumers_lock = threading.Lock()
        self._consumers: list[Callable[[Any, float], None]] = []
        # Guards the drain lifecycle state (_drain_thread / _drain_stop) so two
        # start_drain() calls cannot both pass the idempotency check. The stop
        # event is per-generation: each drain thread closes over its own, so a
        # thread whose join timed out can never be revived by a later start
        # clearing a shared flag.
        self._drain_lock = threading.RLock()
        self._drain_thread: threading.Thread | None = None
        self._drain_stop = threading.Event()
        self._first_frame: Future[None] = Future()
        self._closed = False  # close() is terminal for the drain until open()
        self._log = logging.getLogger(__name__)

    @property
    def is_open(self) -> bool:
        cap = self._cap  # snapshot: close() may null the attribute between the two uses
        return cap is not None and cap.isOpened()

    def open(self) -> None:
        self._closed = False  # an explicit open re-arms the drain after close()
        with self._cap_lock:
            self._open_locked()

    def _open_locked(self) -> None:
        """Actual cv2 open. Caller must hold ``_cap_lock``."""
        if self.is_open:
            return
        if self._cap is not None:
            self._release_capture_locked()
        self._reservation = acquire_resource("camera")
        try:
            import cv2

            self._cap = cv2.VideoCapture(self.config.device)
            if not self._cap.isOpened():
                raise RuntimeError(f"Cannot open camera {self.config.device}")
            self._cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter.fourcc(*"MJPG"))
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.config.capture_width)
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.config.capture_height)
        except BaseException:
            self._release_capture_locked()
            raise

    def _release_capture_locked(self) -> None:
        """Close capture and its reservation under the device lock."""
        if self._cap is not None:
            self._cap.release()
            self._cap = None
        if self._reservation is not None:
            self._reservation.release()
            self._reservation = None
        self._close_pending = False
        self._raw_mjpg = None
        self._raw_mjpg_failures = 0
        self._next_decode_at = -math.inf

    def _select_raw_mjpg_locked(self, cap: cv2.VideoCapture) -> bool:
        """Return whether *cap* hands out undecoded MJPG buffers, negotiating it once per open."""
        import cv2

        if self._raw_mjpg is None:
            self._raw_mjpg = int(cap.get(cv2.CAP_PROP_FOURCC)) == cv2.VideoWriter.fourcc(*"MJPG") and bool(
                cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)
            )
        elif self._raw_mjpg and self._raw_mjpg_failures >= _RAW_FAILURE_LIMIT:
            self._log.warning(
                "HeadCamera: %d MJPG buffers in a row could not be decoded; using the backend's decoder",
                self._raw_mjpg_failures,
            )
            self._leave_raw_mjpg_locked(cap)
        return bool(self._raw_mjpg)

    def _leave_raw_mjpg_locked(self, cap: cv2.VideoCapture) -> None:
        import cv2

        cap.set(cv2.CAP_PROP_CONVERT_RGB, 1)
        self._raw_mjpg = False

    def _grab_due_locked(self, cap: cv2.VideoCapture) -> bool:
        """Dequeue frames until one is due for decoding; False on a failed grab or a pending close."""
        while cap.grab():
            if self.config.max_decode_hz is None:
                return True
            now = time.monotonic()
            if now >= self._next_decode_at:
                # Advance from the previous due time, not from now: sensor frames
                # rarely land on it, and restarting from each would settle well
                # below the configured rate. After a longer gap, start over
                # rather than decode a burst to catch up.
                interval = 1.0 / self.config.max_decode_hz
                due = self._next_decode_at + interval
                self._next_decode_at = due if due > now else now + interval
                return True
            if self._close_pending:
                return False
        return False

    def read(self) -> tuple[bool, Any]:
        """Grab one frame, downscaled to fit the processing size and rotated upright.

        Returns ``(ok, frame)`` so callers can skip a failed grab without
        raising; ``frame`` is ``None`` when ``ok`` is False. A failure to open
        the device is reported the same way rather than propagating, except for
        reservation errors, which always propagate.

        With ``max_decode_hz`` set, blocks until a decode is due.

        The open + grab happen under ``_cap_lock``; decoding a raw buffer and
        the downscale/rotate run afterwards so the lock is only held for the
        actual device I/O (see module docstring for why this matters for
        :meth:`close`).
        """
        import cv2

        with self._cap_lock:
            try:
                self._open_locked()
            except ReservationError:
                raise
            except RuntimeError:
                return False, None
            cap = self._cap
            assert cap is not None  # _open_locked sets it (or raised, handled above)
            try:
                raw = self._select_raw_mjpg_locked(cap)
                if not self._grab_due_locked(cap):
                    return False, None
                frame: Any
                ok, frame = cap.retrieve()
                if raw and ok and frame is not None and frame.ndim == 3 and frame.shape[2] == 3:
                    # The backend accepted the request but decoded anyway.
                    self._leave_raw_mjpg_locked(cap)
                    raw = False
                delivered = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
            finally:
                if self._close_pending:
                    self._release_capture_locked()
        if not ok or frame is None:
            return False, None
        if raw:
            frame = _decode_mjpg(cv2, frame, delivered, (self.config.proc_width, self.config.proc_height))
            if frame is None:
                self._raw_mjpg_failures += 1
                return False, None
            self._raw_mjpg_failures = 0
        size = _fit_within(frame.shape[1], frame.shape[0], self.config.proc_width, self.config.proc_height)
        # None when the backend ignored our request and already returned small.
        if size is not None:
            frame = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
        if self.config.rotation:
            frame = cv2.rotate(frame, _rotate_code(cv2, self.config.rotation))
        return True, frame

    def close(self) -> None:
        """Stop the drain (if running), then release the cv2 device — bounded.

        Stopping first — and the shared ``_cap_lock`` — is what makes this
        safe against an in-flight background read; see the module docstring.
        The lock wait is bounded (``_CLOSE_LOCK_TIMEOUT_S``): if a read is
        wedged at the USB level and never returns, the handle is deliberately
        retained (with an error log) until the read returns instead of blocking forever — releasing
        under an in-flight read is undefined behaviour in OpenCV, and an
        unbounded wait here would stall ``Palmimo.disconnect()`` before it ever
        reaches the servo driver.

        Terminal for the drain: a later :meth:`latest` / :meth:`start_drain`
        will NOT silently restart it (and :meth:`latest` returns ``None``
        instead of a stale pre-close frame) — only an explicit :meth:`open`
        re-arms. :meth:`read`'s one-shot auto-open is unchanged.
        """
        self._close_pending = True
        self._closed = True  # set first so a racing latest() cannot restart the drain
        self.stop_drain()
        if self._cap_lock.acquire(timeout=_CLOSE_LOCK_TIMEOUT_S):
            try:
                self._release_capture_locked()
            finally:
                self._cap_lock.release()
        else:
            self._log.error(
                "HeadCamera.close: a device read is wedged past %.1fs; leaking the cv2 "
                "handle and retaining its reservation until the read returns",
                _CLOSE_LOCK_TIMEOUT_S,
            )
        self._first_frame = Future()
        with self._latest_lock:
            self._latest = None

    def __enter__(self) -> HeadCamera:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Background drain — opt-in fan-out for multiple readers of one camera.
    # ------------------------------------------------------------------
    def add_consumer(self, fn: Callable[[Any, float], None]) -> None:
        """Register a callback invoked with every frame drained (background thread).

        ``fn(frame, timestamp)`` where ``timestamp`` is ``time.monotonic()``. An
        exception from ``fn`` is logged and swallowed; the drain loop keeps
        running. Safe to call while the drain is running — the new consumer
        starts receiving from the next frame.
        """
        with self._consumers_lock:
            self._consumers.append(fn)

    def start_drain(self) -> None:
        """Start the background drain thread (idempotent; no-op if already running).

        Refused after :meth:`close` — see there.
        """
        with self._drain_lock:
            if self._closed or self._drain_thread is not None:
                return
            stop = threading.Event()
            self._drain_stop = stop
            self._first_frame = Future()
            # A frame captured before a stop/restart is not "the latest" anymore:
            # returning it would present an old scene as current when the camera
            # fails to deliver after the restart. Freshness restarts with the drain.
            with self._latest_lock:
                self._latest = None
            # Assign only after a successful start: if Thread.start() raises (e.g.
            # resource exhaustion), a later close() must not try to join a
            # never-started thread — that join raises and would abort close()
            # before it releases the device.
            thread = threading.Thread(
                target=self._drain_loop, args=(stop, self._first_frame), name="palmimo-headcamera-drain", daemon=True
            )
            thread.start()
            self._drain_thread = thread

    def stop_drain(self) -> None:
        """Stop the background drain thread (idempotent). Does not touch cv2.

        The join is bounded; a thread wedged in a device read past the timeout
        is abandoned, but its own (already set) stop event guarantees it exits
        without another grab once the read returns — a later restart creates a
        fresh event, so the abandoned thread can never be revived.
        """
        with self._drain_lock:
            self._drain_stop.set()
            thread = self._drain_thread
            self._drain_thread = None
        if thread is not None:
            thread.join(timeout=_DRAIN_JOIN_TIMEOUT_S)

    def latest(self, *, timeout: float = 2.0) -> Any | None:
        """Return the newest drained frame, starting the drain if needed.

        Waits up to *timeout* seconds for a first frame if the drain just
        started; returns ``None`` if none arrives in time (e.g. the device
        can't open). Reservation errors propagate; a later call retries the drain.
        """
        with self._drain_lock:
            if self._drain_thread is None:
                self.start_drain()
            first_frame = self._first_frame
        with suppress(TimeoutError):
            first_frame.result(timeout)
        with self._latest_lock:
            return self._latest

    def _drain_loop(self, stop: threading.Event, first_frame: Future[None]) -> None:
        """Background thread body: read() continuously, update latest, fan out.

        Checks *stop* — this generation's own event, closed over at start — so
        once :meth:`stop_drain` sets it there is no further ``read()`` call
        (the invariant :meth:`close` relies on to release cv2 safely), and a
        later restart cannot revive this thread.
        """
        while not stop.is_set():
            try:
                ok, frame = self.read()
            except ReservationError as error:
                with self._drain_lock:
                    if self._drain_stop is stop:
                        self._drain_thread = None
                    if not first_frame.done():
                        first_frame.set_exception(error)
                return
            if not ok or frame is None:
                # Without a wait here, a persistent read failure spins at
                # 100% CPU. A short sleep gives the camera time to recover.
                time.sleep(0.1)
                continue
            with self._latest_lock:
                self._latest = frame
            if not first_frame.done():
                first_frame.set_result(None)
            ts = time.monotonic()
            # Snapshot under the lock, dispatch outside it — a callback that
            # registers another consumer must not deadlock.
            with self._consumers_lock:
                consumers = list(self._consumers)
            for fn in consumers:
                try:
                    fn(frame, ts)
                except Exception:
                    self._log.exception("frame consumer failed")


def _fit_within(width: int, height: int, max_width: int, max_height: int) -> tuple[int, int] | None:
    """Return the ``(width, height)`` that fits the box keeping the aspect ratio.

    ``None`` when the frame already fits — :meth:`HeadCamera.read` never upscales.
    """
    if width <= max_width and height <= max_height:
        return None
    scale = min(max_width / width, max_height / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _decode_mjpg(cv2: Any, buffer: Any, delivered: tuple[int, int], box: tuple[int, int]) -> Any | None:
    """Decode one MJPG buffer, scaled down as far as the frame fitted into *box* allows.

    *delivered* is the capture size the backend reports. A frame that turns out
    to have another size is decoded in full. ``None`` when the buffer is empty
    or not decodable.
    """
    if buffer.size == 0:  # cv2.imdecode raises on it
        return None
    data = buffer.reshape(-1)
    width, height = delivered
    target = _fit_within(width, height, *box)
    try:
        if target is not None:
            for divisor, flag in (
                (8, cv2.IMREAD_REDUCED_COLOR_8),
                (4, cv2.IMREAD_REDUCED_COLOR_4),
                (2, cv2.IMREAD_REDUCED_COLOR_2),
            ):
                reduced = math.ceil(width / divisor), math.ceil(height / divisor)
                if reduced[0] < target[0] or reduced[1] < target[1]:
                    continue
                frame = cv2.imdecode(data, flag)
                if frame is None or (frame.shape[1], frame.shape[0]) != reduced:
                    break
                return frame if reduced == target else cv2.resize(frame, target, interpolation=cv2.INTER_AREA)
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except cv2.error:
        return None


def _rotate_code(cv2: Any, rotation: int) -> int:
    return {
        90: cv2.ROTATE_90_CLOCKWISE,
        180: cv2.ROTATE_180,
        270: cv2.ROTATE_90_COUNTERCLOCKWISE,
    }[rotation]
