# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jizai Inc.
"""Palmimo — the SDK facade for the Palmimo hexapod.

This is the single entry point users import. It owns state and the
connection lifecycle, delegates motion computation to
:class:`~palmimo_sdk.engine.MotionEngine`, and delegates servo I/O to a
:class:`~palmimo_sdk.io.base.ServoDriver`.

Without a driver the facade is compute-only — :meth:`step` returns the
computed servo positions, handy for simulation, tests, or piping elsewhere::

    from palmimo_sdk import Palmimo

    robot = Palmimo()
    robot.forward()
    for _ in range(100):
        pos = robot.step()   # dict like {"leg_1_yaw": 2048, ...}

For wall-clock control, set a motion then :meth:`run` it for a duration or a
step count — paced at the facade's control rate (:attr:`fps`), so you never
count raw control cycles::

    robot = Palmimo()
    robot.forward()
    robot.run(seconds=1.5)       # blocking, real-time paced
    robot.rotate_left()
    robot.run(steps=90)          # 90 control cycles ≈ 90 / fps seconds
    robot.stop()

To drive hardware, attach a concrete :class:`~palmimo_sdk.io.base.ServoDriver`
and use a ``with`` block so connect (which wakes the robot) / park (neutral
return + neck soft-release) / disconnect are handled for you.
:class:`~palmimo_sdk.io.DynamixelDriver` ships for the Dynamixel bus; inject
your own (e.g. an in-memory fake) to run without hardware::

    with Palmimo(driver=my_driver) as robot:
        robot.forward()
        robot.run(seconds=1.5)
        robot.stop()

Choreography — a routine is a sequence of :class:`RoutineStep` cues (each a
leg :class:`~palmimo_sdk.engine.Motion` plus an optional neck sweep)::

    routine = [
        RoutineStep(Motion.FORWARD, seconds=2.0),
        RoutineStep(Motion.ROTATE_LEFT, seconds=1.0),
        RoutineStep(Motion.DANCE, seconds=3.0),
        RoutineStep(Motion.FORWARD, seconds=2.0, neck_sweep=True),  # walk + look around
        RoutineStep(Motion.IDLE, seconds=0.5),
    ]
    for pos in robot.play(routine):
        ...

Legacy ``(name, seconds)`` tuples (with ``"look_around"`` as a special name)
are still accepted and coerced to :class:`RoutineStep`.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import signal
import threading
import time
import warnings
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn

from ._flight_recorder import CodeVersion, ServoFlightRecorder, default_incident_dir
from ._flight_ride import FlightRide
from ._leg_safety import LegSafety
from ._signals import signals_ignored
from .engine import NECK_GESTURES, Motion, MotionEngine
from .io import FaceDisplay, HeadCamera, Microphone, MicStream, ServoDriver, Speaker, SpeechHandle
from .io.base import SAFE_MAX_TICK, SAFE_MIN_TICK
from .keyframes import JOINTS, Keyframe, KeyframeTrack, tick_to_degrees
from .kinematics import ALL_LEGS, leg_motors
from .overload import (
    ARM_OVERLOAD_CURRENT,
    LEG_OVERLOAD_CURRENT,
    SOFT_RETURN_GAIN,
    OverloadTrip,
)
from .rail import RAIL_UNDERVOLTAGE_V, RailTrip
from .rearm import ReArm, Rearmer
from .telemetry import WatchChange
from .thermal import NECK_MOTORS as _NECK_MOTORS
from .thermal import NeckThermalGuard, NeckThermalState


if TYPE_CHECKING:
    from types import TracebackType

logger = logging.getLogger(__name__)

# How often step() re-logs that the thermal guard is still overriding the neck
# (HOT, or UNMONITORED with the lock still held -- see NeckThermalGuard.neck_lock_active),
# so a long stuck-hot period is traceable in the log without spamming it every frame.
_THERMAL_IGNORE_LOG_INTERVAL_S = 30.0


# Neck soft-release: the neck holds the head against gravity, so cutting torque
# while it actively holds snaps the head. Instead, step Position_P_Gain down on
# the neck so the head eases to a near-limp hold, then torque-off releases almost
# no stored force (measured release jolt ~0 ticks). No fixed rest pose to maintain
# — the head settles wherever the fading hold + joint friction leave it.
#
# The head comes to rest on the torso top plate, so the descent must be gentle
# enough that it touches down softly (no audible tap). Droop under a fixed
# gravity torque scales ~1/gain, so the schedule steps down in roughly even
# *ratios* (each step adds a similar bit of droop) and runs the tail to a near-
# zero gain — the head is already seated by torque-off, so cutting torque is a
# non-event rather than a final drop onto the plate.
# _NECK_MOTORS is thermal.NECK_MOTORS under this module's historical name --
# imported, not redefined, so the tracked motor set has one source of truth
# (see thermal.py).
_NECK_RELEASE_GAINS = (700, 550, 430, 330, 250, 190, 140, 100, 70, 48, 32, 20, 12, 6)
_NECK_RELEASE_STEP_S = 0.18

# Startup wake-up: glide to neutral while ramping Position_P_Gain from a soft
# start up to the default, so the robot firms up and rises (the inverse of the
# neck soft-release) instead of snapping to a stiff neutral.
_WAKE_START_GAIN = 300
_WAKE_FULL_GAIN = 900

# Neck unhook before wake's glide. A limp head can rest with its shade caught
# on the torso plate edge; gliding every joint at once pushes the head into
# the edge until neck_pitch1 latches Overload. Calibrated by freeing wedged
# heads by hand, torque off, and recording the neck: neck_pitch2 goes forward
# first (+80 from a shallow wedge, +420 from a deep one) while neck_pitch1
# holds, then both fall together. The servo trails its goal by 0.5-1 s under
# that load, so the push waits on the read position rather than a clock.
_NECK_UNHOOK_MIN_DROOP = 200  # neck_pitch1 ticks below its target that count as drooping
_NECK_UNHOOK_TICKS = 400  # neck_pitch2 goal ahead of its start that pushes the head forward
_NECK_UNHOOK_CLEAR = 250  # neck_pitch2 rise, as read, at which the shade is off the edge
_NECK_UNHOOK_S = 1.5
_NECK_UNHOOK_TIMEOUT_S = 3.0  # from the start of the push until neck_pitch2 must have cleared
_NECK_LIFT_S = 1.6
_NECK_LIFT_HOLD_S = 0.2  # hold at the target before judging whether the head cleared
_NECK_UNHOOK_GUARD_FRAMES = 6  # frames between hardware-error reads (~10 Hz at 60 fps)

# Official wave per-axis servo tuning. Applied
# automatically while a wave is active and restored when it ends, so any caller
# (voice, greeting, demo) gets the tuned feel without passing knobs. The waving
# arm runs PV=0 (crisp stroke tracking) + a command-side IIR low-pass to soften
# it; the body-tilt legs stay at the driver default PV (300) for buttery lean.
_WAVE_ARM_PV = 0  # Profile_Velocity on the waving arm (0 = no profile, crisp)
_WAVE_LEG_PV = 300  # Profile_Velocity elsewhere (= driver default; smooth body tilt)
_WAVE_GAIN = 1300  # Position_P_Gain (all axes) — tightens the quick strokes
_WAVE_ARM_IIR = 0.1  # IIR alpha on the waving arm (smaller = heavier smoothing)
# The clap's arms get a much lighter IIR: alpha 0.1 has a ~170 ms time constant,
# which attenuated the original 2.4 Hz open/close to ~36% — measured on hardware
# as the hands stopping ~7° short of the commanded close, i.e. the clap never
# visually closed. 0.5 passes ~94% at 2.4 Hz. At the shipped default tempo of
# 5 Hz (clap_period 0.2), 0.5 passes ~81% — measured closest approach ~31 mm
# against clap_gap=20, a rounded-off close that errs away from contact; slow
# clap_period to ≤0.4 s when the gap needs to be hit exactly. (The wave keeps
# 0.1.)
_CLAP_ARM_IIR = 0.5

# Stretch per-servo tuning: the quickest element of the final planted-feet
# stretch is the wind-up spring (the ~0.2 s dip-to-rise turnaround); the
# default time-based Profile_Velocity (300 ms per move) was measured leaving
# the legs ~40% short on fast strokes, so a 120 ms profile keeps the spring
# readable. Restored to the default on exit.
_STRETCH_LEG_PV = 120
# Neck-gesture servo tuning (nod / head-shake). The gestures stroke in ~200 ms,
# but the driver-default time-based Profile_Velocity (300 ≈ 300 ms per goal)
# would smear those strokes into mush — so while a gesture is active the two
# driven neck axes run PV=0 (track each streamed goal crisply; the command
# stream itself is already raised-cosine smooth) and the driver's OWN default
# profile is restored when it ends (fallback below for drivers that don't
# expose it). Only the axes the engine drives are touched -- pitch2 is
# included because the gesture also blends it home alongside pitch1/yaw (see
# MotionEngine._apply_neck_gesture).
_NECK_GESTURE_MOTORS = ("neck_pitch1", "neck_pitch2", "neck_yaw")
_NECK_GESTURE_PV = 0
_NECK_GESTURE_RESTORE_PV_FALLBACK = 300
# Dance finishing flourish — a lingering hold followed by a slow return,
# tuned on hardware. After the swaying body ends
# near-static on the dwell at an extreme, the legs softly hold that ACTUAL pose
# (a lowered Position_P_Gain, so they neither creep out to the full-amplitude
# goal they were lagging toward — which overshoots — nor clunk to a hard stop),
# then the whole body glides home. The neck is deliberately left out of the hold
# so it stays commanded to neutral (head up) at full gain.
_DANCE_SWAYS = 3  # half-cycles to sway before finishing
_DANCE_END_HOLD_S = 0.2  # lingering hold at the final extreme
_DANCE_SETTLE_S = 1.0  # glide-home duration (larger = slower/softer)
_DANCE_HOLD_GAIN = 300  # leg Position_P_Gain during the soft end-hold
# Poll granularity for perform_dance's non-paced hold/glide sleeps (see
# Palmimo._sleep_cancellable) -- small enough that a cancel() lands promptly,
# large enough not to busy-loop.
_CANCEL_POLL_INTERVAL_S = 0.05

# IDLE streamed after a MotionCancelled unwinds perform_dance, gliding the
# legs onto a stance pose instead of leaving them frozen mid-stride (bent and
# loaded) while the caller decides its next move. Matches the agent tool
# layer's post-motion stance settle duration.
_CANCEL_SETTLE_S = 0.5
# Glide from a keyframe track's end pose back to neutral. Even the widest leg
# swing the safe tick range allows stays under MAX_JOINT_SPEED_DEG_S over it.
_KEYFRAME_RETURN_S = 1.0
# Position_P_Gain limp() leaves a joint at: zero lets a hand move it freely.
_LIMP_GAIN = 0
# Sweeps a pose read retries before a joint that did not answer counts as lost.
_POSE_READ_ATTEMPTS = 3


@contextlib.contextmanager
def _deferred_interrupts() -> Iterator[None]:
    """Suppress SIGINT for the duration of the block, so it runs to the end.

    For a shutdown ramp that must not be cut short: no
    :class:`KeyboardInterrupt` is raised inside the block, at any point. Also
    guards :meth:`Palmimo.sleep`'s neck soft-release, which is not a shutdown
    — the process keeps running — but the same reasoning applies: a press
    landing mid-ramp there is likewise dropped rather than re-raised.

    A SIGINT that arrives inside is dropped rather than re-raised on exit — the
    block *is* the shutdown (or soft-release) the Ctrl+C asked to interrupt.
    Presses after it behave normally.

    A no-op off the main thread, where Python never delivers SIGINT, and on an
    interpreter that refuses handler installation; the block then runs as it
    would without this guard.

    A thin wrapper over :func:`~palmimo_sdk._signals.signals_ignored`, which
    also backs the MCP server's own shutdown guard.
    """
    with signals_ignored(signal.SIGINT):
        yield


@dataclass(frozen=True)
class _PoseRead:
    """Present positions of the requested motors, and the ones that did not answer.

    A motor in ``unread`` is unknown, not neutral: callers must not command it
    from a stand-in value.
    """

    positions: dict[str, int]
    unread: tuple[str, ...]


def _read_answered_on(driver: ServoDriver, names: Sequence[str]) -> dict[str, int]:
    """Read *names* without masking a failed read; a joint still silent after retries is left out.

    One sweep first, then each joint it missed on its own: a sweep stops at
    the first servo that does not answer, so re-sweeping would leave every
    joint behind that servo unread on every attempt.
    """
    present = dict(driver.read_positions_span(list(names)).positions)
    for name in names:
        for _ in range(_POSE_READ_ATTEMPTS):
            if name in present:
                break
            present.update(driver.read_positions_span([name]).positions)
    return {name: int(present[name]) for name in names if name in present}


@dataclass(frozen=True)
class NeckPitchDegrees:
    """A neck PITCH angle expressed in real degrees.

    Self-validating: construction raises :class:`ValueError` if *value* falls
    outside the neck's SHIPPED-DEFAULT mechanical pitch travel on that side —
    the chin-DOWN travel (:attr:`~palmimo_sdk.engine.MotionEngine.NECK_PITCH_TRAVEL_DEG`,
    ~26.4 deg) for a non-negative *value*, the larger chin-UP travel
    (:attr:`~palmimo_sdk.engine.MotionEngine.NECK_PITCH_UP_TRAVEL_DEG`, ~37.7
    deg at the shipped defaults) for a negative one. The two differ because
    the neck's second pitch joint (pitch2) can extend the chin-up reach past
    what pitch1 alone covers (see the engine's ``_apply_neck``) but not the
    chin-down side — range-checking is this value object's own
    responsibility, not :meth:`Palmimo.look`'s, so an out-of-range request
    fails loudly at the call site instead of silently saturating. This value
    object is built with no engine to hand, so it can only check against the
    class-level (shipped-default) travel; :meth:`Palmimo.look` then converts
    it into the engine's normalized [-1, 1] input by dividing by the chin-up
    side's LIVE reach (:attr:`~palmimo_sdk.engine.MotionEngine.neck_pitch_up_reach_deg`,
    which tracks that engine instance's own ``neck_rest_pitch_deg``/
    ``neck_pitch2_share``) rather than this class-level bound.

    A separate class from :class:`NeckYawDegrees` on purpose: yaw has no
    second joint and stays symmetric, and keeping the types distinct also
    lets :meth:`Palmimo.look` reject an axis-swapped argument (e.g. a yaw
    value passed as ``pitch=``) with a clear :class:`TypeError` instead of
    silently accepting it.
    """

    value: float

    def __post_init__(self) -> None:
        travel = MotionEngine.NECK_PITCH_TRAVEL_DEG if self.value >= 0 else MotionEngine.NECK_PITCH_UP_TRAVEL_DEG
        if abs(self.value) > travel:
            raise ValueError(
                f"NeckPitchDegrees({self.value!r}) exceeds the neck's actual pitch travel of {travel:.2f} deg on that side."
            )


@dataclass(frozen=True)
class NeckYawDegrees:
    """A neck YAW angle expressed in real degrees.

    Mirrors :class:`NeckPitchDegrees` for the yaw axis: self-validates at
    construction against
    :attr:`~palmimo_sdk.engine.MotionEngine.NECK_YAW_TRAVEL_DEG` and raises
    :class:`ValueError` past it, and is converted by :meth:`Palmimo.look` by
    dividing by that same travel.
    """

    value: float

    def __post_init__(self) -> None:
        travel = MotionEngine.NECK_YAW_TRAVEL_DEG
        if abs(self.value) > travel:
            raise ValueError(
                f"NeckYawDegrees({self.value!r}) exceeds the neck's actual yaw travel of ±{travel:.2f} deg."
            )


@dataclass(frozen=True)
class NeckPitchNormalized:
    """A neck PITCH angle as a fraction [-1, 1] of the mechanical travel.

    Self-validating: construction raises :class:`ValueError` outside [-1, 1].
    Passed straight through to :meth:`Palmimo.look` / the engine's
    ``set_neck`` unchanged.
    """

    value: float

    def __post_init__(self) -> None:
        if not -1.0 <= self.value <= 1.0:
            raise ValueError(f"NeckPitchNormalized({self.value!r}) must be within [-1, 1].")


@dataclass(frozen=True)
class NeckYawNormalized:
    """A neck YAW angle as a fraction [-1, 1] of the mechanical travel.

    Mirrors :class:`NeckPitchNormalized` for the yaw axis.
    """

    value: float

    def __post_init__(self) -> None:
        if not -1.0 <= self.value <= 1.0:
            raise ValueError(f"NeckYawNormalized({self.value!r}) must be within [-1, 1].")


@dataclass(frozen=True)
class RoutineStep:
    """One cue in a choreography routine.

    Args:
        motion (Motion): Leg motion to run for this cue. Default :attr:`Motion.IDLE`.
        seconds (float): Wall-clock duration of the cue.
        neck_sweep (bool): Overlay a sinusoidal neck sweep — the old ``"look_around"`` — on top
            of the leg *motion*. The neck pans/tilts while the legs keep running
            *motion*, then recenters when the cue ends.
        wave_leg (int, optional): Leg ID to wave (3 = front-left, 6 = front-right) when *motion* is
            :attr:`Motion.WAVE`. ``None`` keeps whatever leg was last selected.
            Set automatically for the legacy ``"wave_left"`` / ``"wave_right"`` cues
            so the string and choreography APIs pick the same side.
    """

    motion: Motion = Motion.IDLE
    seconds: float = 0.0
    neck_sweep: bool = False
    wave_leg: int | None = None


class MotionCancelled(Exception):  # noqa: N818  (a cooperative interrupt signal, not an error -- mirrors asyncio.CancelledError's own naming)
    """Raised inside :meth:`Palmimo.run` (and any other :meth:`Palmimo._pace`-driven
    call — :meth:`Palmimo.perform_dance`, :meth:`Palmimo.play_realtime`) when
    :meth:`Palmimo.cancel` was called while that motion was in flight.

    This is how a caller running the blocking, real-time-paced ``run()`` on
    one thread gets interrupted from another — e.g. an agent racing a
    long-running tool call against a barge-in. The exception is checked and
    raised once per frame, inside ``_pace``'s loop, so it unwinds ``run()``
    within roughly one frame period rather than waiting for the whole timed
    call to finish. A caller that wants the robot to land back in a stance
    after being cancelled catches this around ``run()`` and calls
    :meth:`Palmimo.stop` in a ``finally`` — exactly the pattern
    :func:`~palmimo_sdk.agent.tools._run_motion` already uses for any other
    mid-motion failure, so ``MotionCancelled`` needs no special handling
    there; it is caught by the same ``except Exception`` a tool-calling loop
    already has.

    Never raised anywhere else in the SDK.
    """


class WakeAbortedError(RuntimeError):
    """:meth:`Palmimo.wake` stopped lifting the head, and the legs did not rise.

    Raised when a neck servo latches a hardware error during the lift, or when
    the head still droops after it -- caught on the torso plate. Before
    raising, every goal is rewritten to where its joint was read to be, so
    nothing keeps pushing into whatever stopped the head.

    Attributes:
        latched (dict[str, int]): Motor name -> the raw ``Hardware_Error_Status``
            bits that appeared during the lift; empty when the head stuck
            without a latch.
    """

    def __init__(self, message: str, latched: dict[str, int] | None = None) -> None:
        super().__init__(message)
        self.latched = dict(latched or {})


class _NeckLatchWatch:
    """Report neck hardware-error bits that appear after the first read.

    Bits already latched at the first read predate the lift and do not stop
    it. A driver without :meth:`ServoDriver.read_hardware_errors` is not
    watched, and a failed read reports nothing.
    """

    def __init__(self, driver: ServoDriver) -> None:
        self._driver = driver
        self._baseline: dict[str, int] | None = None
        self._supported = True

    def new_latches(self) -> dict[str, int]:
        read = getattr(self._driver, "read_hardware_errors", None)  # duck-typed drivers may lack it
        if not self._supported or read is None:
            return {}
        try:
            errors = dict(read(_NECK_MOTORS).errors)
        except NotImplementedError:
            self._supported = False
            return {}
        except Exception:
            logger.debug("Neck hardware-error read failed during wake()", exc_info=True)
            return {}
        if self._baseline is None:
            self._baseline = errors
            return {}
        for name, bits in errors.items():
            self._baseline.setdefault(name, bits)
        return {name: bits for name, bits in errors.items() if bits & ~self._baseline[name]}


def _eased_fractions(seconds: float, fps: float) -> list[float]:
    """Raised-cosine progress 0 -> 1 over *seconds* at *fps*, one entry per frame."""
    steps = max(1, round(seconds * fps))
    return [0.5 * (1.0 - math.cos(math.pi * s / steps)) for s in range(1, steps + 1)]


class Palmimo:
    """SDK facade for the Palmimo hexapod.

    Owns motion state and the connection lifecycle. Motion computation is
    delegated to :class:`~palmimo_sdk.engine.MotionEngine` and servo I/O to a
    :class:`~palmimo_sdk.io.base.ServoDriver`.

    Args:
        driver (ServoDriver, optional): Servo backend. When attached, :meth:`step` streams positions to it
            and the ``with`` protocol manages the full lifecycle: :meth:`connect`
            auto-wakes (limp -> gain-ramped rise to neutral, unless
            ``auto_wake=False``) and exit parks (neutral return + neck
            soft-release) before disconnect. When ``None``, the facade is
            compute-only (sim/tests).
        auto_wake (bool): When a driver is attached, whether :meth:`connect` automatically runs the
            :meth:`wake` glide (limp -> gain-ramped rise to neutral) after all
            resources open successfully. ``True`` by default. Pass ``False``
            for an immediate connect with no glide — sim, calibration, or
            tests that don't want the extra motion.
        thermal_clock (callable, optional): Clock injected into the neck thermal guard (see
            :attr:`neck_thermal_state`) and the leg overload guard (see
            :meth:`drain_overload_trips`) in place of :func:`time.monotonic`. A
            public escape hatch for tests that need to advance the guards'
            poll/staleness timers deterministically without real sleeps.
            Also supplies the flight recorder's monotonic clock.
        arm_overload_current (int, optional): Raw |current| at or above which a waving arm axis counts as
            strained (3 samples in a row stop the motion and soften the arm).
            ``None`` disables the arm channel. Must be positive.
        leg_overload_current (int, optional): The same threshold for every other leg axis; a trip drops the
            motion to IDLE. ``None`` disables the leg channel. Must be positive.
        rail_undervoltage_v (float, optional): Input voltage, in volts, below which the power rail counts as
            sagging. The lowest reading across the leg axes is one signal; ``RAIL_CONSECUTIVE``
            sweeps in a row below it drop the motion to IDLE without cutting
            torque (see :meth:`drain_rail_trips`). ``None`` disables the guard.
            Must be positive.
        flight_recorder (bool): Capture servo hardware-error incidents. Defaults to ``True``.
            Reuses guard telemetry in memory and writes only when an incident
            window closes or is flushed. ``False`` disables capture and its
            hardware-error polling without disabling the safety guards.
        incident_dir (str or os.PathLike, optional): Incident destination. ``None`` resolves
            :func:`default_incident_dir` on the first driver connection and
            retains that path across reconnects. Directories are created only
            when writing an incident; ignored when ``flight_recorder=False``.
        code_version (CodeVersion, optional): The code this process started from, written into
            every incident header. ``None`` leaves the git fields ``null``; the installed
            ``palmimo-sdk`` version is always recorded.
        display (FaceDisplay, optional): Face display resource. When attached, the connection lifecycle bundles
            it alongside the driver — :meth:`connect` opens it and plays the
            boot-wake animation, :meth:`disconnect` returns it to IDLE and closes
            it — and :meth:`set_expression` drives it. Works even compute-only
            (``driver=None``): a face with no legs. ``None`` (default) makes the
            expression API a no-op.
        speaker (Speaker, optional): Text-to-speech resource (piper-plus). When attached, the connection
            lifecycle bundles it — :meth:`connect` opens it (a piper availability
            probe) and :meth:`disconnect` closes it — and :meth:`say` speaks through
            it. Works compute-only like *display*. ``None`` (default) makes
            :meth:`say` a no-op.
        camera (HeadCamera, optional): Head camera resource. When attached, the connection lifecycle bundles
            it alongside driver/display/speaker — :meth:`connect` opens it and
            starts its background frame drain, :meth:`disconnect` closes it (which
            stops the drain first — see :meth:`~palmimo_sdk.io.camera.HeadCamera.close`).
            The facade does not read frames itself (no ``capture()`` method here);
            consumers reach the camera through the :attr:`camera` property, the
            same way :attr:`driver` exposes the servo bus for direct writes. Works
            compute-only like *display* / *speaker*. ``None`` (default) means no
            camera is wired.
        mic (Microphone or MicStream, optional): USB microphone resource — either a one-shot
            :class:`~palmimo_sdk.io.microphone.Microphone` (shells out per
            recording) or a shared :class:`~palmimo_sdk.io.mic_stream.MicStream`
            (owns one background-read capture, fanned out to subscribers). Both
            expose the same ``open()`` / ``close()`` / ``is_open`` contract the
            facade needs, so either works here without any branching in
            :meth:`connect` / :meth:`disconnect`. Bundled by the connection
            lifecycle like the other peripherals — :meth:`connect` opens it,
            :meth:`disconnect` closes it. Like *camera*, the facade does not
            record audio itself; consumers reach it through the :attr:`mic`
            property and call :meth:`~palmimo_sdk.io.microphone.Microphone.record`
            / :meth:`~palmimo_sdk.io.mic_stream.MicStream.record` (or
            :meth:`~palmimo_sdk.io.mic_stream.MicStream.subscribe`) on it. An app
            that runs its own capture stack (streaming VAD, say) simply leaves
            this ``None`` and owns that stack itself. ``None`` (default) means no
            mic is wired.
        gait_speed (float): Gait phase increment per :meth:`step` call.
        step_length (float): Walking stride length in mm.
        step_height (float): Swing-leg lift height in mm for the walk and rotate gaits.
        on_step (callable, optional): Callback invoked with the position dict after every :meth:`step`,
            in addition to (and after) any driver write.
        fps (int): Control rate in cycles per second. The single source of truth for
            translating between seconds and steps in :meth:`run` and :meth:`play`.
    """

    _MOTION_MAP: ClassVar[dict[str, Motion]] = {
        "idle": Motion.IDLE,
        "stop": Motion.IDLE,
        "forward": Motion.FORWARD,
        "backward": Motion.BACKWARD,
        "strafe_left": Motion.STRAFE_LEFT,
        "strafe_right": Motion.STRAFE_RIGHT,
        "rotate_left": Motion.ROTATE_LEFT,
        "rotate_right": Motion.ROTATE_RIGHT,
        "dance": Motion.DANCE,
        "body_tilt": Motion.BODY_TILT,
        "tilt": Motion.BODY_TILT,
        "pushup": Motion.PUSHUP,
        "push_up": Motion.PUSHUP,
        "wave": Motion.WAVE,
        "wave_right": Motion.WAVE,
        "wave_left": Motion.WAVE,
        "wave_both": Motion.WAVE_BOTH,
        "clap": Motion.CLAP,
        "creep": Motion.CREEP,
        "bow": Motion.BOW,
        "stretch": Motion.STRETCH,
        "nod": Motion.NOD,
        "head_shake": Motion.HEAD_SHAKE,
        "shake_head": Motion.HEAD_SHAKE,
    }

    # Which leg a wave motion name waves (3 = front-left, 6 = front-right);
    # bare "wave" defaults to the right. Shared by set_motion() and _coerce_step()
    # so the string and choreography APIs always pick the same side.
    _WAVE_LEG_FOR: ClassVar[dict[str, int]] = {
        "wave": 6,
        "wave_right": 6,
        "wave_left": 3,
    }

    def __init__(
        self,
        gait_speed: float = 0.012,
        step_length: float = 30.0,
        step_height: float = 30.0,
        on_step: Callable[[dict[str, int]], None] | None = None,
        *,
        fps: int = 60,
        driver: ServoDriver | None = None,
        display: FaceDisplay | None = None,
        speaker: Speaker | None = None,
        camera: HeadCamera | None = None,
        mic: Microphone | MicStream | None = None,
        auto_wake: bool = True,
        thermal_clock: Callable[[], float] | None = None,
        arm_overload_current: int | None = ARM_OVERLOAD_CURRENT,
        leg_overload_current: int | None = LEG_OVERLOAD_CURRENT,
        rail_undervoltage_v: float | None = RAIL_UNDERVOLTAGE_V,
        flight_recorder: bool = True,
        incident_dir: str | os.PathLike[str] | None = None,
        code_version: CodeVersion | None = None,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive.")
        self._leg_safety = LegSafety(
            arm_overload_current=arm_overload_current,
            leg_overload_current=leg_overload_current,
            rail_undervoltage_v=rail_undervoltage_v,
            clock=thermal_clock or time.monotonic,
            logger=logger,
        )
        self._engine = MotionEngine(
            gait_speed=gait_speed,
            step_length=step_length,
            step_height=step_height,
            dt=1.0 / fps,  # keep the second-based posture one-shots wall-clock-true
        )
        self._driver = driver
        self._display = display
        self._speaker = speaker
        self._camera = camera
        self._mic = mic
        self._on_step = on_step
        self._fps = fps
        self._auto_wake = auto_wake
        self._flight_enabled = flight_recorder
        self._incident_dir = Path(incident_dir) if flight_recorder and incident_dir is not None else None
        self._flight_clock = thermal_clock or time.monotonic
        self._code_version = code_version
        self._recorder: ServoFlightRecorder | None = None
        self._flight_ride: FlightRide | None = None
        self._last_goal: dict[str, int] = {}
        self._leg_guards_off = all(
            value is None for value in (arm_overload_current, leg_overload_current, rail_undervoltage_v)
        )
        # Which gesture's servo tuning is currently applied:
        #   ("wave", legs_tuple, arm_iir_alpha) | ("stretch",) | None.
        # One shared state so gesture-to-gesture switches release the old
        # tuning before applying the new (see _sync_gesture_tuning). The
        # arm_iir alpha is part of the wave key because wave_both and clap
        # share the same arm pair but need different IIR weights — switching
        # between them must re-apply.
        self._gesture_tuned: tuple | None = None
        # Whether the neck-gesture Profile_Velocity tuning is currently applied
        # (same enter/exit tracking as the gesture tuning, for nod / head-shake).
        self._neck_gesture_tuned: bool = False
        # Legs the running keyframe track raises as arms, judged by the arm
        # overload threshold (see play_keyframes).
        self._keyframe_arm_legs: tuple[int, ...] = ()
        # Joints a failed limp() exit left at zero gain against a goal that is
        # no longer where they are; the neck park must not stiffen them.
        self._limp_left: frozenset[str] = frozenset()
        # Arm axes whose torque the overload guard cut; re-arming must not undo that.
        self._torque_cut: frozenset[str] = frozenset()
        # Position_P_Gain last written per joint; a joint missing from it is at the driver's default.
        self._gain: dict[str, int | None] = {}
        # Cross-thread cancel signal for run() (see cancel() / MotionCancelled).
        # A monotonically increasing counter guarded by a small lock, NOT a
        # threading.Event that gets clear()ed: each paced public method
        # (run() / perform_dance() / play_realtime()) snapshots the counter
        # the instant it is entered, and every frame boundary compares the
        # LIVE counter against that snapshot. An Event-based design has to
        # clear() itself at the pacing loop's own entry to stop a stale
        # cancel() bleeding into the next call -- and that clear() can race a
        # concurrent set() from another thread and silently lose it. The
        # counter has no clear() step to race against, so that window cannot
        # occur; see cancel()'s docstring for the exact contract this gives.
        self._cancel_count: int = 0
        self._cancel_lock = threading.Lock()
        # Held for the whole of connect() and disconnect(), so one never drives
        # the servos while the other is mid-way (a wake glide against a park).
        # The wait is unbounded on purpose: connect() arms the driver last, so
        # anything that can stall (a camera open, a first-run voice download)
        # happens with torque off -- unless the caller connected the driver
        # before building the facade -- and the armed part (bus connect, wake
        # glide) is bounded. Reentrant for user-written signal handlers: Python runs
        # them on the main thread, and if that thread is inside connect() a
        # handler that calls disconnect() would deadlock a plain Lock.
        self._lifecycle_lock = threading.RLock()
        # connect() reads both of these before it waits for the lock, and
        # raises if a disconnect() was running when it read them or has run
        # since -- whether on another thread while connect() waited, or
        # reentrantly (above) on the connecting thread itself. Anything else
        # is a plain reconnect and proceeds; that includes a connect() that
        # reads in the moment between a disconnect() finishing its teardown
        # and releasing the lock, which is harmless because the teardown has
        # already run.
        self._disconnect_count = 0
        self._disconnecting = False
        # Set by _arm_cancel_scope() / cleared by _disarm_cancel_scope() (both
        # under _cancel_lock) -- see their docstrings. Lets a caller that is
        # about to dispatch a paced call onto another thread (e.g.
        # AgentToolSet.call) close the residual window described in
        # cancel()'s docstring: a cancel() delivered after dispatch but
        # before the worker thread actually reaches run()/perform_dance()/
        # play_realtime() would otherwise be silently absorbed by that
        # method's own entry snapshot.
        self._armed_snapshot: int | None = None
        # Neck-only thermal guard (see thermal.py) -- polled once per second
        # inside step(). Leg current has its own guard (see overload.py).
        # *thermal_clock* is a public escape hatch for tests that need to
        # advance the guard's poll/stale timers without real sleeps -- the
        # same role NeckThermalGuard's own `now=` constructor argument plays,
        # exposed here so a caller never has to reach into `robot._thermal`.
        self._thermal = NeckThermalGuard(now=thermal_clock or time.monotonic)
        self._pollers = (self._leg_safety.poller, self._thermal.poller)
        self._rearmer = Rearmer(self._flight_clock)
        # When the neck guard first started overriding (HOT, or UNMONITORED
        # with the lock still held) this continuous stretch, and when that was
        # last logged (see step()'s periodic "still overriding" log) -- both
        # None while the guard isn't currently locked.
        self._thermal_locked_since: float | None = None
        self._last_thermal_lock_log: float | None = None

    @property
    def fps(self) -> int:
        """Control rate in cycles per second."""
        return self._fps

    @property
    def dt(self) -> float:
        """Seconds per control cycle (``1 / fps``)."""
        return 1.0 / self._fps

    # ================================================================
    # CONNECTION LIFECYCLE
    # ================================================================

    @property
    def driver(self) -> ServoDriver | None:
        """The attached servo driver, or ``None`` for compute-only mode."""
        return self._driver

    @property
    def display(self) -> FaceDisplay | None:
        """The attached face display, or ``None`` when no face is wired."""
        return self._display

    @property
    def speaker(self) -> Speaker | None:
        """The attached text-to-speech speaker, or ``None`` when none is wired."""
        return self._speaker

    @property
    def camera(self) -> HeadCamera | None:
        """The attached head camera, or ``None`` when no camera is wired."""
        return self._camera

    @property
    def mic(self) -> Microphone | MicStream | None:
        """The attached microphone (or MicStream), or ``None`` when no mic is wired."""
        return self._mic

    @property
    def has_connectable_resource(self) -> bool:
        """Whether any resource (driver / display / speaker / camera / mic) is attached.

        ``connect()`` needs at least one; a facade with them all ``None`` is
        compute-only and has nothing to open. Callers that own the facade use
        this to decide whether to run the connect/disconnect ceremony at all,
        rather than re-deriving the ``None`` check themselves.
        """
        return (
            self._driver is not None
            or self._display is not None
            or self._speaker is not None
            or self._camera is not None
            or self._mic is not None
        )

    @property
    def is_connected(self) -> bool:
        """Whether a driver is attached and currently connected."""
        return self._driver is not None and self._driver.is_connected

    def connect(self) -> Palmimo:
        """Open the face-display, speaker, camera, mic, and/or driver. Returns ``self``.

        Connects whichever resources are attached, in this order: the display
        (which also plays its boot-wake animation, mirroring what a real
        startup shows), the speaker (a piper availability probe), the camera
        (opens the head camera's ``cv2.VideoCapture`` and starts its background
        frame drain), the mic, and last the driver (servo bus), which is what
        turns torque on. A facade with only a subset of these (e.g.
        ``driver=None``) is valid — a face, voice, ears, and/or camera with no legs.

        When a driver is attached and connected, and *auto_wake* was not
        disabled at construction, :meth:`wake` runs automatically once every
        resource has opened — the robot glides from limp to neutral instead of
        sitting stiff/limp until a caller remembers to wake it. A wake failure
        rolls back every resource already opened, same as any other connect
        failure. :meth:`wake` already no-ops without a connected driver, so
        compute-only facades (and ``auto_wake=False``) are unaffected. Rollback
        also runs on a ``KeyboardInterrupt`` during the wake glide, and
        soft-releases the neck before the driver disconnect cuts torque.

        :meth:`connect` and :meth:`disconnect` exclude each other: a
        :meth:`disconnect` from another thread waits for an in-flight
        :meth:`connect` (its wake glide or rollback included) to finish
        before it parks. Because the driver arms last, a peripheral that
        stalls keeps that wait going with torque still off -- unless the
        driver was already connected before this call (see
        :meth:`~palmimo_sdk.io.base.ServoDriver.connect`).

        Opening the peripherals first also means a missing servo bus is
        reported only after they have opened (and are rolled back).

        Raises:
            RuntimeError: If no driver, display, speaker, camera, or mic was attached at
                construction, or if a :meth:`disconnect` was running when this call
                started or ran during it (everything opened so far is rolled back).
        """
        if not self.has_connectable_resource:
            raise RuntimeError(
                "Nothing to connect: no driver, display, speaker, camera, or mic attached. "
                "Pass a ServoDriver via Palmimo(driver=...), a FaceDisplay via "
                "Palmimo(display=...), a Speaker via Palmimo(speaker=...), a "
                "HeadCamera via Palmimo(camera=...), and/or a Microphone via Palmimo(mic=...)."
            )
        disconnects_before = self._disconnect_count
        disconnect_running = self._disconnecting
        with self._lifecycle_lock:
            if disconnect_running or self._disconnect_count != disconnects_before:
                raise RuntimeError("connect() was interrupted by disconnect()")
            # Roll back on partial failure: if a later resource fails to open, close
            # the ones already opened before re-raising. Otherwise a raise here leaks
            # them — via ``with`` a failing __enter__ means __exit__ never runs, and
            # the plain connect() path would leave earlier resources open too. Rollback
            # is best-effort + suppressed so it never masks the original error.
            # A driver the caller connected before building the facade is armed
            # already, so a peripheral failure before our own driver.connect()
            # must still park it and cut torque.
            driver_connected = self._driver is not None and self._driver.is_connected

            def _ensure_not_disconnected() -> None:
                # See _disconnect_count. Raising routes through the rollback below.
                if self._disconnect_count != disconnects_before:
                    raise RuntimeError("connect() was interrupted by disconnect()")

            try:
                # Every peripheral opens before the driver arms: these are the steps
                # that can stall (a camera open has no timeout, a voice download
                # takes as long as the network does), and stalling with torque off
                # is what lets disconnect() wait for connect() without a bound.
                if self._display is not None:
                    self._display.connect()
                    self._display.wake()
                    _ensure_not_disconnected()
                if self._speaker is not None:
                    self._speaker.open()
                    _ensure_not_disconnected()
                if self._camera is not None:
                    self._camera.open()
                    self._camera.start_drain()
                    _ensure_not_disconnected()
                if self._mic is not None:
                    self._mic.open()
                    _ensure_not_disconnected()
                if self._driver is not None:
                    self._driver.connect()
                    driver_connected = True
                    _ensure_not_disconnected()
                # A fresh driver connect() re-applies the driver's default RAM tuning
                # (PV/gain), so any per-axis tweak tracked from a previous connection
                # is gone — the tracking must not survive a reconnect or the re-apply
                # would be skipped as "already tuned".
                self._gesture_tuned = None
                self._neck_gesture_tuned = False
                # A fresh connect may be to a different driver (or the same one
                # after a capability probe already latched "unsupported") --
                # give the thermal guard a fresh chance to read it.
                self._thermal.reset()
                self._leg_safety.reset()
                self._limp_left = frozenset()
                self._torque_cut = frozenset()
                self._gain = {}
                self._rearmer.reset()
                self._last_goal = {}
                if self._flight_enabled and self._driver is not None:
                    if self._recorder is None:
                        if self._incident_dir is None:
                            self._incident_dir = default_incident_dir()
                        self._recorder = ServoFlightRecorder(
                            self._incident_dir, clock=self._flight_clock, code_version=self._code_version
                        )
                        self._flight_ride = FlightRide(
                            self._recorder, clock=self._flight_clock, logger=logger, frame_s=self.dt
                        )
                    if self._leg_guards_off:
                        logger.info("Flight recorder: leg guards are off, so incident dumps carry no leg telemetry")
                    assert self._flight_ride is not None
                    self._flush_recorder()
                    self._flight_ride.on_connect(self._driver)
                # Inside the try block so a wake failure rolls back every resource
                # already opened (same as any other connect failure) instead of
                # leaving the robot half-connected.
                if self._auto_wake:
                    self.wake()
                _ensure_not_disconnected()
            except BaseException:
                # BaseException, not Exception: a Ctrl+C during the ~1.5s wake glide
                # arrives as KeyboardInterrupt, which is NOT an Exception subclass —
                # narrower catches used to let it skip rollback entirely, leaking
                # every resource already opened with torque still on.
                if driver_connected and self._driver is not None:
                    # Wake may have left the neck held at full gain; soft-release it
                    # BEFORE the driver.disconnect() below cuts torque, or the head
                    # snaps down — the exact hazard the park exists to prevent.
                    # _park_neck() itself absorbs a further Ctrl+C.
                    with contextlib.suppress(Exception):
                        self._park_neck()
                if self._mic is not None:
                    with contextlib.suppress(Exception):
                        self._mic.close()  # idempotent even if open never landed
                if self._camera is not None:
                    with contextlib.suppress(Exception):
                        self._camera.close()  # idempotent even if open never landed
                if self._speaker is not None:
                    with contextlib.suppress(Exception):
                        self._speaker.close()  # idempotent even if open never landed
                if self._display is not None:
                    with contextlib.suppress(Exception):
                        self._display.disconnect()  # idempotent even if connect never landed
                if driver_connected and self._driver is not None:
                    with contextlib.suppress(Exception):
                        self._driver.disconnect()
                raise  # re-raises KeyboardInterrupt too
            return self

    def disconnect(self, *, park: bool = True) -> None:
        """Park the robot, then close the mic, camera, speaker, face-display, and/or driver. Safe when idle.

        Parks first (skipped when idle): with *park* true, eases the legs to
        neutral via :meth:`return_to_neutral`, then, regardless of *park*,
        soft-releases the neck via :meth:`_park_neck` — this is a
        gain-lowering ramp, not a motion command, so it is safe (and
        desirable) even right after an exception: it stops the head dropping
        on torque-off. Pass ``park=False`` to skip only the leg return — used
        by :meth:`__exit__` after an exception, where streaming more motion
        commands could mask the error / be unsafe on a robot that may already
        be in a bad state.

        Then closes the mic, then the camera (which stops its background frame
        drain before releasing ``cv2.VideoCapture`` — see
        :meth:`~palmimo_sdk.io.camera.HeadCamera.close`), closes the speaker,
        returns the display to its neutral IDLE face and closes it, then closes
        the driver. Delegates to each unconditionally (the resource
        ``close``/``disconnect``\\ s are idempotent); we must not gate on
        ``is_connected`` here, or a half-open resource (e.g. USB yanked) would
        never get cleaned up.

        The whole body — park, every peripheral close, and the driver
        disconnect that actually cuts torque — runs under one
        :func:`_deferred_interrupts` block: each peripheral close is wrapped
        in its own ``suppress(Exception)`` so a flaky one never blocks the
        rest, but that does NOT catch :class:`KeyboardInterrupt`, so a Ctrl+C
        landing anywhere in the sequence — including mid-``camera.close()``'s
        frame drain — would otherwise escape and skip the torque-off. Every
        step additionally goes through ``_step``, which is the fallback for
        when :func:`_deferred_interrupts` is a no-op (off the main thread, or
        on an interpreter that refuses handler installation): it covers the
        whole sequence rather than the leg return alone, and it remembers the
        interrupt instead of dropping it — see below.

        A :meth:`connect` in progress on another thread is waited for first
        (see :meth:`connect`); that wait has no bound, and on the main thread
        Ctrl+C (SIGINT) does not cut it short. Other signals are not held off
        here; a caller that turns SIGTERM into an exception should hold it off
        around the call, as :func:`~palmimo_sdk.shutdown.park` does, or the
        wait can end with nothing parked while the other thread's
        :meth:`connect` goes on to arm the robot.

        On a connected robot this takes ~2.5s+ (the 14-step neck release ramp
        alone is ~2.5s at :data:`_NECK_RELEASE_STEP_S`; ``park=True`` adds the
        leg return on top) — callers on a tight shutdown budget (signal
        handlers, service stop timeouts) must allow for it, since a hard kill
        mid-ramp cuts torque at a low gain.

        A ``BaseException`` raised by any step — a ``KeyboardInterrupt`` from a
        mashed Ctrl+C landing in a peripheral close — does not end the teardown
        early: the remaining steps still run, the driver disconnect still cuts
        torque, and only then is it re-raised. This mirrors :meth:`connect`'s
        ``BaseException`` rollback, and for the same reason: an interrupt is not
        an ``Exception``, so guarding the steps against ``Exception`` alone let
        it escape with the peripherals half-closed and the servos still
        energised — the inverted outcome.

        Raises:
            BaseException: Whatever a teardown step raised that was not an
                ``Exception`` (in practice ``KeyboardInterrupt``), re-raised
                after the torque-off. The first one wins if several arrive.
        """
        interrupt: BaseException | None = None

        def _step(action: Callable[[], object]) -> None:
            """Run one teardown step: drop an ``Exception``, remember a ``BaseException``."""
            nonlocal interrupt
            try:
                action()
            except Exception:
                pass
            except BaseException as exc:
                if interrupt is None:
                    interrupt = exc

        with _deferred_interrupts(), self._lifecycle_lock:
            self._disconnecting = True
            self._disconnect_count += 1
            try:
                if self.is_connected:
                    if park:
                        _step(self.return_to_neutral)
                    _step(self._park_neck)
                if self._mic is not None:
                    _step(self._mic.close)
                if self._camera is not None:
                    _step(self._camera.close)
                if self._speaker is not None:
                    _step(self._speaker.close)
                if self._display is not None:
                    _step(self._display.idle)
                    _step(self._display.disconnect)
                try:
                    if self._driver is not None:
                        self._driver.disconnect()
                finally:
                    _step(self._flush_recorder)
                    # Per-axis tuning tracking is connection-scoped (see connect()).
                    self._gesture_tuned = None
                    self._neck_gesture_tuned = False
                    # Nothing is left to watch once the driver is gone -- reflect that in
                    # neck_thermal_state immediately rather than leaving the last reading
                    # (possibly HOT) visible until the next step() polls. poll(None) also
                    # releases neck_lock_active (see thermal.py): there is no driver left
                    # to write a centering command to.
                    self._thermal.poll(None)
                    self._engine.neck_hold_center = False
                    self._leg_safety.reset()
            finally:
                self._disconnecting = False
        if interrupt is not None:
            raise interrupt

    def return_to_neutral(
        self,
        max_steps: int = 120,
        settle_ticks: int = 2,
        *,
        duration: float | None = None,
        _cancel_snapshot: int | None = None,
    ) -> None:
        """Bring all servos back to neutral.

        With *duration* (seconds), perform a software glide: read current
        positions and interpolate every joint to center over *duration* with a
        raised cosine, writing each frame at the control rate. This needs a
        connected driver that supports ``read_positions`` and — unlike a
        profile-velocity glide — never snaps if the bus is flaky, giving the
        smooth, controlled return real hardware wants.

        Without *duration* (the default), ease back by advancing control cycles
        until every joint has settled within *settle_ticks* of center, or
        *max_steps* is reached (a safety cap). Looping to convergence — rather
        than a fixed step count — keeps this robust to changes in the engine's
        idle-smoothing rate. This path works compute-only (no driver needed).

        The timed glide is watched by the overload and rail guards, which only
        record a trip, under ``"return_to_neutral"`` (see :meth:`_watch_glide`).

        "Neutral" here is per-joint: raw servo neutral everywhere except the
        neck pitch, whose front is the engine's rest-trimmed center (see
        :meth:`MotionEngine.neck_pitch_center`).

        *_cancel_snapshot* is internal — used only by :meth:`perform_dance` to
        make its own glide-home cancellable via the counter+snapshot scheme
        documented on :meth:`cancel`. ``None`` (the default, and every public
        caller) means this call is not cancellable, matching this method's
        long-standing behavior.
        """
        # Validate before stop() so a bad duration can't leave the engine idled.
        if duration is not None and duration <= 0:
            raise ValueError("duration must be positive.")
        self.stop()
        # Motion is now IDLE — release any gesture / neck-gesture tuning before
        # the glide (the timed path drives the driver directly and never calls
        # step()).
        self._sync_gesture_tuning()
        self._sync_neck_gesture_tuning()
        if duration is not None:
            self._timed_return_to_neutral(duration, _cancel_snapshot)
            return
        targets = self._neutral_targets()
        for _ in range(max_steps):
            if _cancel_snapshot is not None:
                self._check_cancelled(_cancel_snapshot)
            pos = self.step()
            if all(abs(tick - targets[name]) <= settle_ticks for name, tick in pos.items()):
                break

    def _neutral_targets(self) -> dict[str, int]:
        """Per-joint neutral pose: raw neutral except the rest-trimmed neck pitch."""
        targets = dict.fromkeys(self._engine.get_positions(), MotionEngine.NEUTRAL)
        targets["neck_pitch1"] = self._engine.neck_pitch_center()
        return targets

    def wake(self, duration: float = 1.5, start_gain: int = _WAKE_START_GAIN) -> None:
        """Wake from limp: glide from the current pose to neutral while ramping
        Position_P_Gain from *start_gain* up to the default, so the robot softly
        firms up and rises instead of snapping to a stiff neutral.

        :meth:`connect` already runs this automatically once every resource is
        open (unless the facade was built with ``auto_wake=False``); call it
        directly only for a custom *duration* / *start_gain*, or to re-wake
        without a full reconnect.

        When the head droops more than ``_NECK_UNHOOK_MIN_DROOP`` ticks below
        its target, its shade may be caught on the torso plate edge, and
        gliding every joint together would push it into the edge until the
        neck latches Overload. The neck then rises first and alone, the legs
        held where they lie at *start_gain*: ``neck_pitch2`` pushes the head
        forward until it reads clear of the edge, then the neck glides straight
        to its targets. This adds about 3-4 s before the glide. If
        ``neck_pitch2`` cannot get forward, or ``neck_pitch1`` still droops
        past ``_NECK_UNHOOK_MIN_DROOP`` after the lift, the head did not clear
        the plate, and the wake stops before the legs rise.

        Falls back to a plain glide if the driver can't ramp gain, and to a single
        neutral command if it can't sense position.

        Raises:
            RuntimeError: If a sensing driver cannot read the present position
                of some motors after retrying. The message names them, and the
                driver has not been written to -- not even a gain -- because
                gliding from a guessed pose would snap those joints.
            WakeAbortedError: If a neck servo latches a new hardware error
                while the neck rises first, or the head is still caught after
                it. Every goal has been rewritten to
                the pose read at that moment, and the legs have not risen.

        Writes the driver directly, without going through :meth:`step` --
        outside the neck thermal guard's reach (see :attr:`neck_lock_active`).
        That is safe here: the guard exists to stop the neck being commanded
        to a held-out pose while hot, and this glide moves the neck toward
        center, apart from the brief forward push that unhooks it.

        The leg overload and rail guards watch the glide and only record a
        trip, under ``"wake"`` (see :meth:`_watch_glide`).
        """
        driver = self._driver
        if driver is None or not driver.is_connected:
            return
        if duration <= 0:
            raise ValueError("duration must be positive.")
        self.stop()
        # The ramp takes over a soft-returning arm; a release here would snap it to full gain first.
        self._take_soft_return()
        targets = self._neutral_targets()
        pose = self._read_pose(driver)
        if pose is None:  # driver can't sense position — fall back to a single neutral command
            self._write_goal(driver, targets)
            self._seed_engine_pose(targets)
            return
        if pose.unread:
            raise RuntimeError(
                "wake() could not read the present position of: "
                + ", ".join(pose.unread)
                + ". Nothing was written; check the bus and power, then retry."
            )
        current = pose.positions
        has_gain = hasattr(driver, "set_position_p_gain")
        # Only the legs ramp up from the soft start_gain — the neck must stay
        # firm the whole time, or the head sags the moment we soften it (the
        # neck can't hold the head's weight at low P-gain). Keeping the neck at
        # full gain is what stops the "drop on wake" on a repeated run where the
        # head was already held up at neutral.
        legs = [n for n in current if n not in _NECK_MOTORS]
        neck = [n for n in current if n in _NECK_MOTORS]
        if has_gain and neck:
            with contextlib.suppress(Exception):
                self._write_gain(driver, _WAKE_FULL_GAIN, motors=neck)
        if self._neck_needs_unhook(current, targets):
            if has_gain:
                try:
                    self._write_gain(driver, start_gain, motors=legs)
                except Exception:
                    has_gain = False
            current = self._unhook_neck(driver, current, targets)
        steps = max(1, round(duration * self._fps))
        start = time.perf_counter()
        for s in range(1, steps + 1):
            f = 0.5 * (1.0 - math.cos(math.pi * s / steps))  # 0 -> 1, eased
            self._watch_glide(driver, "wake")
            if has_gain:
                try:
                    self._write_gain(driver, int(start_gain + (_WAKE_FULL_GAIN - start_gain) * f), motors=legs)
                except Exception:
                    has_gain = False  # driver can't ramp gain — keep gliding
            frame = {n: round(p + (targets.get(n, MotionEngine.NEUTRAL) - p) * f) for n, p in current.items()}
            self._write_goal(driver, frame)
            self._sleep_to_frame(start, s)
        if has_gain:
            with contextlib.suppress(Exception):
                self._write_gain(driver, None)  # land exactly on the default gain
        self._seed_engine_pose(targets)

    def _sleep_to_frame(self, start: float, frame: int) -> None:
        """Sleep until glide *frame* is due, counted from *start* at the control rate.

        Against a deadline, as :meth:`_pace` does, so the guard's bus read in each
        frame does not stretch the glide past its duration.
        """
        remaining = start + frame / self._fps - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)

    def _watch_glide(self, driver: ServoDriver, name: str) -> None:
        """Judge the leg guards once during a glide that writes the driver directly.

        Trips are recorded under *name* and nothing reacts: the glide is already
        heading for neutral, and a leg that was the raised arm lands and takes
        weight on the way, so every leg is judged on the leg channel, as
        :meth:`step` judges it once the gesture has ended. A soft-returning arm
        from an earlier trip is still let go once it is home. The sweep also
        goes to the flight recorder, under *name*.
        """
        self._leg_safety.poll(driver, Motion.IDLE, (), glide=name)
        sweep = self._leg_safety.take_sweep()
        ride = self._flight_ride
        if ride is not None and ride.poll(driver, name, sweep, None, self._last_goal) and not self._disconnecting:
            self._flush_recorder()
        tuned = self._gesture_tuned
        if tuned is not None and tuned[0] == "soft_return":
            self._sync_gesture_tuning()

    @staticmethod
    def _neck_needs_unhook(current: dict[str, int], targets: dict[str, int]) -> bool:
        """Whether the head droops far enough below its target to be caught on the plate edge."""
        if any(name not in current for name in _NECK_MOTORS):
            return False
        return current["neck_pitch1"] - targets["neck_pitch1"] > _NECK_UNHOOK_MIN_DROOP

    def _unhook_neck(self, driver: ServoDriver, current: dict[str, int], targets: dict[str, int]) -> dict[str, int]:
        """Lift the neck alone while the legs hold, then check that the head cleared the plate.

        1. Push ``neck_pitch2`` forward, ``neck_pitch1`` held, until it reads
           ``_NECK_UNHOOK_CLEAR`` ticks past its start: the shade is then off the edge.
        2. Glide the neck straight from there to its targets, and hold.

        Returns:
            dict[str, int]: *current* with the neck at its targets, the pose
            the leg glide then starts from.

        Raises:
            WakeAbortedError: A neck servo latched a new hardware error,
                ``neck_pitch2`` did not get forward within
                ``_NECK_UNHOOK_TIMEOUT_S``, or ``neck_pitch1`` still droops
                after the lift.
        """
        watch = _NeckLatchWatch(driver)
        last = dict(current)
        frames = 0

        def write(neck: dict[str, int]) -> None:
            nonlocal frames
            if frames % _NECK_UNHOOK_GUARD_FRAMES == 0:
                self._abort_unhook_on_latch(driver, watch, last)
            frames += 1
            frame = {**current, **neck}
            self._write_goal(driver, frame)
            last.update(frame)
            time.sleep(1.0 / self._fps)

        start = {name: current[name] for name in _NECK_MOTORS}
        forward = min(SAFE_MAX_TICK, start["neck_pitch2"] + _NECK_UNHOOK_TICKS)
        unhooked = {**start, "neck_pitch2": forward}
        goal = {name: targets[name] for name in _NECK_MOTORS}
        cleared_at = min(forward, start["neck_pitch2"] + _NECK_UNHOOK_CLEAR)
        fractions = _eased_fractions(_NECK_UNHOOK_S, self._fps)
        for frame in range(max(len(fractions), round(_NECK_UNHOOK_TIMEOUT_S * self._fps)) + 1):
            f = fractions[frame] if frame < len(fractions) else 1.0
            write({name: round(start[name] + (unhooked[name] - start[name]) * f) for name in start})
            pose = self._read_pose(driver, ("neck_pitch2",))
            at = None if pose is None else pose.positions.get("neck_pitch2")
            if at is not None and at >= cleared_at:
                break
        else:
            self._abort_unhook(
                driver,
                last,
                WakeAbortedError(
                    f"wake() stopped lifting the head: neck_pitch2 got only to {at}"
                    f" (needed {cleared_at}) while pushing the head off the torso plate."
                    " Free it by hand, then retry."
                ),
            )
        for f in _eased_fractions(_NECK_LIFT_S, self._fps):
            write({name: round(unhooked[name] + (goal[name] - unhooked[name]) * f) for name in start})
        for _ in range(max(1, round(_NECK_LIFT_HOLD_S * self._fps))):
            write(goal)
        self._abort_unhook_on_latch(driver, watch, last)
        pose = self._read_pose(driver, _NECK_MOTORS)
        reached = None if pose is None else pose.positions.get("neck_pitch1")
        if reached is not None and reached - goal["neck_pitch1"] > _NECK_UNHOOK_MIN_DROOP:
            self._abort_unhook(
                driver,
                last,
                WakeAbortedError(
                    f"wake() stopped lifting the head: neck_pitch1 reached only {reached}"
                    f" (target {goal['neck_pitch1']}), so the head is still caught on the"
                    " torso plate. Free it by hand, then retry."
                ),
            )
        return {**current, **goal}

    def _abort_unhook_on_latch(self, driver: ServoDriver, watch: _NeckLatchWatch, last: dict[str, int]) -> None:
        """Abort the lift if a neck servo latched a new hardware error."""
        latched = watch.new_latches()
        if latched:
            self._abort_unhook(
                driver,
                last,
                WakeAbortedError(
                    "wake() stopped lifting the head: hardware error latched on "
                    + ", ".join(f"{name} (0x{bits:02x})" for name, bits in latched.items())
                    + ". Power-cycle the robot to clear it.",
                    latched,
                ),
            )

    def _abort_unhook(self, driver: ServoDriver, last: dict[str, int], error: WakeAbortedError) -> NoReturn:
        """Relieve every goal onto the read pose, then raise *error*.

        A stalled joint is pushed by the gap between its goal and its position,
        so standing goals keep the other joints straining. A joint the read
        misses keeps its last goal.
        """
        relief = dict(last)
        with contextlib.suppress(Exception):
            pose = self._read_pose(driver)
            present = {} if pose is None else pose.positions
            relief = {name: present.get(name, tick) for name, tick in last.items()}
            self._write_goal(driver, relief)
        # The next step() then moves from the relieved pose instead of snapping from a stale one.
        self._seed_engine_pose(relief)
        raise error

    def _sleep_thermal_locked(self, driver: ServoDriver) -> None:
        """Locked (see :attr:`neck_lock_active`) :meth:`sleep` path: settle the legs, then park the
        neck immediately instead of waiting out the usual multi-second hold at full gain first --
        a locked neck needs relief now.
        """
        self.return_to_neutral()  # step()'s own thermal handling holds the neck centered meanwhile
        with contextlib.suppress(Exception):
            self._park_neck()
        with contextlib.suppress(Exception):
            self._settle_neck_goal(driver, self.positions)

    def sleep(self, duration: float = 1.5, end_gain: int = _WAKE_START_GAIN) -> None:
        """Settle to neutral and go limp, the inverse of :meth:`wake`.

        Glides the legs to the neutral pose while ramping their
        Position_P_Gain *down* to *end_gain* -- which defaults to where
        :meth:`wake` starts, so the two meet -- then soft-releases the neck so
        the head eases down instead of staying held up. The robot ends
        compliant rather than dead: torque stays on at *end_gain*, which is
        what makes :meth:`wake` reversible. The default is the only value the
        legs have been observed to hold the body at; below it they are on their
        own weight, so *end_gain* must be positive and no higher than the
        default running gain.

        What the neck ends up **commanded** to is the delicate part, because
        :meth:`_park_neck` then walks its gain down until the head rests on the
        top plate. A goal left where the head no longer is becomes a stored
        error, and the next write that raises the gain -- :meth:`wake`, a wave's
        global tuning, :meth:`set_p_gain` -- releases it as a jolt. So the glide
        holds the neck where it already is, and once the head has settled its
        goal is rewritten to the pose it actually reached. That second write
        moves nothing (the gain is ~0 by then); it exists to leave the error at
        zero for whoever raises the gain next.

        Peripherals are deliberately untouched. Unlike :meth:`disconnect`, the
        mic and camera stay open, so a sleeping robot can still be spoken to.

        Degrades rather than skipping the point: a driver that can't sense
        position, or that cannot read some motor after retrying (logged by
        name), still gets the gain ramp and the neck release (only the glide
        needs feedback), and one that can't ramp gain still gets the glide.

        While :attr:`neck_lock_active` is ``True``, the multi-second
        hold-current-pose glide below is skipped entirely: the neck needs
        relief now, not after another ``duration`` seconds at temperature.
        See :meth:`_sleep_thermal_locked`.

        The overload and rail guards watch the glide and only record a trip,
        under ``"sleep"``: the ramp is already taking every leg limp.
        """
        driver = self._driver
        if driver is None or not driver.is_connected:
            return
        if duration <= 0:
            raise ValueError("duration must be positive.")
        if not 0 < end_gain <= _WAKE_FULL_GAIN:
            raise ValueError(f"end_gain must be in (0, {_WAKE_FULL_GAIN}]; got {end_gain}.")
        self.stop()
        if self._thermal.neck_lock_active:
            self._sleep_thermal_locked(driver)
            return
        # Motion is now IDLE — release any gesture / neck-gesture tuning before
        # the glide, exactly as return_to_neutral does: this path drives the
        # driver directly and never calls step(), so nothing else would. Left
        # applied, _gesture_tuned also stays stale, and the first step() after
        # waking restores the default gain on a neck this method just walked
        # down to limp.
        self._sync_gesture_tuning()
        self._sync_neck_gesture_tuning()
        targets = self._neutral_targets()
        pose = self._read_pose(driver)
        current: dict[str, int] = {}  # empty: no glide, but everything else still runs
        if pose is not None:
            if pose.unread:
                logger.warning("sleep() skips the glide; no position read from: %s", ", ".join(pose.unread))
            else:
                current = pose.positions
        has_gain = hasattr(driver, "set_position_p_gain")
        # Legs only, exactly as wake() does: the neck is softened afterwards by
        # _park_neck's own ramp, which is shaped to let the head down gently.
        # Softening it on this ramp instead would drop the head mid-glide.
        # Named from the neutral targets, not from the sensed pose, so the ramp
        # is still legs-only when position feedback is unavailable. Ramping the
        # neck down here too would leave _park_neck's ladder starting *above*
        # it, jolting the head up before letting it down.
        legs = [n for n in targets if n not in _NECK_MOTORS]
        # A soft-returning arm ramps from its own low gain: starting it with
        # the other legs would snap an arm that is still held to full stiffness.
        soft_arm = self._take_soft_return()
        firm = [n for n in legs if n not in soft_arm]
        start_gain = self._present_leg_gain(firm)
        # Every frame carries the neck at its present pose rather than easing it
        # to neutral. Dropping the keys instead would not leave it alone: a
        # driver backfills an unnamed motor with NEUTRAL, which is the head-up
        # goal this is here to avoid, arrived at in one step instead of a glide.
        steps = max(1, round(duration * self._fps))
        start = time.perf_counter()
        landed = dict(current)
        try:
            for s in range(1, steps + 1):
                f = 0.5 * (1.0 - math.cos(math.pi * s / steps))  # 0 -> 1, eased
                self._watch_glide(driver, "sleep")
                if has_gain:
                    try:
                        self._write_gain(driver, int(start_gain + (end_gain - start_gain) * f), motors=firm)
                        if soft_arm:
                            self._write_gain(
                                driver, int(SOFT_RETURN_GAIN + (end_gain - SOFT_RETURN_GAIN) * f), motors=soft_arm
                            )
                    except Exception:
                        has_gain = False  # driver can't ramp gain — keep gliding
                if not current:
                    continue  # no feedback to interpolate from; the ramp above is the whole job
                frame = {
                    n: (round(p + (targets.get(n, MotionEngine.NEUTRAL) - p) * f) if n in legs else p)
                    for n, p in current.items()
                }
                self._write_goal(driver, frame)
                # Only after the write returns: sync_write raises with nothing
                # applied, so a frame that failed is not a pose the robot reached.
                landed = frame
                self._sleep_to_frame(start, s)
        finally:
            # However the loop ended. Each step is suppressed separately: this
            # runs on the EIO path it exists for, where the gain writes are
            # failing too, and an exception raised here would replace the
            # original one *and* skip the soft release.
            self._seed_engine_pose(landed)
            with contextlib.suppress(Exception):
                self._park_neck()
            with contextlib.suppress(Exception):
                self._settle_neck_goal(driver, landed)

    def _present_leg_gain(self, legs: list[str] | None) -> int:
        """Where the leg gain ramp should start: whatever the legs are at now.

        Assuming the default would snap the body up before walking it down --
        a second :meth:`sleep`, or one after :meth:`set_p_gain`, starts from a
        low gain with the legs already sagged under the body's weight. Falls
        back to the default gain when the driver cannot read it back.
        """
        driver = self._driver
        if driver is None or not hasattr(driver, "read_position_p_gain"):
            return _WAKE_FULL_GAIN
        try:
            live = driver.read_position_p_gain()
        except Exception:
            return _WAKE_FULL_GAIN
        wanted = [v for n, v in live.items() if legs is None or n in legs]
        if not wanted:
            return _WAKE_FULL_GAIN
        # The highest of them: starting below where a leg actually sits would
        # drop that leg at the first write of the ramp. Bounded by the default
        # so a stray reading cannot make the ramp start above running stiffness.
        return min(max(wanted), _WAKE_FULL_GAIN)

    def _settle_neck_goal(self, driver: ServoDriver, base: dict[str, int]) -> None:
        """Rewrite the neck's goal to the pose the head actually came to rest at.

        :meth:`_park_neck` lets the head down onto the top plate, which leaves
        the goal it was holding metres away in tick terms. Nothing acts on that
        while the gain is ~0 -- but :meth:`wake` raises the neck gain *before*
        it writes a position, and a wave's tuning raises every motor's gain at
        once, so the stored error comes out as a jolt at the worst moment. A
        write here moves nothing and costs one frame; it just makes the error
        zero for whoever raises the gain next.
        """
        if not base:
            return  # nothing was glided, so there is no leg goal to preserve
        pose = self._read_pose(driver, [n for n in self._engine.get_positions() if n in _NECK_MOTORS])
        if pose is None or pose.unread or not pose.positions:
            return
        neck = pose.positions
        # Carries *base* -- the last frame the glide landed -- alongside the
        # neck, because write_positions backfills an unnamed motor with NEUTRAL:
        # writing the neck alone would re-command every leg.
        self._write_goal(driver, {**base, **neck})
        self._engine.set_neck_positions(neck)

    def _read_pose(self, driver: ServoDriver, motors: Sequence[str] | None = None) -> _PoseRead | None:
        """Read the present position of *motors* (default: every motor), per motor.

        Reads through :func:`_read_answered_on`, so one silent motor does not
        leave the motors behind it unread.

        Returns:
            _PoseRead | None: The positions read and the motors still unread, or
            ``None`` when the driver cannot report positions at all -- a
            capability gap, not a fault.
        """
        wanted = list(self._engine.get_positions() if motors is None else motors)
        if hasattr(driver, "read_positions_span"):  # optional: duck-typed drivers may lack it
            try:
                positions = _read_answered_on(driver, wanted)
            except NotImplementedError:
                pass
            else:
                return _PoseRead(positions, tuple(n for n in wanted if n not in positions))
        try:
            raw = driver.read_positions()
        except NotImplementedError:
            return None
        positions = {n: raw[n] for n in wanted if n in raw}
        return _PoseRead(positions, tuple(n for n in wanted if n not in positions))

    def _timed_return_to_neutral(self, duration: float, cancel_snapshot: int | None = None) -> None:
        """Software glide straight to the driver, bypassing :meth:`step` (see :meth:`return_to_neutral`).

        Outside the neck thermal guard's reach (see :attr:`neck_lock_active`)
        like :meth:`wake` -- safe for the same reason: this glide only ever
        moves the neck toward its neutral target, never away from it. The
        overload and rail guards do watch it, through :meth:`_watch_glide`.

        Args:
            duration (float): Glide time in seconds.
            cancel_snapshot (int, optional): Cancellation snapshot, see :meth:`cancel`.
        """
        if self._driver is None or not self._driver.is_connected:
            raise RuntimeError("Timed return-to-neutral needs a connected driver.")
        targets = self._neutral_targets()
        pose = self._read_pose(self._driver)
        if pose is None:
            raise NotImplementedError("The driver cannot report present positions.")
        if pose.unread:
            raise RuntimeError(
                "return_to_neutral(duration=...) could not read the present position of: "
                + ", ".join(pose.unread)
                + ". Nothing was written; check the bus and power, then retry."
            )
        current = pose.positions
        # Software glide: interpolate every joint from its current tick to its
        # neutral target over *duration*, writing each frame at the control
        # rate. This eases in via raised cosine and — unlike a profile-velocity
        # glide — never snaps if the bus is flaky, mirroring the current-survey
        # scripts' glide_to.
        steps = max(1, round(duration * self._fps))
        start = time.perf_counter()
        for s in range(1, steps + 1):
            if cancel_snapshot is not None:
                self._check_cancelled(cancel_snapshot)
            f = 0.5 * (1.0 - math.cos(math.pi * s / steps))  # 0 -> 1, eased
            self._watch_glide(self._driver, "return_to_neutral")
            frame = {n: round(p + (targets.get(n, MotionEngine.NEUTRAL) - p) * f) for n, p in current.items()}
            self._write_goal(self._driver, frame)
            self._sleep_to_frame(start, s)
        # Seed the engine from the real pose so the first motion interpolates
        # from it instead of stale internal state.
        self._seed_engine_pose(targets)

    def _seed_engine_pose(self, positions: dict[str, int]) -> None:
        """Seed the engine's leg AND neck state after driving servos directly.

        Legs alone are not enough: a neck gesture captures its blend start
        from the engine's neck state, so a stale neck (e.g. after the timed
        neutral glide moved the head on hardware) would make the first
        gesture snap by the rest-trim offset before blending back.
        """
        self._engine.set_leg_positions(positions)
        self._engine.set_neck_positions(positions)

    def _park_neck(self) -> None:
        """Soft-release the neck so torque-off doesn't jolt the head.

        Steps the neck's Position_P_Gain down so the head eases from its held pose
        to a near-limp hold; the disconnect then cuts torque with almost no stored
        holding force to release (measured release jolt ~0 ticks). Adaptive — no
        fixed rest pose to maintain. Best-effort: skipped if the driver can't set
        per-motor gains. Runs under :func:`_deferred_interrupts`, so a shutdown
        Ctrl+C — however many times it is pressed — can neither abort the ramp
        nor rush it through its dwells.

        Leaves the gain low for whatever follows, and does not restore it —
        :meth:`connect` re-applies the default gain, :meth:`wake` ramps back up.
        Callers that stay live afterwards (:meth:`sleep`) must have left the
        neck's goal position at the pose it is actually holding: the stored
        error a mismatched goal leaves is what the next gain write snaps the
        head up out of. On the :meth:`disconnect` path torque is cut straight
        after, so nothing is left to act on it.
        """
        driver = self._driver
        if driver is None or not driver.is_connected or not hasattr(driver, "set_position_p_gain"):
            return
        # A neck axis limp() left at zero gain holds a stale goal, and the ramp's
        # first step would snap it there. Re-read it now: if it answers, hold it
        # where it is and park it; if not, it is skipped (it is already limp).
        with _deferred_interrupts():
            stale = [motor for motor in _NECK_MOTORS if motor in self._limp_left]
            if stale:
                with contextlib.suppress(Exception):
                    found = self._holdable(self._read_answered(stale))
                    if found:
                        self._restore_from_limp(driver, found, restore_gain=False)
                        self._limp_left -= found.keys()
            neck = [motor for motor in _NECK_MOTORS if motor not in self._limp_left]
            if not neck:
                return
            for gain in _NECK_RELEASE_GAINS:
                try:
                    self._write_gain(driver, gain, motors=neck)
                    time.sleep(_NECK_RELEASE_STEP_S)
                except (NotImplementedError, TypeError):
                    return  # driver can't set per-motor gains (no capability or no motors=) — skip
                except KeyboardInterrupt:
                    continue  # unreachable while the guard above holds; fallback for its documented no-op case

    def __enter__(self) -> Palmimo:
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # disconnect() parks before closing: a clean exit parks fully (ease to
        # neutral, then soft-release the neck); after an exception only the
        # neck soft-release runs (park=False skips the leg return — streaming
        # more motion commands after an exception could mask it / be unsafe).
        # Best-effort: a disconnect error must never replace the original
        # exception propagating out of the with-block.
        #
        # An interrupt during the teardown reaches the caller only on a clean
        # exit. disconnect() re-raises it after the torque-off either way, so
        # the servos are released regardless; what differs is who gets told.
        # On a clean exit, telling them is right -- the user pressed Ctrl+C and
        # a stop that says nothing trains people to press it again. When the
        # block was already raising, it is not: replacing that exception would
        # silently skip a caller's `except SomeError:` recovery path, and the
        # fault they were handling would survive only as __context__.
        if exc_type is None:
            with contextlib.suppress(Exception):
                self.disconnect(park=True)
            return
        with contextlib.suppress(BaseException):
            self.disconnect(park=False)

    # ================================================================
    # MOTION COMMANDS
    # ================================================================

    def _request_motion(self, motion: Motion) -> bool:
        """Set the engine's motion -- the single choke point every command method
        (and ``set_motion()`` / ``play()``) goes through, so the neck thermal
        guard only has to intercept here. A NOD/HEAD_SHAKE request is
        downgraded to IDLE while :attr:`neck_lock_active` is ``True``: those
        gestures move the neck regardless of what ``look()`` is holding, so
        the guard's own lockout (which forces the neck to center in
        :meth:`step`) would otherwise still let the neck move.

        Returns:
            bool: ``True`` if *motion* was applied as requested; ``False`` if it was
                downgraded to IDLE by the thermal guard instead.
        """
        if motion in NECK_GESTURES and self._thermal.neck_lock_active:
            self._engine.motion = Motion.IDLE
            return False
        self._engine.motion = motion
        return True

    def forward(self) -> None:
        """Start walking forward."""
        self._request_motion(Motion.FORWARD)

    def backward(self) -> None:
        """Start walking backward."""
        self._request_motion(Motion.BACKWARD)

    def strafe_left(self) -> None:
        """Start strafing left."""
        self._request_motion(Motion.STRAFE_LEFT)

    def strafe_right(self) -> None:
        """Start strafing right."""
        self._request_motion(Motion.STRAFE_RIGHT)

    def rotate_left(self) -> None:
        """Rotate body counter-clockwise (viewed from above)."""
        self._request_motion(Motion.ROTATE_LEFT)

    def rotate_right(self) -> None:
        """Rotate body clockwise (viewed from above)."""
        self._request_motion(Motion.ROTATE_RIGHT)

    def dance(self) -> None:
        """Start the dance motion (body sway)."""
        self._request_motion(Motion.DANCE)

    def body_tilt(self) -> None:
        """Tilt the body side to side (curious expression)."""
        self._request_motion(Motion.BODY_TILT)

    def pushup(self) -> None:
        """Do push-ups (raise and lower the body)."""
        self._request_motion(Motion.PUSHUP)

    def wave(self) -> None:
        """Wave the front-right leg (greeting gesture)."""
        # Pin the leg so a bare wave() is always front-right, even right after a
        # wave_left() / play(("wave_left", …)) left wave_leg on the left.
        self._engine.wave_leg = self._WAVE_LEG_FOR["wave"]
        self._request_motion(Motion.WAVE)

    def wave_both(self) -> None:
        """Wave BOTH front legs at once (two-handed greeting).

        Builds the "beg" stance first (middle feet forward = tip margin, small
        lean back, nose-up) so the mid/rear quad keeps the robot stable while
        both front legs lift — see :meth:`MotionEngine._apply_wave_both`.
        Defaults are the analyzed stable zone; open up via the ``wave_both_*``
        knobs after checking tip margin on hardware.
        """
        self._request_motion(Motion.WAVE_BOTH)

    def clap(self) -> None:
        """Clap the two front feet together (never touching) on the beg stance.

        Hands rise to ``clap_height`` and swing together/apart ``clap_count``
        times; the closest approach is ``clap_gap`` mm between foot centres —
        see :meth:`MotionEngine._apply_clap`. Shares the beg-stance knobs
        (``wave_both_lean`` / ``wave_both_noseup`` / ``wave_both_mid_forward``)
        with the two-handed wave.
        """
        self._request_motion(Motion.CLAP)

    def creep(self) -> None:
        """Slow creep gait (one leg at a time, very stable)."""
        self._request_motion(Motion.CREEP)

    def bow(self) -> None:
        """Bow once (greeting gesture): chest and head dip, hold, slow rise."""
        self._request_motion(Motion.BOW)

    def stretch(self) -> None:
        """Stretch once: wind-up crouch, rise tall on folded femurs, lower."""
        self._request_motion(Motion.STRETCH)

    def nod(self) -> bool:
        """Nod "yes" — the chin dips and returns twice (neck-only one-shot).

        Returns:
            bool: ``True`` if the nod was started; ``False`` if it was rejected because
                :attr:`neck_lock_active` is ``True``.
        """
        return self._request_motion(Motion.NOD)

    def head_shake(self) -> bool:
        """Shake the head "no" — sideways swings that taper off (neck-only one-shot).

        Returns:
            bool: ``True`` if the head-shake was started; ``False`` if it was rejected
                because :attr:`neck_lock_active` is ``True``.
        """
        return self._request_motion(Motion.HEAD_SHAKE)

    def stop(self) -> None:
        """Stop all motion and smoothly return to neutral."""
        self._request_motion(Motion.IDLE)

    def cancel(self) -> None:
        """Signal an in-flight :meth:`run` (or :meth:`perform_dance` /
        :meth:`play_realtime`) to abort at the next frame boundary, raising
        :class:`MotionCancelled` there.

        **The one facade method safe to call from a thread other than the
        one driving the robot** (the thread inside ``run()``/``step()``): it
        only increments a counter under a small lock and touches no other
        Palmimo state, so it cannot race the motion loop's own reads/writes.

        Contract: a ``cancel()`` delivered at any point between a paced
        method's entry and its return is guaranteed to raise
        :class:`MotionCancelled` inside that call; one delivered strictly
        before entry never carries over into it (each paced method snapshots
        the counter at entry and frame boundaries compare against that
        snapshot). A caller that dispatches the paced call onto ANOTHER
        thread has one residual window — a ``cancel()`` landing after
        dispatch but before the paced method's entry is ignored — closable
        via :meth:`_arm_cancel_scope` / :meth:`_disarm_cancel_scope` around
        the dispatch, which
        :meth:`~palmimo_sdk.agent.toolset.AgentToolSet.call` already does;
        a direct dispatcher that doesn't arm should treat its own cancel
        request as the authoritative outcome for reporting.
        """
        with self._cancel_lock:
            self._cancel_count += 1

    def _arm_cancel_scope(self) -> None:
        """Record the live cancel count as the "armed" baseline for the NEXT
        paced call's entry snapshot, closing the dispatch-to-entry cancel
        window described in :meth:`cancel`'s docstring.

        Intended for a caller that is about to hand a paced call (``run()`` /
        ``perform_dance()`` / ``play_realtime()``) off to another thread --
        e.g. :meth:`~palmimo_sdk.agent.toolset.AgentToolSet.call` right before
        ``asyncio.to_thread``-dispatching a tool's ``execute()``. Call this
        the instant before dispatch; a ``cancel()`` delivered anywhere from
        this call onward -- including before the worker thread has actually
        reached its paced method's own entry -- is then guaranteed to raise
        :class:`MotionCancelled` once that method starts pacing, because the
        armed value becomes that method's OWN entry snapshot (see
        :meth:`_take_cancel_snapshot`), not a fresh, later read of the live
        counter.

        Always pair with :meth:`_disarm_cancel_scope` in a ``finally``, or an
        armed-but-never-consumed scope (a tool that never reaches a paced
        call) leaks into whatever the NEXT dispatch does.
        """
        with self._cancel_lock:
            self._armed_snapshot = self._cancel_count

    def _disarm_cancel_scope(self) -> None:
        """Clear an armed scope set by :meth:`_arm_cancel_scope`.

        Idempotent, and safe to call even if the armed value was already
        consumed by :meth:`_take_cancel_snapshot` (it is simply reset to
        ``None`` again). Callers pair this with :meth:`_arm_cancel_scope` in
        a ``finally`` so an armed scope never bleeds into a later, unrelated
        dispatch.
        """
        with self._cancel_lock:
            self._armed_snapshot = None

    def _take_cancel_snapshot(self) -> int:
        """The entry snapshot a paced public method (``run()`` /
        ``perform_dance()`` / ``play_realtime()``) should take at its own
        entry, consuming an armed scope if one is pending.

        Under :attr:`_cancel_lock`: if :meth:`_arm_cancel_scope` armed a
        baseline that hasn't been consumed yet, this returns THAT value
        (and resets the armed slot to ``None`` -- an armed scope is consumed
        exactly once, by whichever paced call reaches entry first) instead
        of a fresh read of the live counter. Returning the (earlier) armed
        value rather than the live count is what makes a ``cancel()``
        delivered between arming and this call's entry count as "after
        entry" -- closing the window :meth:`cancel`'s docstring documents.
        With no armed scope pending, this is just ``self._cancel_count``,
        identical to every paced method's previous, unarmed behavior.
        """
        with self._cancel_lock:
            if self._armed_snapshot is not None:
                snapshot = self._armed_snapshot
                self._armed_snapshot = None
                return snapshot
            return self._cancel_count

    def _check_cancelled(self, cancel_snapshot: int) -> None:
        """Raise :class:`MotionCancelled` if :meth:`cancel` ran since *cancel_snapshot* was taken."""
        if self._cancel_count > cancel_snapshot:
            raise MotionCancelled("Palmimo.cancel() was called; motion aborted mid-run().")

    def cancel_checkpoint(self) -> int:
        """Entry point for a hand-rolled control loop (one that paces its own
        ``step()`` / ``run(steps=1)`` calls) to start participating in the
        :meth:`cancel` contract. Call once, at the top of the loop, and pass
        the returned value to :meth:`raise_if_cancelled` on every iteration.

        Delegates to :meth:`_take_cancel_snapshot`, so it follows the exact
        same rule every paced public method uses (and consumes an armed
        scope from :meth:`_arm_cancel_scope` the same way).
        """
        return self._take_cancel_snapshot()

    def raise_if_cancelled(self, checkpoint: int) -> None:
        """Raise :class:`MotionCancelled` if :meth:`cancel` ran since *checkpoint* (from :meth:`cancel_checkpoint`)."""
        self._check_cancelled(checkpoint)

    def _sleep_cancellable(self, seconds: float, cancel_snapshot: int) -> None:
        """Sleep *seconds*, but wake early and raise :class:`MotionCancelled` if cancelled.

        Used by :meth:`perform_dance`'s non-paced hold/glide sections so a
        ``cancel()`` lands within roughly one poll interval rather than only
        once the whole sleep finishes -- the same responsiveness
        :meth:`_pace` gives the paced sections.
        """
        deadline = time.perf_counter() + seconds
        while True:
            self._check_cancelled(cancel_snapshot)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return
            time.sleep(min(_CANCEL_POLL_INTERVAL_S, remaining))

    def set_motion(self, name: str) -> bool:
        """Set motion by string name.

        Args:
            name (str): A motion name accepted by the facade — see ``_MOTION_MAP`` for the
                full set (includes aliases like ``"tilt"`` / ``"push_up"`` /
                ``"stop"``). Case-insensitive; surrounding whitespace is stripped.

        Returns:
            bool: ``True`` if *name* was applied as requested; ``False`` if it names
                NOD/HEAD_SHAKE and was rejected because :attr:`neck_lock_active` is
                ``True`` (see :meth:`nod` / :meth:`head_shake`).

        Raises:
            ValueError: If *name* is not a recognized motion. The message lists the
                available names.
        """
        key = name.lower().strip()
        if key not in self._MOTION_MAP:
            available = ", ".join(sorted(self._MOTION_MAP.keys()))
            raise ValueError(f"Unknown motion {name!r}. Choose from: {available}")
        if key in self._WAVE_LEG_FOR:
            self._engine.wave_leg = self._WAVE_LEG_FOR[key]
        return self._request_motion(self._MOTION_MAP[key])

    # Wave tuning knobs (all runtime-settable). Descriptions, defaults and the
    # automatic per-axis servo tuning are documented in
    # doc/reference/api-reference.md › "Wave Gesture Tuning" — the single source of truth.
    # Kept out of these docstrings so the same text isn't maintained twice.
    @property
    def wave_speed(self) -> float:
        return self._engine.wave_speed

    @wave_speed.setter
    def wave_speed(self, value: float) -> None:
        self._engine.wave_speed = float(value)

    @property
    def wave_intro_speed(self) -> float:
        return self._engine.wave_intro_speed

    @wave_intro_speed.setter
    def wave_intro_speed(self, value: float) -> None:
        self._engine.wave_intro_speed = float(value)

    @property
    def wave_raise_speed(self) -> float:
        return self._engine.wave_raise_speed

    @wave_raise_speed.setter
    def wave_raise_speed(self, value: float) -> None:
        self._engine.wave_raise_speed = float(value)

    @property
    def wave_size(self) -> float:
        return self._engine.wave_size

    @wave_size.setter
    def wave_size(self, value: float) -> None:
        self._engine.wave_size = float(value)

    @property
    def wave_decay(self) -> float:
        return self._engine.wave_decay

    @wave_decay.setter
    def wave_decay(self, value: float) -> None:
        self._engine.wave_decay = float(value)

    @property
    def wave_count(self) -> int:
        return self._engine.wave_count

    @wave_count.setter
    def wave_count(self, value: int) -> None:
        self._engine.wave_count = int(value)

    @property
    def wave_period(self) -> float:
        return self._engine.wave_period

    @wave_period.setter
    def wave_period(self, value: float) -> None:
        self._engine.wave_period = float(value)

    @property
    def wave_dwell(self) -> float:
        return self._engine.wave_dwell

    @wave_dwell.setter
    def wave_dwell(self, value: float) -> None:
        self._engine.wave_dwell = float(value)

    # Nod / head-shake tuning knobs (all runtime-settable). Documented in
    # doc/reference/api-reference.md › "Nod / Head-Shake Gesture Tuning" — the single
    # source of truth, same policy as the wave knobs above.
    @property
    def nod_amp_deg(self) -> float:
        return self._engine.nod_amp_deg

    @nod_amp_deg.setter
    def nod_amp_deg(self, value: float) -> None:
        self._engine.nod_amp_deg = float(value)

    @property
    def nod_period(self) -> float:
        return self._engine.nod_period

    @nod_period.setter
    def nod_period(self, value: float) -> None:
        self._engine.nod_period = float(value)

    @property
    def nod_count(self) -> int:
        return self._engine.nod_count

    @nod_count.setter
    def nod_count(self, value: int) -> None:
        self._engine.nod_count = int(value)

    @property
    def nod_decay(self) -> float:
        return self._engine.nod_decay

    @nod_decay.setter
    def nod_decay(self, value: float) -> None:
        self._engine.nod_decay = float(value)

    @property
    def nod_first_down_scale(self) -> float:
        return self._engine.nod_first_down_scale

    @nod_first_down_scale.setter
    def nod_first_down_scale(self, value: float) -> None:
        self._engine.nod_first_down_scale = float(value)

    @property
    def neck_rest_pitch_deg(self) -> float:
        return self._engine.neck_rest_pitch_deg

    @neck_rest_pitch_deg.setter
    def neck_rest_pitch_deg(self, value: float) -> None:
        self._engine.neck_rest_pitch_deg = float(value)

    @property
    def shake_amp_deg(self) -> float:
        return self._engine.shake_amp_deg

    @shake_amp_deg.setter
    def shake_amp_deg(self, value: float) -> None:
        self._engine.shake_amp_deg = float(value)

    @property
    def shake_period(self) -> float:
        return self._engine.shake_period

    @shake_period.setter
    def shake_period(self, value: float) -> None:
        self._engine.shake_period = float(value)

    @property
    def shake_swings(self) -> int:
        return self._engine.shake_swings

    @shake_swings.setter
    def shake_swings(self, value: int) -> None:
        self._engine.shake_swings = int(value)

    @property
    def shake_decay(self) -> float:
        return self._engine.shake_decay

    @shake_decay.setter
    def shake_decay(self, value: float) -> None:
        self._engine.shake_decay = float(value)

    # Two-handed wave (wave_both) posture knobs — how far the body leans back and
    # pitches nose-up before both front legs lift. Tune for tip margin on HW.
    @property
    def wave_both_lean(self) -> float:
        return self._engine.wave_both_lean

    @wave_both_lean.setter
    def wave_both_lean(self, value: float) -> None:
        self._engine.wave_both_lean = float(value)

    @property
    def wave_both_noseup(self) -> float:
        return self._engine.wave_both_noseup

    @wave_both_noseup.setter
    def wave_both_noseup(self, value: float) -> None:
        self._engine.wave_both_noseup = float(value)

    @property
    def wave_both_yaw(self) -> float:
        return self._engine.wave_both_yaw

    @wave_both_yaw.setter
    def wave_both_yaw(self, value: float) -> None:
        self._engine.wave_both_yaw = float(value)

    @property
    def wave_both_mid_forward(self) -> float:
        return self._engine.wave_both_mid_forward

    @wave_both_mid_forward.setter
    def wave_both_mid_forward(self, value: float) -> None:
        self._engine.wave_both_mid_forward = float(value)

    @property
    def wave_both_size(self) -> float:
        return self._engine.wave_both_size

    @wave_both_size.setter
    def wave_both_size(self, value: float) -> None:
        self._engine.wave_both_size = float(value)

    @property
    def wave_both_intro_speed(self) -> float:
        return self._engine.wave_both_intro_speed

    @wave_both_intro_speed.setter
    def wave_both_intro_speed(self, value: float) -> None:
        self._engine.wave_both_intro_speed = float(value)

    @property
    def wave_both_phase(self) -> float:
        return self._engine.wave_both_phase

    @wave_both_phase.setter
    def wave_both_phase(self, value: float) -> None:
        self._engine.wave_both_phase = float(value)

    @property
    def wave_both_speed(self) -> float:
        return self._engine.wave_both_speed

    @wave_both_speed.setter
    def wave_both_speed(self, value: float) -> None:
        self._engine.wave_both_speed = float(value)

    @property
    def wave_both_decay(self) -> float:
        return self._engine.wave_both_decay

    @wave_both_decay.setter
    def wave_both_decay(self, value: float) -> None:
        self._engine.wave_both_decay = float(value)

    # Clap knobs — hand open/close in separation mm, tempo, count, lift. The
    # closest approach (clap_gap) is floored inside the engine so the feet can
    # never be commanded into each other; the beg stance itself is shaped by
    # the shared wave_both_* posture knobs.
    @property
    def clap_count(self) -> int:
        return self._engine.clap_count

    @clap_count.setter
    def clap_count(self, value: int) -> None:
        self._engine.clap_count = int(value)

    @property
    def clap_period(self) -> float:
        return self._engine.clap_period

    @clap_period.setter
    def clap_period(self, value: float) -> None:
        self._engine.clap_period = float(value)

    @property
    def clap_gap(self) -> float:
        return self._engine.clap_gap

    @clap_gap.setter
    def clap_gap(self, value: float) -> None:
        self._engine.clap_gap = float(value)

    @property
    def clap_open(self) -> float:
        return self._engine.clap_open

    @clap_open.setter
    def clap_open(self, value: float) -> None:
        self._engine.clap_open = float(value)

    @property
    def clap_height(self) -> float:
        return self._engine.clap_height

    @clap_height.setter
    def clap_height(self, value: float) -> None:
        self._engine.clap_height = float(value)

    @property
    def clap_dwell(self) -> float:
        return self._engine.clap_dwell

    @clap_dwell.setter
    def clap_dwell(self, value: float) -> None:
        self._engine.clap_dwell = float(value)

    @property
    def clap_decay(self) -> float:
        return self._engine.clap_decay

    @clap_decay.setter
    def clap_decay(self, value: float) -> None:
        self._engine.clap_decay = float(value)

    @property
    def clap_intro_speed(self) -> float:
        return self._engine.clap_intro_speed

    @clap_intro_speed.setter
    def clap_intro_speed(self, value: float) -> None:
        self._engine.clap_intro_speed = float(value)

    # Dance tuning knobs (all runtime-settable). Defaults are the official
    # hardware-tuned feel baked into the engine (_DANCE_* ClassVars); documented
    # in doc/reference/api-reference.md › "Dance Tuning". ``perform_dance`` adds a lingering
    # hold and slow return; these controls shape the sway itself.
    @property
    def dance_speed(self) -> float:
        return self._engine.dance_speed

    @dance_speed.setter
    def dance_speed(self, value: float) -> None:
        self._engine.dance_speed = float(value)

    @property
    def dance_roll_deg(self) -> float:
        return self._engine.dance_roll_deg

    @dance_roll_deg.setter
    def dance_roll_deg(self, value: float) -> None:
        self._engine.dance_roll_deg = float(value)

    @property
    def dance_pivot_h(self) -> float:
        return self._engine.dance_pivot_h

    @dance_pivot_h.setter
    def dance_pivot_h(self, value: float) -> None:
        self._engine.dance_pivot_h = float(value)

    @property
    def dance_dwell(self) -> float:
        return self._engine.dance_dwell

    @dance_dwell.setter
    def dance_dwell(self, value: float) -> None:
        # Clamp to [0, 0.99): _apply_dance divides by (1 - dwell); 1.0+ would be a
        # ZeroDivisionError / flipped sway. The engine clamps too (defence in depth).
        self._engine.dance_dwell = max(0.0, min(0.99, float(value)))

    @property
    def dance_level_head(self) -> bool:
        return self._engine.dance_level_head

    @dance_level_head.setter
    def dance_level_head(self, value: bool) -> None:
        self._engine.dance_level_head = bool(value)

    def set_p_gain(self, value: int | None) -> None:
        """Set Position_P_Gain on all motors (``None`` restores defaults).

        No-op when running compute-only (no driver) or the driver does not
        support it. Raising the gain tightens tracking of the quick wave strokes.
        """
        if self._driver is not None and hasattr(self._driver, "set_position_p_gain"):
            self._write_gain(self._driver, value)

    def set_iir(self, enabled: bool, alpha: float | None = None) -> None:
        """Enable/disable the command-side IIR low-pass (smooths goal stream).

        No-op when running compute-only (no driver) or unsupported. *alpha* in
        (0, 1]: smaller = heavier smoothing.
        """
        if self._driver is not None and hasattr(self._driver, "set_iir"):
            self._driver.set_iir(enabled, alpha)

    @property
    def p_gain(self) -> int | None:
        """Current Position_P_Gain (None if no driver / unknown)."""
        d = self._driver
        return getattr(d, "position_p_gain", None) if d is not None else None

    def read_p_gain(self) -> dict[str, int] | None:
        """Read live Position_P_Gain back from the servos (None if no driver)."""
        d = self._driver
        if d is None or not hasattr(d, "read_position_p_gain"):
            return None
        return d.read_position_p_gain()

    @property
    def iir(self) -> tuple[bool, float] | None:
        """Current IIR (enabled, alpha), or None if no driver / unsupported."""
        d = self._driver
        if d is None or not (hasattr(d, "iir_enabled") and hasattr(d, "iir_alpha")):
            return None
        return (d.iir_enabled, d.iir_alpha)

    # ================================================================
    # NECK
    # ================================================================

    def look(
        self,
        pitch: float | NeckPitchDegrees | NeckPitchNormalized = 0.0,
        yaw: float | NeckYawDegrees | NeckYawNormalized = 0.0,
    ) -> bool:
        """Set neck target (smoothly interpolated each step).

        Returns ``False`` (without changing the neck target) while
        :attr:`neck_lock_active` is ``True``: :meth:`step` forces the neck to
        center every frame in that case, so accepting a new target here would
        only be silently overridden the next frame -- returning ``False``
        lets a caller (e.g. :class:`~palmimo_sdk.agent.tools.LookTool`) tell
        the difference between "moved" and "ignored" instead of misreporting
        success. ``True`` otherwise.

        Each axis accepts three forms:

        - a plain ``float``/``int`` — treated as normalized (the historical
          [-1, 1] contract), kept for backward compatibility. Out-of-range
          values are clamped by the engine, same as always.
        - :class:`NeckPitchNormalized` / :class:`NeckYawNormalized` — a
          fraction [-1, 1] of the neck's mechanical travel on that axis,
          passed straight through. Self-validates at construction (raises
          :class:`ValueError` outside [-1, 1]).
        - :class:`NeckPitchDegrees` / :class:`NeckYawDegrees` — a real neck
          angle for that axis, converted to normalized by dividing by the
          axis's actual mechanical travel
          (:attr:`~palmimo_sdk.engine.MotionEngine.NECK_YAW_TRAVEL_DEG`, ~26.4
          deg, for yaw both ways; for pitch,
          :attr:`~palmimo_sdk.engine.MotionEngine.NECK_PITCH_TRAVEL_DEG`
          (~26.4 deg) chin-down and the larger
          :attr:`~palmimo_sdk.engine.MotionEngine.NECK_PITCH_UP_TRAVEL_DEG`
          (~37.7 deg at the shipped defaults) chin-up). Self-validates at
          construction (raises :class:`ValueError` past that travel) — no
          clamping needed here, since a value object can only exist in-range.

        Passing the wrong axis's value object (e.g. a :class:`NeckYawDegrees`
        as *pitch*) raises :class:`TypeError` rather than being silently
        accepted.

        The conversion happens entirely in this facade method; the engine's
        :meth:`~palmimo_sdk.engine.MotionEngine.set_neck` still only ever
        sees a normalized float, so its pure-computation contract is
        unchanged.

        Args:
            pitch (float | NeckPitchDegrees | NeckPitchNormalized): Vertical look target. Positive tips the chin down.
            yaw (float | NeckYawDegrees | NeckYawNormalized): Horizontal look target. Positive turns the head to
                the robot's own right (as seen from behind the robot).
        """
        if self._thermal.neck_lock_active:
            return False
        self._engine.set_neck(pitch=self._pitch_to_normalized(pitch), yaw=self._yaw_to_normalized(yaw))
        return True

    def _pitch_to_normalized(self, value: float | NeckPitchDegrees | NeckPitchNormalized) -> float:
        """Convert a look() pitch argument to the engine's normalized [-1, 1] float."""
        if isinstance(value, NeckPitchDegrees):
            # Chin-up (negative) travels farther than chin-down -- see
            # NeckPitchDegrees' docstring and MotionEngine._apply_neck.
            # neck_pitch_up_reach_deg reads the engine's LIVE
            # neck_rest_pitch_deg/neck_pitch2_share rather than the
            # class-level NECK_PITCH_UP_TRAVEL_DEG (shipped-default only), so
            # an instance override is reflected in the conversion.
            travel = self._engine.NECK_PITCH_TRAVEL_DEG if value.value >= 0 else self._engine.neck_pitch_up_reach_deg
            return value.value / travel
        if isinstance(value, NeckPitchNormalized):
            return value.value
        if isinstance(value, NeckYawDegrees | NeckYawNormalized):
            raise TypeError(
                f"look(pitch=...) received {type(value).__name__}, a YAW value object; "
                "pass NeckPitchDegrees/NeckPitchNormalized (or a plain float) for pitch."
            )
        return float(value)

    def _yaw_to_normalized(self, value: float | NeckYawDegrees | NeckYawNormalized) -> float:
        """Convert a look() yaw argument to the engine's normalized [-1, 1] float."""
        if isinstance(value, NeckYawDegrees):
            return value.value / self._engine.NECK_YAW_TRAVEL_DEG
        if isinstance(value, NeckYawNormalized):
            return value.value
        if isinstance(value, NeckPitchDegrees | NeckPitchNormalized):
            raise TypeError(
                f"look(yaw=...) received {type(value).__name__}, a PITCH value object; "
                "pass NeckYawDegrees/NeckYawNormalized (or a plain float) for yaw."
            )
        return float(value)

    def look_center(self) -> None:
        """Return neck to center position."""
        self._engine.set_neck(0.0, 0.0)

    @property
    def neck_thermal_state(self) -> NeckThermalState:
        """The neck thermal guard's current state (see :mod:`palmimo_sdk.thermal`).

        ``NORMAL`` / ``WARM`` / ``HOT`` reflect the highest of the three neck
        motors' last-read temperature; ``UNMONITORED`` means there is nothing
        to judge from (no driver, the driver doesn't support
        ``read_telemetry()``, or the last complete sweep is too old -- see
        :attr:`neck_telemetry_age_s`). While ``HOT``, :meth:`step` forces the
        neck to center every frame and NOD/HEAD_SHAKE are downgraded to IDLE
        (see :meth:`_request_motion`), holding until the neck cools to
        ``NECK_COOL_C``. See :attr:`neck_lock_active` for whether that lockout
        is currently in force -- it can outlast ``HOT`` reporting if telemetry
        then goes stale, so check it rather than comparing this state to
        ``HOT`` directly.

        This guard only covers the neck (a standing-load joint); the legs are
        not monitored -- see AGENTS.md "Hardware Safety". It also only
        applies to callers that go through :meth:`step` (``run``/``play``, the
        MCP server, the agent tool layer); the LeRobot teleop integration
        drives the engine directly and is NOT covered.
        """
        return self._thermal.state

    @property
    def neck_lock_active(self) -> bool:
        """Whether the neck's HOT lockout (center-lock, NOD/HEAD_SHAKE rejection) is in force.

        Unlike comparing :attr:`neck_thermal_state` to ``HOT``, this stays
        ``True`` through a stale/incomplete telemetry sweep that follows a
        HOT judgement (see :mod:`palmimo_sdk.thermal`'s
        ``NeckThermalGuard.neck_lock_active``) -- an unmonitored, possibly
        still-hot neck must not quietly regain look()/gesture access just
        because a motor stopped answering. It clears once the driver
        disconnects (nothing left to hold centered) or a COMPLETE sweep
        reads at or below ``NECK_COOL_C``.
        """
        return self._thermal.neck_lock_active

    @property
    def neck_temperature_c(self) -> float | None:
        """Highest neck motor temperature from the last successful telemetry sweep, in °C.

        ``None`` when :attr:`neck_thermal_state` is ``UNMONITORED`` (nothing
        has been read yet, or the driver can't be read from at all).
        """
        return self._thermal.temperature_c

    @property
    def neck_telemetry_age_s(self) -> float | None:
        """Seconds since the last COMPLETE neck telemetry sweep, or ``None`` if none has ever completed.

        A sweep is complete when every tracked neck motor answered; one
        missing motor keeps the guard's last judgement rather than
        downgrading it, right up until this age passes
        ``palmimo_sdk.thermal.NECK_STALE_S`` -- at which point
        :attr:`neck_thermal_state` falls back to ``UNMONITORED`` on its own.
        Exposed so a caller can see staleness building up before that happens.
        """
        last = self._thermal.last_complete_read_at
        if last is None:
            return None
        return self._thermal._now() - last

    # ================================================================
    # FACE DISPLAY
    # ================================================================

    def set_expression(self, name: str, hold_ms: int = 0) -> str | None:
        """Deprecated display alias; see API reference: Migration from 0.1.x.

        Returns None if no display is attached; otherwise forwards the reply
        and validation errors from FaceDisplay.set_expression().
        """
        if self._display is not None:
            return self._display.set_expression(name, hold_ms)
        warnings.warn("set_expression() is deprecated; use display.play()", DeprecationWarning, stacklevel=2)
        return None

    # ================================================================
    # VOICE
    # ================================================================

    def say(self, text: str, lang: str | None = None) -> SpeechHandle | None:
        """Speak *text* through the attached speaker (non-blocking).

        *lang* (``"en"`` / ``"ja"``) overrides the speaker's default voice.
        Returns the :class:`SpeechHandle` doing the speaking, so callers can
        ``join`` it and read its ``error`` to tell speech from silence, or
        ``None`` when no speaker is attached (a no-op, mirroring
        :meth:`set_expression` with no display).
        Reservation errors can be raised synchronously before a handle is returned.
        """
        if self._speaker is not None:
            return self._speaker.say(text, lang)
        return None

    def stop_speech(self) -> None:
        """Stop any in-flight speech immediately (barge-in); idempotent, and a
        no-op when no speaker is attached (mirroring :meth:`say` with no speaker).
        """
        if self._speaker is not None:
            self._speaker.stop()

    # ================================================================
    # STEP / TICK
    # ================================================================

    def step(self) -> dict[str, int]:
        """Advance one control cycle and return servo positions.

        If a driver is connected, the positions are streamed to it. If an
        ``on_step`` callback was provided, it is called afterwards.

        Before computing the frame, polls the neck thermal guard (see
        :attr:`neck_thermal_state`) -- throttled to once a second inside the
        guard itself, so calling this every frame does not add bus time.
        While :attr:`neck_lock_active` is ``True``, the engine glides the neck
        to center every frame (:attr:`~palmimo_sdk.engine.MotionEngine.neck_hold_center`),
        overriding whatever :meth:`look` last set OR any motion's own neck
        keyframes (NOD/HEAD_SHAKE, BOW/STRETCH) -- unlike forcing the look
        target alone, this reaches every path that writes the neck, not just
        ``look()``'s. The lockout holds for as long as :attr:`neck_lock_active`
        reads ``True``, not just at the moment it was entered, and reverts
        (normal glide resumed) once the neck cools to ``NECK_COOL_C``.

        Also polls the leg overload and rail undervoltage guards (see
        :meth:`drain_overload_trips`, :meth:`drain_rail_trips`).
        On a trip the motion drops to IDLE and this frame's positions are
        computed and returned but not written to the driver.

        Returns:
            dict[str, int]: Motor name -> Dynamixel tick value.
        """
        driver = self._driver
        connected_driver = driver if driver is not None and driver.is_connected else None
        self._thermal.poll(connected_driver)
        self._engine.neck_hold_center = self._thermal.neck_lock_active
        motion = self._engine.motion
        overloaded = self._leg_safety.poll(connected_driver, motion, self._wave_arm_legs(motion))
        if overloaded:
            self._engine.motion = Motion.IDLE
        leg_sweep = self._leg_safety.take_sweep()
        neck_sweep = self._thermal.take_sweep()
        due = False
        if self._flight_ride is not None:
            due = self._flight_ride.poll(
                connected_driver, self._engine.motion.name.lower(), leg_sweep, neck_sweep, self._last_goal
            )
        pos = self._engine.step()
        self._log_thermal_lockout()
        if connected_driver is not None:
            self._rearm_rejoined(connected_driver)
            self._sync_gesture_tuning()
            self._sync_neck_gesture_tuning()
            if not overloaded:
                self._write_goal(connected_driver, pos)
        if due and not self._disconnecting:
            self._flush_recorder()
        if self._on_step is not None:
            self._on_step(pos)
        return pos

    def _write_goal(self, driver: ServoDriver, positions: dict[str, int]) -> None:
        driver.write_positions(positions)
        if self._flight_enabled:
            self._last_goal = {
                name: max(SAFE_MIN_TICK, min(SAFE_MAX_TICK, positions.get(name, MotionEngine.NEUTRAL)))
                for name in self._engine.get_positions()
            }

    @property
    def incident_dir(self) -> Path | None:
        """Incident destination; the default is resolved on driver connection."""
        return self._incident_dir

    @property
    def last_incident_path(self) -> Path | None:
        """Last completed incident, retained across disconnect and reconnect."""
        return None if self._recorder is None else self._recorder.last_incident_path

    def flush_incident(self) -> Path | None:
        """Write an open incident now, returning its path only when written."""
        return self._flush_recorder()

    def _flush_recorder(self) -> Path | None:
        if self._recorder is None:
            return None
        try:
            with _deferred_interrupts():
                return self._recorder.flush()
        except Exception as exc:
            logger.warning("Could not flush servo incident: %s", exc)
            return None

    def _take_soft_return(self) -> list[str]:
        """End the soft return without restoring the arm's gain, for a caller that ramps it itself.

        Returns:
            list[str]: The arm axes still at ``SOFT_RETURN_GAIN``; empty when none are.
        """
        tuned = self._gesture_tuned
        self._leg_safety.end_soft_return()
        if tuned is None or tuned[0] != "soft_return":
            return []
        self._gesture_tuned = None
        return list(tuned[1])

    def _cut_arm_torque(self, driver: ServoDriver, arm: Sequence[str], reason: str) -> None:
        """Fallback when the arm cannot be softened: let just those axes go limp."""
        self._leg_safety.abandon_soft_return()
        self._torque_cut |= frozenset(arm)
        try:
            driver.set_torque_enabled(False, arm)
        except Exception as exc:
            logger.error("overload guard: %s and torque could not be cut (%s); %s left as is.", reason, exc, list(arm))
        else:
            logger.warning("overload guard: %s; torque cut on %s.", reason, list(arm))

    def drain_overload_trips(self) -> list[OverloadTrip]:
        """Return and clear the overload trips recorded since the last call, oldest first.

        The queue keeps the most recent 64; older trips are dropped when it overflows.
        """
        return self._leg_safety.overload_trips.drain()

    @property
    def last_overload_trip(self) -> OverloadTrip | None:
        """The most recent overload trip, kept across :meth:`connect`; ``None`` if none has happened."""
        return self._leg_safety.overload_trips.last

    def drain_rail_trips(self) -> list[RailTrip]:
        """Return and clear the rail undervoltage trips recorded since the last call, oldest first.

        The queue keeps the most recent 64; older trips are dropped when it overflows.
        """
        return self._leg_safety.rail_trips.drain()

    @property
    def last_rail_trip(self) -> RailTrip | None:
        """The most recent rail trip, kept across :meth:`connect`; ``None`` if none has happened."""
        return self._leg_safety.rail_trips.last

    def drain_watch_changes(self) -> list[WatchChange]:
        """Return and clear the changes in which motors the guards watch, oldest first.

        A motor that stays silent is set aside from the guards' telemetry sweeps
        so it cannot hide the motors behind it on the bus, and rejoins when it
        answers a later re-check. Both are recorded here (leg and neck guards
        together). Nothing is actuated: while a motor is set aside no guard
        watches it. The queue keeps the most recent 64 per guard.
        """
        changes = [change for poller in self._pollers for change in poller.watch_changes.drain()]
        return sorted(changes, key=lambda change: change.at)

    @property
    def unwatched_motors(self) -> tuple[str, ...]:
        """Motors currently set aside as unresponsive by the leg and neck guards; empty when all are watched."""
        return tuple(motor for poller in self._pollers for motor in poller.unwatched)

    @property
    def blind_guards(self) -> tuple[str, ...]:
        """Guards that can no longer see the bus; empty when every guard can.

        A guard is blind once ``BLIND_SET_ASIDE_COUNT`` of its motors are set
        aside, or ``EMPTY_READS_TO_BLIND`` reads in a row return no motor. It
        judges nothing while blind. Nothing is actuated.
        """
        return tuple(poller.guard_name for poller in self._pollers if poller.blind)

    def drain_rearms(self) -> list[ReArm]:
        """Return and clear the re-arm attempts recorded since the last call, oldest first.

        A servo that answers again after going silent may have rebooted with
        torque off. :meth:`step` writes its hold goal, profile and gain back and
        turns its torque on, unless a hardware error is latched on it, the
        overload guard cut its torque, or :meth:`limp` left it limp.
        :meth:`reboot_servos` records its attempts here too. The queue keeps the
        most recent 64.
        """
        return self._rearmer.log.drain()

    @property
    def unarmed_motors(self) -> dict[str, str]:
        """Servos that answered again or were rebooted but were not re-armed, mapped to why.

        Cleared by :meth:`connect`.
        """
        return self._rearmer.unarmed

    def reboot_servos(self, motors: Iterable[str]) -> list[ReArm]:
        """Reboot *motors* to clear a latched hardware error, then re-arm each one.

        A servo that shut itself down on a hardware error stays limp until it is
        rebooted. A reboot also resets its gain, profile and goal, so each motor
        that answers again is re-armed as :meth:`step` re-arms a servo that comes
        back: the gain the robot last gave it, goal at where it is, default
        profile, torque on. Its overload streaks restart. A motor whose torque
        the overload guard cut, or that a failed :meth:`limp` exit left limp, is
        neither rebooted nor armed.

        The servo is limp while it boots, so a joint carrying load sags. Call it
        between steps, from the thread that steps the robot, and only for motors
        whose cause has been dealt with: a fault that persists latches again.

        Args:
            motors (Iterable[str]): Servo names to reboot.

        Returns:
            list[ReArm]: One record per motor, in the order given, also queued
                for :meth:`drain_rearms`. A motor not re-armed stays in
                :attr:`unarmed_motors`.

        Raises:
            ValueError: *motors* is empty or names an unknown joint.
            RuntimeError: No connected driver.
        """
        names = self._pose_joints_from(motors)
        if not names:
            raise ValueError("reboot_servos() needs at least one motor.")
        driver = self._connected_driver()
        records = self._rearmer.reboot(
            driver, names, excluded=self._rearm_excluded(), restore_gain=self._gain_restorer(driver)
        )
        self._leg_safety.forget(names)
        if any(record.armed for record in records):
            self._invalidate_gesture_tuning()
        return records

    def _rearm_rejoined(self, driver: ServoDriver) -> None:
        taken = [motor for poller in self._pollers for motor in poller.take_rejoined()]
        rejoined = list(dict.fromkeys([*taken, *self._rearmer.due()]))
        if not rejoined:
            return
        if self._rearmer.rearm(
            driver, rejoined, excluded=self._rearm_excluded(), restore_gain=self._gain_restorer(driver)
        ):
            self._invalidate_gesture_tuning()

    def _rearm_excluded(self) -> dict[str, str]:
        """Motors re-arming must leave as they are, mapped to why."""
        return {
            **dict.fromkeys(self._limp_left, "limp() left it limp"),
            **dict.fromkeys(self._torque_cut, "the overload guard cut its torque"),
        }

    def _gain_restorer(self, driver: ServoDriver) -> Callable[[str], None]:
        def restore_gain(motor: str) -> None:
            self._write_gain(driver, self._gain.get(motor), [motor])

        return restore_gain

    def _invalidate_gesture_tuning(self) -> None:
        # Gesture tuning (wave gain, soft return, neck profile) is reapplied to every motor on the sync that follows.
        self._gesture_tuned = None
        self._neck_gesture_tuned = False

    def _log_thermal_lockout(self) -> None:
        """Re-log every :data:`_THERMAL_IGNORE_LOG_INTERVAL_S` while the guard keeps overriding the neck.

        ``NeckThermalGuard`` itself only logs on a state TRANSITION (see
        thermal.py's ``_advance_state``); a neck stuck HOT for minutes would
        otherwise log once and then go silent, leaving no record of how long
        look()/gestures have actually been ignored for.
        """
        if not self._thermal.neck_lock_active:
            self._thermal_locked_since = None
            self._last_thermal_lock_log = None
            return
        now = self._thermal._now()
        if self._thermal_locked_since is None:
            self._thermal_locked_since = now
        if (
            self._last_thermal_lock_log is not None
            and now - self._last_thermal_lock_log < _THERMAL_IGNORE_LOG_INTERVAL_S
        ):
            return
        self._last_thermal_lock_log = now
        logger.info(
            "neck thermal guard: lock still engaged (reporting %s) at %s -- look()/NOD/HEAD_SHAKE "
            "ignored for %.0fs so far.",
            self._thermal.state.value,
            f"{self._thermal.temperature_c:.1f}°C"
            if self._thermal.temperature_c is not None
            else "an unknown temperature",
            now - self._thermal_locked_since,
        )

    def _wave_arm_legs(self, motion: Motion) -> tuple[int, ...]:
        """Legs acting as the raised arm under *motion* (empty when none is)."""
        if motion == Motion.WAVE:
            return (self._engine.wave_leg,)
        if motion in (Motion.WAVE_BOTH, Motion.CLAP):
            return self._engine._WAVE_BOTH_LEGS
        if motion == Motion.KEYFRAMES:
            return self._keyframe_arm_legs
        return ()

    def _sync_gesture_tuning(self) -> None:
        """Apply/restore per-gesture servo tuning (WAVE / WAVE_BOTH / CLAP / STRETCH / soft return).

        One release-then-apply path for every gesture that tweaks servo RAM
        (Profile_Velocity / Position_P_Gain / IIR): on any change of the
        wanted state — gesture entered, left, waving leg set switched, or a
        DIRECT gesture-to-gesture switch — the previous gesture's tuning is
        released first, then the new one applied. Two separate per-gesture
        sync methods could not do this safely: whichever ran second stomped
        the other's fresh apply with its exit-restore. The release restores
        the driver's OWN configured profile velocity, not a hardcoded
        default. Extend the want-state below when a new tuned gesture lands.
        Best-effort: drivers without these RAM tweaks simply no-op — STRETCH
        only needs Profile_Velocity, so it still tunes on a PV-only driver
        while the wave family additionally requires Position_P_Gain / IIR.

        The overload guard's soft return is one more want-state here, so the
        wave release above cannot overwrite its low gain on the frame after the
        trip. If the gain cannot be written, the arm's torque is cut instead.
        """
        driver = self._driver
        if driver is None:
            return
        has_pv = hasattr(driver, "set_profile_velocity_units")
        has_gain = hasattr(driver, "set_position_p_gain")
        has_iir = hasattr(driver, "set_iir")
        # The RAM-tuning methods are optional capabilities probed with hasattr above.
        tuner: Any = driver

        motion = self._engine.motion
        arm_legs = self._wave_arm_legs(motion)
        soft_return = self._leg_safety.soft_return_under(motion)
        if soft_return is not None and not has_gain:
            self._cut_arm_torque(driver, soft_return, "the driver cannot set Position_P_Gain")
            soft_return = None
        # The want key carries the waving leg set and the arm IIR weight, so a
        # wave_left -> wave_right or wave -> clap switch re-applies. STRETCH
        # only tweaks leg Profile_Velocity, so it tunes even on a PV-only
        # driver.
        # A keyframe track's arm legs share only the arm overload channel: the
        # wave's crisp profile and IIR would make them lag the validated curve.
        if arm_legs and motion != Motion.KEYFRAMES and has_pv and has_gain and has_iir:
            # CLAP gets lighter smoothing: the wave's IIR would low-pass the
            # fast open/close away (see _CLAP_ARM_IIR).
            want: tuple | None = ("wave", arm_legs, _CLAP_ARM_IIR if motion == Motion.CLAP else _WAVE_ARM_IIR)
        elif motion == Motion.STRETCH and has_pv:
            want = ("stretch",)
        elif soft_return is not None:
            want = ("soft_return", soft_return)
        else:
            want = None
        if want == self._gesture_tuned:
            return  # nothing changed

        default_pv = getattr(driver, "profile_velocity", None)
        if default_pv is None:
            default_pv = _WAVE_LEG_PV

        # Release whatever the previous gesture applied. Each restore runs on
        # its own, so one failed write cannot leave the others unrestored.
        if self._gesture_tuned is not None:
            kind = self._gesture_tuned[0]
            if kind == "soft_return":
                with contextlib.suppress(Exception):
                    self._write_gain(tuner, None, motors=list(self._gesture_tuned[1]))
            else:
                if kind == "wave":
                    if has_iir:
                        with contextlib.suppress(Exception):
                            tuner.set_iir(False)
                    with contextlib.suppress(Exception):
                        self._write_gain(tuner, None)  # restore captured defaults
                with contextlib.suppress(Exception):
                    tuner.set_profile_velocity_units(default_pv)

        # Apply the new gesture's tuning.
        if want is not None and want[0] == "wave":
            legs, arm_iir = want[1], want[2]
            arm = list(leg_motors(legs))
            with contextlib.suppress(Exception):
                tuner.set_profile_velocity_units(default_pv)  # legs smooth
                tuner.set_profile_velocity_units(_WAVE_ARM_PV, motors=arm)  # arm crisp
                self._write_gain(tuner, _WAVE_GAIN)
                if has_iir:
                    tuner.set_iir(True, arm_iir, motors=arm)
        elif want is not None and want[0] == "soft_return":
            try:
                self._write_gain(tuner, SOFT_RETURN_GAIN, motors=list(want[1]))
            except Exception as exc:
                self._cut_arm_torque(driver, want[1], f"setting Position_P_Gain failed ({exc})")
                want = None
        elif want is not None:
            with contextlib.suppress(Exception):
                tuner.set_profile_velocity_units(_STRETCH_LEG_PV)

        self._gesture_tuned = want

    def _sync_neck_gesture_tuning(self) -> None:
        """Apply/restore the neck servo tuning around a nod / head-shake.

        Mirrors :meth:`_sync_gesture_tuning` for the neck gestures: on entry the
        two driven neck axes get Profile_Velocity 0 so the quick strokes are
        not smeared by the default time-based profile; on exit the default
        profile is restored. Best-effort — drivers without the RAM tweak
        (compute-only, or a non-Dynamixel backend) simply no-op.
        """
        driver = self._driver
        if driver is None or not hasattr(driver, "set_profile_velocity_units"):
            return
        active = self._engine.motion in NECK_GESTURES
        if active == self._neck_gesture_tuned:
            return  # nothing changed
        # Restore to the driver's OWN default profile, not a baked constant —
        # the driver may have been constructed with a non-default one.
        restore_pv = getattr(driver, "profile_velocity", _NECK_GESTURE_RESTORE_PV_FALLBACK)
        with contextlib.suppress(Exception):
            driver.set_profile_velocity_units(
                _NECK_GESTURE_PV if active else restore_pv,
                motors=list(_NECK_GESTURE_MOTORS),
            )
            # State advances only after the write succeeds (unlike the wave
            # tuning) so a failed write is retried on the next cycle.
            self._neck_gesture_tuned = active

    def step_n(self, n: int) -> list[dict[str, int]]:
        """Advance *n* steps, returning all positions."""
        return [self.step() for _ in range(n)]

    @staticmethod
    def _dance_sway_frames(sways: int, phase_inc: float) -> int:
        """Frames to sway *sways* times, ENDING ON AN EXTREME (not at center).

        The sway is ``sin(2π·phase)`` starting at phase 0 (center), so the
        extremes fall at phase ``0.25 + k·0.5``. Ending *sways* swings there is
        phase ``0.5·sways − 0.25`` (1 → 0.25, the first extreme reached from
        center; each later swing adds a half-cycle side-to-side). A naive
        ``0.5·sways`` would instead stop at a CENTER crossing, so the end-hold
        would freeze mid-sway rather than at the held extreme. Returns 0 when
        there is nothing to sway.
        """
        if sways <= 0 or phase_inc <= 0:
            return 0
        return max(1, round((sways * 0.5 - 0.25) / phase_inc))

    @staticmethod
    def _duration_to_steps(seconds: float, fps: int) -> int:
        """Convert a wall-clock duration to a control-cycle count.

        The single seconds→steps rule shared by :meth:`run` and :meth:`play`,
        so the two paths can never disagree on how many cycles a duration is.
        """
        return round(seconds * fps)

    def _pace(
        self,
        frames: Iterable[dict[str, int]],
        fps: int,
        cancel_snapshot: int,
        callback: Callable[[dict[str, int]], None] | None = None,
    ) -> dict[str, int]:
        """Drive *frames* in real time at *fps*, returning the last frame.

        Schedules each frame against an absolute deadline (``start + i*dt``)
        rather than sleeping a flat ``dt`` per frame, so per-frame compute time
        doesn't accumulate into drift over a long run. The single pacing rule
        shared by :meth:`run`, :meth:`perform_dance`, and :meth:`play_realtime`.

        Args:
            cancel_snapshot (int): The value of :attr:`_cancel_count` the calling public method
                captured at its own entry (see :meth:`cancel`'s docstring for
                why this is a snapshot-and-compare counter rather than a
                clear()-able ``Event``). Every frame boundary compares the
                LIVE counter against this snapshot rather than clearing
                anything here — clearing inside ``_pace`` itself would
                reopen exactly the race the counter design exists to close.

        Raises:
            MotionCancelled: If :meth:`cancel` runs (incrementing :attr:`_cancel_count` past
                *cancel_snapshot*) while frames are being paced. Checked once
                per frame — after that frame's callback, before sleeping to
                the next frame's deadline — so a cancellation is caught
                within roughly one frame period (``1/fps`` s) instead of only
                once the whole call finishes.
        """
        dt = 1.0 / fps
        start = time.perf_counter()
        last: dict[str, int] = {}
        for i, pos in enumerate(frames):
            last = pos
            if callback is not None:
                callback(pos)
            self._check_cancelled(cancel_snapshot)
            remaining = start + (i + 1) * dt - time.perf_counter()
            if remaining > 0:
                time.sleep(remaining)
        return last

    def run(
        self,
        *,
        seconds: float | None = None,
        steps: int | None = None,
    ) -> dict[str, int]:
        """Run the current motion for a fixed duration, real-time paced.

        Blocking. Advances the engine at the facade's control rate
        (:attr:`fps`) and sleeps so that *steps* cycles take ``steps / fps``
        seconds of wall clock. Each cycle streams to the driver and fires
        ``on_step`` exactly like :meth:`step`. Set the motion first
        (``robot.forward()``), then ``robot.run(seconds=1.5)``.

        For unpaced loops (simulation, tests, custom timing) use :meth:`step`
        / :meth:`step_n` instead — they compute as fast as possible.

        Cancellable from another thread: see :meth:`cancel`. Takes its entry
        snapshot via :meth:`_take_cancel_snapshot` the instant it starts
        (before any validation) — a ``cancel()`` delivered while idle (no
        ``run()`` in flight, and no armed scope pending) does not carry over
        and cancel THIS call — then checks it once per frame inside
        :meth:`_pace`, raising :class:`MotionCancelled` there if ``cancel()``
        ran meanwhile. A caller that armed a cancel scope first (see
        :meth:`_arm_cancel_scope`) has that armed value consumed here
        instead, which additionally catches a ``cancel()`` delivered after
        arming but before this call was even entered.

        Args:
            seconds (float, optional): Wall-clock duration. Converted to ``round(seconds * fps)`` cycles.
            steps (int, optional): Exact number of control cycles.

        Exactly one of *seconds* / *steps* must be given, and it must be
        non-negative.

        Returns:
            dict[str, int]: The final servo positions (current pose if zero cycles ran).

        Raises:
            ValueError: If neither or both of *seconds* / *steps* are given, or the value
                is negative.
            MotionCancelled: If :meth:`cancel` is called while this run() is in flight.
        """
        snapshot = self._take_cancel_snapshot()
        if seconds is not None and steps is not None:
            raise ValueError("Pass exactly one of seconds= or steps=.")
        if seconds is not None:
            if seconds < 0:
                raise ValueError("seconds must be >= 0.")
            n = self._duration_to_steps(seconds, self._fps)
        elif steps is not None:
            if steps < 0:
                raise ValueError("steps must be >= 0.")
            n = steps
        else:
            raise ValueError("Pass exactly one of seconds= or steps=.")

        if n == 0:
            return self.positions
        return self._pace((self.step() for _ in range(n)), self._fps, snapshot)

    def perform_dance(
        self,
        *,
        sways: int = _DANCE_SWAYS,
        end_hold: float = _DANCE_END_HOLD_S,
        settle: float = _DANCE_SETTLE_S,
    ) -> dict[str, int]:
        """Play one complete, self-terminating dance performance (blocking).

        The finished gesture used by the demo and dance voice command — the
        analogue of the wave's one-shot greeting. The continuous :meth:`dance`
        motion is unchanged; call that and :meth:`step` in a loop for an
        open-ended sway.

        Parameters, defaults, and the finishing flourish (the soft end-hold + the
        glide-home, and why they avoid overshoot / a hard stop) are documented in
        doc/reference/api-reference.md › "Dance Tuning" — the single source of truth — and
        the ``_DANCE_*`` constants hold the in-code Why. Kept out of this
        docstring so the same text isn't maintained twice.

        Cancellable end-to-end, like :meth:`run`: :meth:`cancel` aborts
        whichever section is currently running (the sway, the end-hold, or
        the glide home) within roughly one frame/poll period, raising
        :class:`MotionCancelled`. Whichever section it happened in, ``stop()``
        (IDLE) runs before the exception propagates, so the facade never
        stays in the DANCE motion after being cancelled.
        """
        snapshot = self._take_cancel_snapshot()
        try:
            self.stop()
            self.dance()  # Motion.DANCE setter resets gait phase to 0 (sway from center)
            n = self._dance_sway_frames(sways, self._engine.dance_speed * 0.8)
            if n:
                self._pace((self.step() for _ in range(n)), self._fps, snapshot)
            self._dance_end_hold(end_hold, snapshot)
            # Glide home, then drop to IDLE so the next motion starts from neutral.
            # The timed glide needs a connected driver (it reads present positions);
            # compute-only (sim/tests) eases via the convergence path instead.
            if settle > 0 and self.is_connected:
                self.return_to_neutral(duration=settle, _cancel_snapshot=snapshot)
            else:
                self.return_to_neutral(_cancel_snapshot=snapshot)
        except MotionCancelled:
            # Guarantee IDLE before the cancellation unwinds further, so a
            # caller catching MotionCancelled never observes the facade
            # still parked in Motion.DANCE. Then glide the legs to a stance
            # pose (best-effort; a second cancel() abandons it) -- hardware
            # verification showed an interrupted routine otherwise leaves
            # legs frozen mid-stride, bent and loaded, until the caller's
            # next move.
            self.stop()
            with contextlib.suppress(MotionCancelled):
                self.run(seconds=_CANCEL_SETTLE_S)
            raise
        self.stop()
        return self.positions

    def _dance_end_hold(self, seconds: float, cancel_snapshot: int) -> None:
        """Soft-freeze the final dance pose to create a lingering finish.

        Re-commands ONLY the legs at their present pose with a lowered
        Position_P_Gain, so they hold where the sway actually left them instead
        of creeping out to the last full-amplitude goal they were lagging toward
        (which would overshoot past the sway just shown). The neck is left out:
        :meth:`write_positions` backfills it to neutral so the head stays up, and
        its gain is untouched so it can't droop. Best-effort — with no driver, or
        one without the RAM gain control, it simply pauses for *seconds*.

        The pause (with or without a driver) is cancellable, via
        :meth:`_sleep_cancellable` against *cancel_snapshot* — a
        :class:`MotionCancelled` raised here still restores the driver's
        default gain first (in a ``finally``), so a cancellation mid-hold
        doesn't leave the legs at the lowered hold gain.
        """
        if seconds <= 0:
            return
        driver = self._driver
        can_freeze = (
            driver is not None
            and driver.is_connected
            and hasattr(driver, "read_positions")
            and hasattr(driver, "set_position_p_gain")
        )
        if not can_freeze:
            self._sleep_cancellable(seconds, cancel_snapshot)
            return
        assert driver is not None
        legs = [n for n in self._engine.get_positions() if n not in _NECK_MOTORS]
        with contextlib.suppress(Exception):
            pose = self._read_pose(driver, legs)
            if pose is not None and not pose.unread:
                leg_present = pose.positions
                self._write_gain(driver, _DANCE_HOLD_GAIN, legs)
                self._write_goal(driver, leg_present)  # neck backfilled to NEUTRAL (head up)
        try:
            self._sleep_cancellable(seconds, cancel_snapshot)
        finally:
            with contextlib.suppress(Exception):
                self._write_gain(driver, None)  # restore default gain before the glide home

    @property
    def positions(self) -> dict[str, int]:
        """Current servo positions without advancing phase."""
        return self._engine.get_positions()

    @property
    def motion(self) -> str:
        """Current motion name as a lowercase string."""
        return self._engine.motion.name.lower()

    def reset(self) -> None:
        """Immediately reset all servos to neutral (no smooth transition)."""
        self._engine.reset()

    # ================================================================
    # CHOREOGRAPHY
    # ================================================================

    def _coerce_step(self, entry: RoutineStep | tuple[str, float]) -> RoutineStep:
        """Normalize a routine entry to a :class:`RoutineStep`.

        Accepts a :class:`RoutineStep` as-is, or a legacy ``(name, seconds)``
        tuple. The legacy special name ``"look_around"`` maps to a neck sweep
        (``neck_sweep=True``); any other name is resolved through
        ``_MOTION_MAP`` (raising :class:`ValueError` if unknown).
        """
        if isinstance(entry, RoutineStep):
            return entry
        name, seconds = entry
        if name == "look_around":
            return RoutineStep(seconds=seconds, neck_sweep=True)
        key = name.lower().strip()
        if key not in self._MOTION_MAP:
            available = ", ".join(sorted(self._MOTION_MAP.keys()))
            raise ValueError(f"Unknown motion {name!r}. Choose from: {available}")
        # Carry the L/R side so play() picks the same leg set_motion() would.
        wave_leg = self._WAVE_LEG_FOR.get(key)
        return RoutineStep(motion=self._MOTION_MAP[key], seconds=seconds, wave_leg=wave_leg)

    def play(
        self,
        routine: Sequence[RoutineStep | tuple[str, float]],
        fps: int | None = None,
    ) -> Generator[dict[str, int], None, None]:
        """Play a choreography routine, yielding positions for each frame.

        Each entry is a :class:`RoutineStep` (a leg :class:`Motion` plus an
        optional neck sweep) or a legacy ``(name, seconds)`` tuple. A cue with
        ``neck_sweep=True`` sinusoidally pans/tilts the neck while the legs
        keep running its *motion*, then recenters the neck when the cue ends.

        A NOD/HEAD_SHAKE cue is downgraded to IDLE (same as calling
        :meth:`nod`/:meth:`head_shake` directly) while :attr:`neck_lock_active`
        is ``True`` -- see :meth:`_request_motion`, which every cue goes
        through.

        Args:
            routine (sequence of RoutineStep or (str, float)): The cues to play, in order.
            fps (int, optional): Frames per second. Defaults to the facade's :attr:`fps`.

        Yields:
            dict[str, int]: Servo positions for each frame.
        """
        fps = fps if fps is not None else self._fps
        # A per-call fps override also retimes the engine's second-based
        # posture one-shots, so e.g. a 30 fps routine still plays a bow at its
        # wall-clock length. The rate is re-asserted before EVERY frame (not
        # saved and restored around the routine): interleaved play()
        # generators then each step at their own rate, and the ``finally``
        # lands on the facade's rate instead of a stale value captured from
        # another, possibly abandoned, generator.
        try:
            # Check every cue before the first frame, so a bad one later in the
            # routine cannot fail after the robot has started moving.
            cues = [self._coerce_step(entry) for entry in routine]
            if any(cue.motion == Motion.KEYFRAMES for cue in cues):
                raise ValueError("A routine cannot play Motion.KEYFRAMES: use play_keyframes().")
            for cue in cues:
                steps = self._duration_to_steps(cue.seconds, fps)
                if cue.wave_leg is not None:
                    self._engine.wave_leg = cue.wave_leg
                self._request_motion(cue.motion)

                if cue.neck_sweep:
                    for i in range(steps):
                        t = i / fps
                        self.look(
                            pitch=0.5 * math.sin(2 * math.pi * 0.4 * t),
                            yaw=0.8 * math.sin(2 * math.pi * 0.25 * t),
                        )
                        self._engine.dt = 1.0 / fps
                        yield self.step()
                    self.look_center()
                else:
                    for _ in range(steps):
                        self._engine.dt = 1.0 / fps
                        yield self.step()
        finally:
            self._engine.dt = 1.0 / self._fps

    def play_realtime(
        self,
        routine: Sequence[RoutineStep | tuple[str, float]],
        fps: int | None = None,
        callback: Callable[[dict[str, int]], None] | None = None,
    ) -> None:
        """Play a choreography in real time (blocking).

        Like :meth:`play` but paces itself with ``time.sleep`` at *fps*.

        Args:
            routine (sequence of RoutineStep or (str, float)): The cues to play, in order.
            fps (int, optional): Frames per second. Defaults to the facade's :attr:`fps`.
            callback (callable, optional): Extra per-frame callback. The ``on_step`` callback from init still
                fires once per frame via :meth:`step`; this is *in addition* to it
                (not a fallback), so passing ``on_step`` here would double-fire it.

        Cancellable from another thread, like :meth:`run`: see :meth:`cancel`.
        Snapshots :attr:`_cancel_count` at its own entry, before anything
        else runs.
        """
        snapshot = self._take_cancel_snapshot()
        fps = fps if fps is not None else self._fps
        self._pace(self.play(routine, fps=fps), fps, snapshot, callback=callback)

    def iter_keyframes(
        self,
        keyframes: Sequence[Keyframe],
        *,
        arm_legs: Iterable[int] = (),
        speed: float = 1.0,
    ) -> Iterator[dict[str, int]]:
        """Play a keyframe track, yielding positions for each frame.

        Unpaced counterpart of :meth:`play_keyframes` (as :meth:`play` is to
        :meth:`play_realtime`): a dry run with no driver; with a driver it moves
        the robot as fast as frames are pulled. Validates on the call; arguments
        as for :meth:`play_keyframes`. Closing the iterator early stops the
        motion, so an abandoned track does not resume on the next :meth:`step`.

        Returns:
            Iterator[dict[str, int]]: Servo positions for each frame.

        Raises:
            ValueError: The track or *arm_legs* is invalid; nothing has moved.
        """
        if not (math.isfinite(speed) and speed > 0):
            raise ValueError(f"speed must be a positive number, got {speed!r}.")
        legs = self._keyframe_arm_legs_from(arm_legs)
        try:
            track = self._keyframe_track(self._scaled(keyframes, speed))
        except ValueError as exc:
            fastest = self._fastest_speed(keyframes, below=speed) if speed != 1.0 else None
            if fastest is None:
                raise
            raise ValueError(f"Too fast at x{speed:g}: this track plays at up to x{fastest:.2f}. ({exc})") from None
        return self._keyframe_frames(track, legs)

    @staticmethod
    def _scaled(keyframes: Sequence[Keyframe], speed: float) -> list[Keyframe]:
        return [Keyframe(key.time / speed, key.joints) for key in keyframes]

    def _fastest_speed(self, keyframes: Sequence[Keyframe], below: float) -> float | None:
        """Highest speed under *below*, to 0.01, at which the track validates; ``None`` if speed is not the problem."""

        def fits(speed: float) -> bool:
            try:
                self._keyframe_track(self._scaled(keyframes, speed))
            except ValueError:
                return False
            return True

        low, high = 0.01, below
        if not fits(low):
            return None  # fails however slowly it plays: a range error, not speed
        while high - low > 0.005:
            mid = (low + high) / 2
            low, high = (mid, high) if fits(mid) else (low, mid)
        return math.floor(low * 100) / 100

    def play_keyframes(
        self,
        keyframes: Sequence[Keyframe],
        *,
        arm_legs: Iterable[int] = (),
        speed: float = 1.0,
        callback: Callable[[dict[str, int]], None] | None = None,
    ) -> dict[str, int]:
        """Play a keyframe track in real time (blocking), starting from the current pose.

        After the last keyframe the robot glides back to the neutral pose over
        ``1.0`` s, so the next motion starts from neutral.

        The whole track is validated before anything moves (see
        :class:`~palmimo_sdk.keyframes.KeyframeTrack`). Frames go through
        :meth:`step`, so the guards stay active; a guard trip ends playback
        early and returns normally -- check :meth:`drain_overload_trips` /
        :meth:`drain_rail_trips`. Cancellable like :meth:`run`.

        Args:
            keyframes (Sequence[Keyframe]): The poses to reach, in time order.
            arm_legs (Iterable[int]): Legs (1-6) lifted as arms; judged by the
                arm overload threshold (no wave servo tuning).
            speed (float): Playback rate (``2.0`` = twice as fast); validated
                at that rate; the glide home keeps its own pace.
            callback (Callable, optional): Extra per-frame callback, as for
                :meth:`play_realtime`.

        Returns:
            dict[str, int]: The final servo positions.

        Raises:
            ValueError: The track, *arm_legs* or *speed* is invalid; nothing has moved.
            MotionCancelled: If :meth:`cancel` is called during playback.
        """
        snapshot = self._take_cancel_snapshot()
        frames = self.iter_keyframes(keyframes, arm_legs=arm_legs, speed=speed)
        try:
            self._pace(frames, self._fps, snapshot, callback=callback)
        except MotionCancelled:
            self.stop()
            with contextlib.suppress(MotionCancelled):
                self.run(seconds=_CANCEL_SETTLE_S)
            raise
        finally:
            frames.close()  # type: ignore[attr-defined]
        return self.positions

    @staticmethod
    def _keyframe_arm_legs_from(arm_legs: Iterable[int]) -> tuple[int, ...]:
        """Validate *arm_legs* and return them as a sorted tuple of leg IDs."""
        legs = tuple(sorted(set(arm_legs)))
        unknown = [leg for leg in legs if leg not in ALL_LEGS]
        if unknown:
            raise ValueError(f"arm_legs must be leg IDs 1-6; got {unknown}.")
        return legs

    def _keyframe_track(self, keyframes: Sequence[Keyframe]) -> KeyframeTrack:
        """Build the track from the current pose, with the glide home appended."""
        start = self._engine.get_positions()
        center = self._engine.neck_pitch_center()
        track = KeyframeTrack(start, keyframes, neck_pitch_center=center)
        neutral = {joint: tick_to_degrees(tick) for joint, tick in self._neutral_targets().items()}
        return KeyframeTrack(
            start, [*keyframes, Keyframe(track.duration + _KEYFRAME_RETURN_S, neutral)], neck_pitch_center=center
        )

    def _keyframe_frames(
        self, track: KeyframeTrack, arm_legs: tuple[int, ...]
    ) -> Generator[dict[str, int], None, None]:
        """Step through *track*, stopping early if anything takes the engine off it.

        When a guard trip (or :meth:`stop`) drops the motion to IDLE mid-track,
        the IDLE glide keeps stepping for ``_CANCEL_SETTLE_S``, as :meth:`run`
        would, so the legs are not left frozen in the pose that strained them.
        """
        self._keyframe_arm_legs = arm_legs
        self._engine.load_keyframes(track)
        try:
            for _ in range(self._duration_to_steps(track.duration, self._fps) + 1):
                if self._engine.motion != Motion.KEYFRAMES:
                    break
                # The track was validated at this rate; play() can leave dt elsewhere.
                self._engine.dt = 1.0 / self._fps
                yield self.step()
            # Checked after the loop, so a trip on the track's last frame settles too.
            if self._engine.motion == Motion.IDLE:
                for _ in range(self._duration_to_steps(_CANCEL_SETTLE_S, self._fps)):
                    self._engine.dt = 1.0 / self._fps
                    yield self.step()
        finally:
            # However playback ends -- finished, tripped, closed early, or an
            # exception -- the track must not stay selected for the next step().
            if self._engine.motion == Motion.KEYFRAMES:
                self.stop()
            self._keyframe_arm_legs = ()

    def read_pose(self, joints: Iterable[str] | None = None) -> dict[str, float]:
        """Read where the joints are now, in :class:`Keyframe` units.

        Args:
            joints (Iterable[str], optional): Servo names to read; ``None`` reads
                all 21.

        Returns:
            dict[str, float]: Joint -> degrees from the servo neutral, ready to
                pass as a keyframe's ``joints``.

        Raises:
            ValueError: A joint name is unknown.
            RuntimeError: No connected driver, or a joint did not answer after
                retries (never reported as neutral).
        """
        names = self._pose_joints_from(joints)
        present = self._read_present(names)
        return {name: tick_to_degrees(present[name]) for name in names}

    @contextlib.contextmanager
    def limp(self, joints: Iterable[str]) -> Iterator[None]:
        """Let a hand move *joints* freely inside the ``with`` block.

        On entry the motion stops and *joints* are commanded to where they are,
        then their ``Position_P_Gain`` drops to zero. On exit they are commanded
        to where the hand left them before the gain is restored, so nothing
        springs back, and the engine is seeded with that pose so the next
        motion or :meth:`play_keyframes` starts from it.

        Use it only on a lifted robot. A limp joint carries no load, and entry
        and exit re-command every other joint to where it is, which lets a
        loaded joint sink. Do not call :meth:`step` inside the block.

        Args:
            joints (Iterable[str]): Servo names to release; at least one.

        Raises:
            ValueError: *joints* is empty or names an unknown joint.
            RuntimeError: No connected driver, or a joint's position cannot be
                read; on exit an unread joint stays at zero gain.
        """
        names = self._pose_joints_from(joints)
        if not names:
            raise ValueError("limp() needs at least one joint.")
        driver = self._connected_driver()
        self.stop()
        # A wave's arm IIR would filter the hold goal through state that goes
        # stale while the joint is limp, so release gesture tuning first.
        self._sync_gesture_tuning()
        self._sync_neck_gesture_tuning()
        self._hold_present(driver, self._read_present(names))
        try:
            # Inside the try: the gain is written motor by motor, so a bus error
            # part-way leaves some joints limp, and those must be restored too.
            self._gain.update(dict.fromkeys(names, _LIMP_GAIN))
            driver.set_position_p_gain(_LIMP_GAIN, list(names))  # raw: limp owns it
            yield
        except BaseException:
            # The caller's exception (Ctrl-C included) wins: a failed exit is
            # logged, not raised over it.
            try:
                self._exit_limp(driver, names)
            except Exception:
                logger.exception(
                    "limp(): exit failed while another error propagated; %s left limp.", sorted(self._limp_left)
                )
            raise
        else:
            self._exit_limp(driver, names)

    def _exit_limp(self, driver: ServoDriver, names: Sequence[str]) -> None:
        """Restore the joints that answer; raise if any is left limp."""
        # Any failure to read counts every joint as left limp, so the neck
        # park knows not to stiffen it blindly.
        self._limp_left |= frozenset(names)
        answered = self._holdable(self._read_answered(names))
        if answered:
            self._restore_from_limp(driver, answered)
        self._limp_left -= answered.keys()
        lost = [name for name in names if name not in answered]
        if lost:
            raise RuntimeError(f"{lost} could not be read, or sit outside the safe tick range; left limp at zero gain.")

    @staticmethod
    def _holdable(present: dict[str, int]) -> dict[str, int]:
        """The joints whose position the driver can command as is (it clamps the rest)."""
        return {name: tick for name, tick in present.items() if SAFE_MIN_TICK <= tick <= SAFE_MAX_TICK}

    @staticmethod
    def _pose_joints_from(joints: Iterable[str] | None) -> tuple[str, ...]:
        """Validate servo names, keeping the caller's order without repeats."""
        if joints is None:
            return JOINTS
        names = tuple(dict.fromkeys(joints))
        unknown = [name for name in names if name not in JOINTS]
        if unknown:
            raise ValueError(f"Unknown joint(s) {unknown}. Choose from: {', '.join(JOINTS)}")
        return names

    def _connected_driver(self) -> ServoDriver:
        driver = self._driver
        if driver is None or not driver.is_connected:
            raise RuntimeError("Reading or releasing joints needs a connected driver.")
        return driver

    def _read_answered(self, names: Sequence[str]) -> dict[str, int]:
        """Read *names* on the connected driver; see :func:`_read_answered_on`."""
        return _read_answered_on(self._connected_driver(), names)

    def _read_present(self, names: Sequence[str]) -> dict[str, int]:
        """Read every one of *names*, raising if any stays silent after retries."""
        present = self._read_answered(names)
        lost = [name for name in names if name not in present]
        if lost:
            raise RuntimeError(f"No position read from {lost} after a sweep and {_POSE_READ_ATTEMPTS} retries.")
        return present

    def _write_gain(self, driver: Any, value: int | None, motors: Sequence[str] | None = None) -> None:
        """Write Position_P_Gain, skipping joints a failed :meth:`limp` exit left at zero gain.

        Stiffening such a joint would drive it to the goal written before it
        went limp. With none left, this is exactly ``set_position_p_gain``.
        """
        if not self._limp_left:
            self._gain.update(dict.fromkeys(JOINTS if motors is None else motors, value))
            if motors is None:
                driver.set_position_p_gain(value)
            else:
                driver.set_position_p_gain(value, motors=list(motors))
            return
        keep = [motor for motor in (JOINTS if motors is None else motors) if motor not in self._limp_left]
        if keep:
            self._gain.update(dict.fromkeys(keep, value))
            driver.set_position_p_gain(value, motors=keep)

    def _restore_from_limp(self, driver: ServoDriver, present: dict[str, int], *, restore_gain: bool = True) -> None:
        """Hold the limp joints where they are, then (unless told not to) restore their gain.

        A time-based profile starts each move from the servo's own trajectory
        position, which stays where the joint went limp while a hand moves it.
        Holding with the profile in place would sweep the joint back from that
        stale point once the gain returns. With Profile_Velocity at 0 the
        trajectory jumps to the hold goal, so the gain returns onto the present
        position; the driver's own profile is restored afterwards.
        """
        motors = list(present)
        default_pv = getattr(driver, "profile_velocity", None)
        # The profile write is an optional capability probed with hasattr.
        tuner: Any = driver
        # Set before the write: it goes motor by motor, so a bus error part-way
        # leaves some at 0, and those must get the profile back too.
        profile_off = default_pv is not None and hasattr(tuner, "set_profile_velocity_units")
        try:
            if profile_off:
                try:
                    tuner.set_profile_velocity_units(0, motors)
                except Exception as exc:
                    # Holding with the profile still on sweeps the joint back.
                    raise RuntimeError(f"Could not turn the profile off on {motors}; left limp at zero gain.") from exc
            self._hold_present(driver, present)
            if restore_gain:
                for motor in motors:
                    self._gain.pop(motor, None)
                driver.set_position_p_gain(None, motors)  # raw: limp owns it
        finally:
            if profile_off:
                try:
                    tuner.set_profile_velocity_units(default_pv, motors)
                except Exception:
                    logger.warning("limp(): could not restore Profile_Velocity on %s; they move unprofiled.", motors)

    def _hold_present(self, driver: ServoDriver, present: dict[str, int]) -> None:
        """Command the joints in *present* to those ticks, and every other joint to where it is.

        The write covers all joints (the driver fills an unnamed one with
        neutral), so the others are read too: the engine's stored pose can lag
        the hardware (a direct-write glide cut short), and writing it would
        move them.

        Raises:
            RuntimeError: Another joint that has gain does not answer. Nothing
                is written, because any goal for it would be a guess.
        """
        goal = self._engine.get_positions()
        others = self._read_pose(driver, [name for name in JOINTS if name not in present])
        if others is not None:
            # A joint left at zero gain does not move to whatever goal it gets.
            silent = [name for name in others.unread if name not in self._limp_left]
            if silent:
                raise RuntimeError(
                    "Could not read the present position of: "
                    + ", ".join(silent)
                    + ". Nothing was written; check the bus and power, then retry."
                )
            goal.update(others.positions)
        goal.update(present)
        # A command-side IIR would blend the hold with its pre-limp state; write
        # it unfiltered, then resume the filter from the held pose.
        tuner: Any = driver
        iir_on = bool(getattr(tuner, "iir_enabled", False))
        if iir_on:
            alpha, motors = tuner.iir_alpha, getattr(tuner, "_iir_motors", None)
            tuner.set_iir(False)
        try:
            self._write_goal(driver, goal)
        finally:
            if iir_on:
                tuner.set_iir(True, alpha, sorted(motors) if motors else None)
        self._engine.set_leg_positions(goal)
        self._engine.set_neck_positions(goal)

    # ================================================================
    # ENGINE ACCESS (advanced)
    # ================================================================

    @property
    def engine(self) -> MotionEngine:
        """Direct access to the underlying :class:`MotionEngine`.

        For advanced use cases like custom gaits or IK experiments.
        """
        return self._engine
