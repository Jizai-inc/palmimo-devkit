"""Palmimo facade — motion commands, neck, choreography, compute-only step()."""

import threading
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any, cast

import pytest

import palmimo_sdk.robot as robot_module
from palmimo_sdk import (
    FaceDisplay,
    FaceDisplayConnectTimeoutError,
    HardwareErrorRead,
    HeadCamera,
    Microphone,
    Motion,
    MotionCancelled,
    NeckThermalState,
    Palmimo,
    RoutineStep,
    ServoDriver,
    Speaker,
    WakeAbortedError,
)
from palmimo_sdk.engine import MotionEngine
from palmimo_sdk.io.base import ServoPositions, ServoTelemetry
from palmimo_sdk.kinematics import LEG_MOTORS, leg_motors
from palmimo_sdk.overload import OVERLOAD_POLL_INTERVAL_S, SOFT_RETURN_GAIN
from palmimo_sdk.rail import RAIL_CONSECUTIVE
from palmimo_sdk.rearm import REARM_RETRY_INTERVAL_S
from palmimo_sdk.robot import NeckPitchDegrees, NeckPitchNormalized, NeckYawDegrees, NeckYawNormalized
from palmimo_sdk.telemetry import RECHECK_INTERVAL_S
from palmimo_sdk.thermal import NECK_COOL_C, NECK_HOT_C, NECK_MOTORS, NECK_STALE_S, NECK_WARM_C


def test_motion_commands_set_engine_motion() -> None:
    """Each command method switches the engine's motion."""
    robot = Palmimo()
    robot.forward()
    assert robot.motion == "forward"
    robot.dance()
    assert robot.motion == "dance"
    robot.stop()
    assert robot.motion == "idle"


def test_dance_knob_properties_roundtrip() -> None:
    """The dance knob properties pass through to the engine."""
    robot = Palmimo()
    robot.dance_speed = 0.02
    robot.dance_roll_deg = 7.0
    robot.dance_pivot_h = 130.0
    robot.dance_dwell = 0.3
    robot.dance_level_head = True
    assert robot.dance_speed == 0.02
    assert robot.dance_roll_deg == 7.0
    assert robot.dance_pivot_h == 130.0
    assert robot.dance_dwell == 0.3
    assert robot.dance_level_head is True
    assert robot.engine.dance_speed == 0.02  # reached the engine


def test_dance_sway_frames_end_on_an_extreme() -> None:
    """The sway frame count ends on an extreme (held side), not mid-swing, so the lingering hold lands there."""
    assert Palmimo._dance_sway_frames(0, 0.01) == 0  # nothing to sway
    assert Palmimo._dance_sway_frames(3, 0.0) == 0  # guard non-positive phase_inc
    for sways in (1, 2, 3, 4):
        pinc = 0.013
        n = Palmimo._dance_sway_frames(sways, pinc)
        end_phase = (n * pinc) % 1.0
        # Extremes live at phase 0.25 + k*0.5; the end must land on one of them.
        frac = (end_phase - 0.25) % 0.5
        assert min(frac, 0.5 - frac) < 0.02, f"sways={sways} end_phase={end_phase}"


def test_perform_dance_returns_to_neutral_and_idles() -> None:
    """perform_dance returns to neutral after the routine and ends in IDLE (compute-only)."""
    robot = Palmimo()  # compute-only: no real-time glide needed
    pos = robot.perform_dance(sways=0, end_hold=0.0, settle=0.0)
    assert len(pos) == 21
    assert robot.motion == "idle"
    # Eased home. neck_pitch1 settles at the trimmed rest center
    # (neck_rest_pitch_deg, introduced with the nod/head-shake gestures), not
    # raw servo neutral — same target return_to_neutral uses.
    center = robot._engine.neck_pitch_center()
    for name, t in pos.items():
        expected = center if name == "neck_pitch1" else 2048
        assert abs(t - expected) <= 2, (name, t, expected)


def test_perform_dance_cancelled_during_sway_leaves_motion_idle() -> None:
    """cancel() during the sway section aborts perform_dance() (raising
    MotionCancelled) but stop() still runs first, so the facade never stays
    parked in Motion.DANCE afterward."""
    calls = {"n": 0}

    def on_step(_pos: dict[str, int]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            robot.cancel()

    robot = Palmimo(fps=1000, on_step=on_step)
    with pytest.raises(MotionCancelled):
        robot.perform_dance(sways=5, end_hold=0.0, settle=0.0)
    assert robot.motion == "idle"


def test_perform_dance_cancelled_during_end_hold_leaves_motion_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    """cancel() during the (compute-only, no driver) end-hold sleep aborts
    perform_dance() and still leaves motion idle -- the end-hold section
    used to be an uninterruptible time.sleep()."""
    import time as _time

    robot = Palmimo(fps=1000, on_step=lambda _pos: None)

    real_sleep = _time.sleep
    calls = {"n": 0}

    def fake_sleep(seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            robot.cancel()
        real_sleep(min(seconds, 0.001))

    monkeypatch.setattr(robot_module.time, "sleep", fake_sleep)
    with pytest.raises(MotionCancelled):
        robot.perform_dance(sways=0, end_hold=1.0, settle=0.0)
    assert robot.motion == "idle"
    assert calls["n"] >= 1


def test_perform_dance_cancelled_during_settle_glide_leaves_motion_idle() -> None:
    """cancel() during a driver-backed timed settle glide aborts
    perform_dance() and still leaves motion idle -- the settle glide used to
    be an uninterruptible driver loop."""

    class _CancelOnFirstWriteDriver:
        is_connected = True

        def __init__(self) -> None:
            self.writes = 0

        def read_positions(self) -> dict[str, int]:
            names = [f"leg_{i}_{s}" for i in range(1, 7) for s in ("yaw", "pitch1", "pitch2")]
            names += ["neck_yaw", "neck_pitch1", "neck_pitch2"]
            return dict.fromkeys(names, 2048)

        def write_positions(self, positions: dict[str, int]) -> None:
            self.writes += 1
            if self.writes == 1:
                robot.cancel()

    driver = _CancelOnFirstWriteDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), fps=1000)
    with pytest.raises(MotionCancelled):
        robot.perform_dance(sways=0, end_hold=0.0, settle=0.2)
    assert robot.motion == "idle"


def test_step_returns_positions() -> None:
    """step() returns a position dict for all 21 motors."""
    robot = Palmimo()
    robot.forward()
    pos = robot.step()
    assert len(pos) == 21


def test_on_step_callback_is_invoked() -> None:
    """The on_step callback is invoked on every step()."""
    seen: list[dict[str, int]] = []
    robot = Palmimo(on_step=seen.append)
    robot.forward()
    robot.step_n(5)
    assert len(seen) == 5
    assert all(len(p) == 21 for p in seen)


def test_cancel_raises_motion_cancelled_mid_run() -> None:
    """cancel() aborts an in-flight run(), raising MotionCancelled — checked
    once per frame inside _pace, so it lands well before all steps complete."""
    seen: list[dict[str, int]] = []

    def on_step(pos: dict[str, int]) -> None:
        seen.append(pos)
        if len(seen) == 1:
            robot.cancel()

    robot = Palmimo(fps=1000, on_step=on_step)  # fast fps keeps the test quick
    robot.forward()
    with pytest.raises(MotionCancelled):
        robot.run(steps=50)
    assert len(seen) < 50  # aborted well short of the requested step count


def test_cancel_while_idle_does_not_carry_over_to_next_run() -> None:
    """A cancel() delivered with no run() in flight does not cancel the NEXT run()."""
    robot = Palmimo(fps=1000)
    robot.cancel()  # nothing running yet
    robot.forward()
    pos = robot.run(steps=5)  # must NOT raise: run()'s entry snapshot postdates the idle cancel
    assert len(pos) == 21
    assert robot.motion == "forward"


def test_run_snapshot_ignores_cancel_count_bumped_before_it_started() -> None:
    """A cancel() delivered before run() started doesn't count against the
    snapshot run() takes at its own entry -- the counter+snapshot scheme
    (see cancel()'s docstring) means only a cancel() AFTER entry can ever
    raise MotionCancelled inside this call."""
    robot = Palmimo(fps=1000)
    robot._cancel_count += 1  # a stale cancel from a completely separate earlier call
    robot.forward()
    pos = robot.run(steps=3)
    assert len(pos) == 21


def test_pace_ignores_cancels_that_predate_its_snapshot() -> None:
    """_pace() only reacts to cancel()s that ran AFTER the snapshot passed to
    it -- a snapshot taken after prior cancel() calls have already landed
    does not retroactively cancel this call. run(), perform_dance(), and
    play_realtime() all take their snapshot at their own entry, so they
    share this same "cancel only affects an in-flight call" semantics."""
    robot = Palmimo()
    robot.cancel()
    robot.cancel()
    snapshot = robot._cancel_count  # taken AFTER the cancels above
    last = robot._pace(iter([{"a": 1}, {"a": 2}]), fps=1000, cancel_snapshot=snapshot)
    assert last == {"a": 2}


def test_pace_raises_motion_cancelled_when_cancelled_mid_loop() -> None:
    """A cancel() arriving while _pace() is driving frames aborts at the next
    frame boundary, whichever paced entry point is running."""
    robot = Palmimo()
    snapshot = robot._cancel_count

    def frames() -> "Iterator[dict[str, int]]":
        yield {"a": 1}
        robot.cancel()
        yield {"a": 2}
        yield {"a": 3}

    with pytest.raises(MotionCancelled):
        robot._pace(frames(), fps=1000, cancel_snapshot=snapshot)


def test_cancel_between_run_entry_and_first_frame_is_never_lost() -> None:
    """The counter+snapshot design closes the historical clear()/set() race:
    a cancel() delivered right after run() takes its snapshot but before the
    very first frame is processed must still raise MotionCancelled. An
    Event-based design that cleared itself at the pacing loop's own entry
    could lose a cancel() landing in exactly this window (a concurrent
    set() racing the clear()); the counter has no clear() step to race
    against, so this can't happen here."""
    robot = Palmimo(fps=1000)
    original_step = robot.step
    calls = {"n": 0}

    def step_and_cancel_once() -> dict[str, int]:
        calls["n"] += 1
        if calls["n"] == 1:
            # Arrives after run()'s snapshot was already taken, before the
            # pacing loop's very first cancellation check.
            robot.cancel()
        return original_step()

    robot.step = step_and_cancel_once  # type: ignore[method-assign]  # deliberate monkeypatch to inject the race
    robot.forward()
    with pytest.raises(MotionCancelled):
        robot.run(steps=100)
    assert calls["n"] == 1  # aborted right after the very first frame


# ----------------------------------------------------------------------
# _arm_cancel_scope() / _disarm_cancel_scope() / _take_cancel_snapshot():
# closing the dispatch-to-entry cancel window.
# ----------------------------------------------------------------------


def test_arm_cancel_scope_records_current_count_and_disarm_clears_it() -> None:
    robot = Palmimo()
    robot.cancel()
    robot._arm_cancel_scope()
    assert robot._armed_snapshot == robot._cancel_count
    robot._disarm_cancel_scope()
    assert robot._armed_snapshot is None


def test_take_cancel_snapshot_consumes_and_clears_an_armed_scope() -> None:
    """_take_cancel_snapshot() returns the armed value (not a fresh read of
    the live counter) and resets the armed slot so it is consumed exactly
    once."""
    robot = Palmimo()
    robot._arm_cancel_scope()
    armed = robot._armed_snapshot
    robot.cancel()  # arrives after arming -- must still count as "after entry"
    assert robot._take_cancel_snapshot() == armed
    assert robot._armed_snapshot is None
    # A second call with nothing armed just reads the live counter.
    assert robot._take_cancel_snapshot() == robot._cancel_count


def test_armed_scope_catches_cancel_that_lands_before_run_entry() -> None:
    """A cancel() delivered after _arm_cancel_scope() but before run() is
    even entered must still raise MotionCancelled inside that run() --
    the structural fix for the "dispatch to run() entry" absorption window
    documented on cancel()."""
    robot = Palmimo(fps=1000)
    robot._arm_cancel_scope()
    robot.cancel()  # after arming, strictly before run() is entered
    robot.forward()
    with pytest.raises(MotionCancelled):
        robot.run(steps=50)


def test_armed_scope_catches_cancel_from_another_thread_before_run_entry() -> None:
    """Same contract as above, but the cancel() actually arrives from another
    thread -- the scenario _arm_cancel_scope() exists for (a caller about to
    dispatch run() onto a worker thread)."""
    robot = Palmimo(fps=1000)
    robot.forward()
    robot._arm_cancel_scope()

    cancelled = threading.Event()

    def cancel_from_other_thread() -> None:
        robot.cancel()
        cancelled.set()

    t = threading.Thread(target=cancel_from_other_thread)
    t.start()
    t.join(timeout=2.0)
    assert cancelled.is_set()

    with pytest.raises(MotionCancelled):
        robot.run(steps=50)


def test_disarm_cancel_scope_prevents_leaking_into_next_run() -> None:
    """Disarming resets the armed slot, so the historical "cancel while idle
    does not carry over" semantics are unaffected for a caller that never
    dispatches the armed call at all."""
    robot = Palmimo(fps=1000)
    robot._arm_cancel_scope()
    robot._disarm_cancel_scope()
    robot.cancel()  # unarmed at this point -- an ordinary idle cancel
    robot.forward()
    pos = robot.run(steps=5)  # must NOT raise
    assert len(pos) == 21


def test_unarmed_run_semantics_are_unchanged() -> None:
    """A direct run() call that never arms a scope behaves exactly like
    before: _take_cancel_snapshot() with nothing armed is just the live
    counter, identical to the old `self._cancel_count` read."""
    robot = Palmimo(fps=1000)
    assert robot._armed_snapshot is None
    robot.cancel()  # idle cancel, no scope armed
    robot.forward()
    pos = robot.run(steps=5)  # must NOT raise
    assert len(pos) == 21


# ----------------------------------------------------------------------
# cancel_checkpoint() / raise_if_cancelled(): the public counterparts of
# _take_cancel_snapshot() / _check_cancelled() for a hand-rolled control loop.
# ----------------------------------------------------------------------


def test_cancel_checkpoint_matches_take_cancel_snapshot() -> None:
    """cancel_checkpoint() is a thin public delegate to _take_cancel_snapshot()."""
    robot = Palmimo()
    robot.cancel()
    checkpoint = robot.cancel_checkpoint()
    assert checkpoint == robot._cancel_count


def test_raise_if_cancelled_raises_only_after_the_checkpoint() -> None:
    robot = Palmimo()
    checkpoint = robot.cancel_checkpoint()
    robot.raise_if_cancelled(checkpoint)  # nothing happened yet -- must not raise
    robot.cancel()
    with pytest.raises(MotionCancelled):
        robot.raise_if_cancelled(checkpoint)


def test_cancel_checkpoint_consumes_an_armed_scope() -> None:
    """cancel_checkpoint() shares _take_cancel_snapshot()'s armed-scope
    consumption, so a caller that armed a scope before dispatching a
    hand-rolled loop onto another thread still closes that dispatch-to-entry
    window."""
    robot = Palmimo()
    robot._arm_cancel_scope()
    armed = robot._armed_snapshot
    robot.cancel()  # arrives after arming, strictly before the checkpoint call
    checkpoint = robot.cancel_checkpoint()
    assert checkpoint == armed
    with pytest.raises(MotionCancelled):
        robot.raise_if_cancelled(checkpoint)


def test_bow_command_and_alias() -> None:
    """bow() and set_motion("bow") both select Motion.BOW."""
    robot = Palmimo()
    robot.bow()
    assert robot.motion == "bow"
    robot.stop()
    robot.set_motion("bow")
    assert robot.motion == "bow"


def test_stretch_command_and_alias() -> None:
    """stretch() and set_motion("stretch") both select Motion.STRETCH."""
    robot = Palmimo()
    robot.stretch()
    assert robot.motion == "stretch"
    robot.stop()
    robot.set_motion("stretch")
    assert robot.motion == "stretch"


def test_set_motion_rejects_unknown_name() -> None:
    """An unknown motion name raises ValueError."""
    robot = Palmimo()
    with pytest.raises(ValueError, match="Unknown motion"):
        robot.set_motion("moonwalk")


def test_wave_both_command_and_knobs_pass_through() -> None:
    """wave_both() and the _WAVE_BOTH knobs pass straight through to the engine."""
    robot = Palmimo()
    robot.wave_both()
    assert robot.motion == "wave_both"
    robot.wave_both_lean = 12
    robot.wave_both_noseup = 10
    robot.wave_both_mid_forward = 40
    robot.wave_both_yaw = 25
    robot.wave_both_size = 130
    robot.wave_both_intro_speed = 1.5
    robot.wave_both_phase = 0.25
    robot.wave_both_speed = 2.2
    robot.wave_both_decay = 0.85
    eng = robot._engine
    assert (
        eng.wave_both_lean,
        eng.wave_both_noseup,
        eng.wave_both_mid_forward,
        eng.wave_both_yaw,
        eng.wave_both_size,
        eng.wave_both_intro_speed,
        eng.wave_both_phase,
        eng.wave_both_speed,
        eng.wave_both_decay,
    ) == (12.0, 10.0, 40.0, 25.0, 130.0, 1.5, 0.25, 2.2, 0.85)
    # the read-back also reflects the engine's value
    assert robot.wave_both_mid_forward == 40.0


def test_clap_command_and_knobs_pass_through() -> None:
    """clap() / set_motion("clap") and the _CLAP knobs pass straight through to the engine."""
    robot = Palmimo()
    robot.clap()
    assert robot.motion == "clap"
    robot.stop()
    robot.set_motion("clap")
    assert robot.motion == "clap"
    robot.clap_count = 4
    robot.clap_period = 0.5
    robot.clap_gap = 20
    robot.clap_open = 120
    robot.clap_height = 100
    robot.clap_dwell = 0.2
    robot.clap_decay = 0.8
    robot.clap_intro_speed = 1.5
    eng = robot._engine
    assert (
        eng.clap_count,
        eng.clap_period,
        eng.clap_gap,
        eng.clap_open,
        eng.clap_height,
        eng.clap_dwell,
        eng.clap_decay,
        eng.clap_intro_speed,
    ) == (4, 0.5, 20.0, 120.0, 100.0, 0.2, 0.8, 1.5)
    assert robot.clap_gap == 20.0


def test_look_accepts_plain_float_as_normalized_backward_compat() -> None:
    """look()'s plain float arguments are still treated as normalized values (backward compat)."""
    robot = Palmimo()
    robot.look(pitch=0.5, yaw=-0.25)
    assert robot._engine._neck_target_pitch == pytest.approx(0.5)
    assert robot._engine._neck_target_yaw == pytest.approx(-0.25)


def test_look_accepts_normalized_value_object_passthrough() -> None:
    """NeckPitchNormalized/NeckYawNormalized pass through as normalized values (same as the float path)."""
    robot = Palmimo()
    robot.look(pitch=NeckPitchNormalized(0.5), yaw=NeckYawNormalized(-0.25))
    assert robot._engine._neck_target_pitch == pytest.approx(0.5)
    assert robot._engine._neck_target_yaw == pytest.approx(-0.25)


@pytest.mark.parametrize("bad_value", [-1.01, 1.01, 2.0])
def test_neck_pitch_normalized_rejects_out_of_range_at_construction(bad_value: float) -> None:
    """NeckPitchNormalized validates the [-1, 1] range at construction (the value object owns its own validation)."""
    with pytest.raises(ValueError, match=r"\[-1, 1\]"):
        NeckPitchNormalized(bad_value)


@pytest.mark.parametrize("bad_value", [-1.01, 1.01, 2.0])
def test_neck_yaw_normalized_rejects_out_of_range_at_construction(bad_value: float) -> None:
    """NeckYawNormalized validates the [-1, 1] range at construction."""
    with pytest.raises(ValueError, match=r"\[-1, 1\]"):
        NeckYawNormalized(bad_value)


def test_neck_normalized_accepts_boundary_values() -> None:
    """Exactly ±1.0 is accepted as a boundary value."""
    assert NeckPitchNormalized(1.0).value == 1.0
    assert NeckPitchNormalized(-1.0).value == -1.0
    assert NeckYawNormalized(1.0).value == 1.0
    assert NeckYawNormalized(-1.0).value == -1.0


def test_look_accepts_degrees_and_converts_via_real_neck_travel() -> None:
    """NeckPitchDegrees/NeckYawDegrees normalize by dividing by the engine's real range of
    motion (the per-axis *_TRAVEL_DEG), not a fixed angle.

    Specifying half the travel angle normalizes to 0.5, since the conversion is
    anchored to the actual range of motion.
    """
    robot = Palmimo()
    pitch_travel = MotionEngine.NECK_PITCH_TRAVEL_DEG
    yaw_travel = MotionEngine.NECK_YAW_TRAVEL_DEG
    robot.look(pitch=NeckPitchDegrees(pitch_travel / 2), yaw=NeckYawDegrees(-yaw_travel / 2))
    assert robot._engine._neck_target_pitch == pytest.approx(0.5)
    assert robot._engine._neck_target_yaw == pytest.approx(-0.5)


def test_look_degrees_at_full_travel_reaches_normalized_one() -> None:
    """Degrees exactly at the real range of motion normalize to ±1.0."""
    robot = Palmimo()
    pitch_travel = MotionEngine.NECK_PITCH_TRAVEL_DEG
    yaw_travel = MotionEngine.NECK_YAW_TRAVEL_DEG
    robot.look(pitch=NeckPitchDegrees(pitch_travel), yaw=NeckYawDegrees(-yaw_travel))
    assert robot._engine._neck_target_pitch == pytest.approx(1.0)
    assert robot._engine._neck_target_yaw == pytest.approx(-1.0)


def test_neck_pitch_degrees_beyond_travel_raises_value_error_at_construction() -> None:
    """A NeckPitchDegrees value beyond the real range of motion for that side raises
    ValueError instead of saturating (the value object owns its own validation).

    Chin-down (non-negative) and chin-up (negative) validate against different
    travels (see NeckPitchDegrees' docstring) -- without checking both sides,
    a regression collapsing them back to one symmetric bound would go unnoticed.
    """
    down_travel = MotionEngine.NECK_PITCH_TRAVEL_DEG
    up_travel = MotionEngine.NECK_PITCH_UP_TRAVEL_DEG
    with pytest.raises(ValueError, match="pitch"):
        NeckPitchDegrees(down_travel + 0.001)
    with pytest.raises(ValueError, match="pitch"):
        NeckPitchDegrees(-(up_travel + 0.001))


def test_neck_yaw_degrees_beyond_travel_raises_value_error_at_construction() -> None:
    """A NeckYawDegrees value beyond the real range of motion raises ValueError instead of saturating."""
    travel = MotionEngine.NECK_YAW_TRAVEL_DEG
    with pytest.raises(ValueError, match="yaw"):
        NeckYawDegrees(travel + 0.001)
    with pytest.raises(ValueError, match="yaw"):
        NeckYawDegrees(-(travel + 0.001))


def test_neck_degrees_accepts_boundary_value_exactly_at_travel() -> None:
    """A value exactly at the real range of motion is accepted as a boundary value (not
    rejected by floating-point rounding) -- pitch's chin-down and chin-up sides each
    at their own (different) travel."""
    down_travel = MotionEngine.NECK_PITCH_TRAVEL_DEG
    up_travel = MotionEngine.NECK_PITCH_UP_TRAVEL_DEG
    yaw_travel = MotionEngine.NECK_YAW_TRAVEL_DEG
    assert NeckPitchDegrees(down_travel).value == down_travel
    assert NeckPitchDegrees(-up_travel).value == -up_travel
    assert NeckYawDegrees(yaw_travel).value == yaw_travel
    assert NeckYawDegrees(-yaw_travel).value == -yaw_travel


def test_look_pitch_up_converts_via_the_larger_up_travel() -> None:
    """A negative (chin-up) NeckPitchDegrees normalizes by dividing by
    NECK_PITCH_UP_TRAVEL_DEG, not NECK_PITCH_TRAVEL_DEG -- the two differ because
    pitch2 extends the chin-up reach past pitch1's own travel (see
    NeckPitchDegrees' docstring). Using the wrong (smaller) travel would send the
    engine a normalized value short of what the caller actually asked for.
    """
    robot = Palmimo()
    up_travel = MotionEngine.NECK_PITCH_UP_TRAVEL_DEG
    robot.look(pitch=NeckPitchDegrees(-up_travel / 2))
    assert robot._engine._neck_target_pitch == pytest.approx(-0.5)
    robot.look(pitch=NeckPitchDegrees(-up_travel))
    assert robot._engine._neck_target_pitch == pytest.approx(-1.0)


def test_look_pitch_up_converts_via_the_engine_instances_live_reach() -> None:
    """The degrees->normalized conversion for a negative NeckPitchDegrees uses
    the engine INSTANCE's current chin-up reach (neck_pitch_up_reach_deg), not
    the class-level NECK_PITCH_UP_TRAVEL_DEG -- so overriding neck_pitch2_share
    (the documented way to retune the split) changes what a given degree value
    converts to.

    At the shipped default trim (15 deg), share=0.0's actual chin-up reach is
    ~11.4 deg (pitch1's own asymmetric band, not the ~26.4 deg symmetric
    NECK_PITCH_TRAVEL_DEG a same-value-as-share>0 fallback would have used) --
    without reading the live reach, this request would land far short of -1.0.
    """
    robot = Palmimo()
    robot._engine.neck_pitch2_share = 0.0
    reach = robot._engine.neck_pitch_up_reach_deg
    assert reach == pytest.approx(11.37, abs=0.1)
    robot.look(pitch=NeckPitchDegrees(-reach))
    assert robot._engine._neck_target_pitch == pytest.approx(-1.0)


def test_look_pitch_up_at_reach_converges_to_full_chin_up_at_non_default_trim() -> None:
    """A look(pitch=NeckPitchDegrees(-reach)) request, where reach is the engine
    instance's own neck_pitch_up_reach_deg, converges to the engine's actual
    full chin-up head-pitch offset even at a non-default rest trim -- not short
    of it. A property that overstated the real reach would silently saturate
    this request instead of reaching the angle the caller asked for.

    trim=20 (the max allowed rest trim) keeps the instance's live reach under
    NeckPitchDegrees' own class-level validation bound (NECK_PITCH_UP_TRAVEL_DEG,
    the shipped-default reach) -- the value object can only check against that
    class-level bound (see its docstring), so a trim producing a live reach
    beyond it would fail at construction before ever reaching the engine.
    """
    robot = Palmimo()
    robot._engine.neck_rest_pitch_deg = 20.0
    reach = robot._engine.neck_pitch_up_reach_deg
    robot.look(pitch=NeckPitchDegrees(-reach))
    robot.step_n(400)  # plenty of steps to fully converge

    engine = robot._engine
    pos = robot.positions
    head_total = (pos["neck_pitch1"] - engine.neck_pitch_center()) + engine.neck_pitch2_sign * (
        pos["neck_pitch2"] - engine.NEUTRAL
    )
    assert head_total == pytest.approx(-reach * engine.TICK_PER_DEG, abs=1)


def test_look_rejects_yaw_value_object_passed_as_pitch() -> None:
    """A value object for the wrong axis (a yaw value passed as pitch) is clearly rejected with TypeError."""
    robot = Palmimo()
    with pytest.raises(TypeError, match="YAW"):
        robot.look(pitch=NeckYawDegrees(5.0))  # type: ignore[arg-type]  # deliberately the wrong axis
    with pytest.raises(TypeError, match="YAW"):
        robot.look(pitch=NeckYawNormalized(0.5))  # type: ignore[arg-type]  # deliberately the wrong axis


def test_look_rejects_pitch_value_object_passed_as_yaw() -> None:
    """A value object for the wrong axis (a pitch value passed as yaw) is clearly rejected with TypeError."""
    robot = Palmimo()
    with pytest.raises(TypeError, match="PITCH"):
        robot.look(yaw=NeckPitchDegrees(5.0))  # type: ignore[arg-type]  # deliberately the wrong axis
    with pytest.raises(TypeError, match="PITCH"):
        robot.look(yaw=NeckPitchNormalized(0.5))  # type: ignore[arg-type]  # deliberately the wrong axis


def test_look_default_args_are_normalized_zero() -> None:
    """look() with no arguments is treated as normalized 0.0 (center)."""
    robot = Palmimo()
    robot.look()
    assert robot._engine._neck_target_pitch == pytest.approx(0.0)
    assert robot._engine._neck_target_yaw == pytest.approx(0.0)


def test_look_center_returns_neck_to_center() -> None:
    """The neck returns to neutral after look_center()."""
    robot = Palmimo()
    robot.look(pitch=1.0, yaw=-1.0)
    robot.step_n(40)
    robot.look_center()
    robot.step_n(40)
    pos = robot.positions
    assert pos["neck_pitch1"] == robot.engine.neck_pitch_center()  # front-facing includes the rest trim
    assert pos["neck_yaw"] == 2048


def test_play_yields_expected_frame_count() -> None:
    """play() yields round(duration * fps) frames (legacy tuple path)."""
    robot = Palmimo()
    frames = list(robot.play([("forward", 0.2), ("look_around", 0.2)], fps=60))
    assert len(frames) == round(0.2 * 60) * 2
    assert all(len(f) == 21 for f in frames)


def test_fps_and_dt_defaults() -> None:
    """The default control rate is 60fps, with dt = 1/60."""
    robot = Palmimo()
    assert robot.fps == 60
    assert robot.dt == pytest.approx(1 / 60)


def test_fps_is_customizable() -> None:
    """Specifying fps updates dt to match."""
    robot = Palmimo(fps=120)
    assert robot.fps == 120
    assert robot.dt == pytest.approx(1 / 120)


def test_non_positive_fps_rejected() -> None:
    """fps <= 0 raises ValueError."""
    with pytest.raises(ValueError, match="fps must be positive"):
        Palmimo(fps=0)


def test_run_steps_advances_expected_cycles() -> None:
    """run(steps=n) advances n control cycles and returns the final position."""
    seen: list[dict[str, int]] = []
    robot = Palmimo(on_step=seen.append, fps=1000)  # high fps minimizes sleep time
    robot.forward()
    final = robot.run(steps=10)
    assert len(seen) == 10
    assert len(final) == 21


def test_run_seconds_converts_via_fps() -> None:
    """run(seconds=) converts to round(seconds * fps) cycles."""
    seen: list[dict[str, int]] = []
    robot = Palmimo(on_step=seen.append, fps=100)
    robot.forward()
    robot.run(seconds=0.05)  # 0.05 * 100 = 5 cycles
    assert len(seen) == 5


def test_run_requires_exactly_one_argument() -> None:
    """Exactly one of seconds / steps must be given; both or neither raises ValueError."""
    robot = Palmimo()
    with pytest.raises(ValueError, match="exactly one"):
        robot.run()
    with pytest.raises(ValueError, match="exactly one"):
        robot.run(seconds=1.0, steps=10)


def test_run_rejects_negative_values() -> None:
    """A negative duration / step count raises ValueError."""
    robot = Palmimo()
    with pytest.raises(ValueError, match="seconds must be"):
        robot.run(seconds=-0.1)
    with pytest.raises(ValueError, match="steps must be"):
        robot.run(steps=-1)


def test_run_zero_returns_pose_without_stepping() -> None:
    """Zero cycles returns the current pose without stepping."""
    seen: list[dict[str, int]] = []
    robot = Palmimo(on_step=seen.append)
    pos = robot.run(steps=0)
    assert seen == []
    assert len(pos) == 21


def test_run_is_paced_by_control_rate() -> None:
    """run paces itself in real time according to fps (checked against a loose lower bound)."""
    robot = Palmimo(fps=200)
    robot.forward()
    start = time.perf_counter()
    robot.run(steps=20)  # expected ~= 0.1s
    elapsed = time.perf_counter() - start
    assert elapsed >= 0.05  # a generous lower bound that tolerates scheduler jitter


def test_play_typed_routine_frame_count() -> None:
    """A RoutineStep routine also yields round(duration * fps) frames."""
    robot = Palmimo()
    routine = [RoutineStep(Motion.FORWARD, 0.2), RoutineStep(Motion.DANCE, 0.1)]
    frames = list(robot.play(routine, fps=60))
    assert len(frames) == round(0.2 * 60) + round(0.1 * 60)
    assert all(len(f) == 21 for f in frames)


def test_run_and_play_agree_on_duration_to_steps() -> None:
    """The same duration's seconds->steps conversion agrees between run and play (both use round)."""
    seconds, fps = 0.125, 60  # 0.125 * 60 = 7.5 -> round=8 (int truncation would give 7, off by one)
    run_seen: list[dict[str, int]] = []
    runner = Palmimo(on_step=run_seen.append, fps=fps)
    runner.forward()
    runner.run(seconds=seconds)
    play_frames = list(Palmimo(fps=fps).play([RoutineStep(Motion.FORWARD, seconds)]))
    assert len(run_seen) == 8
    assert len(play_frames) == 8


def test_play_realtime_is_paced_by_control_rate() -> None:
    """play_realtime also paces itself in real time according to fps (checked against a loose lower bound)."""
    robot = Palmimo(fps=200)
    start = time.perf_counter()
    robot.play_realtime([RoutineStep(Motion.FORWARD, 0.1)])  # 20 frames ≈ 0.1s
    elapsed = time.perf_counter() - start
    assert elapsed >= 0.05


def test_play_realtime_fires_on_step_once_per_frame() -> None:
    """play_realtime fires on_step exactly once per frame (no double-firing)."""
    seen: list[dict[str, int]] = []
    robot = Palmimo(on_step=seen.append, fps=200)
    robot.play_realtime([RoutineStep(Motion.FORWARD, 0.05)])  # round(0.05 * 200) = 10
    assert len(seen) == 10


def test_play_defaults_to_facade_fps() -> None:
    """When play's fps is omitted, it uses the facade's fps."""
    robot = Palmimo(fps=30)
    frames = list(robot.play([RoutineStep(Motion.FORWARD, 1.0)]))
    assert len(frames) == 30


def test_neck_sweep_keeps_leg_motion_and_recenters() -> None:
    """neck_sweep keeps the leg motion running while sweeping the neck, then recenters when the cue ends."""
    robot = Palmimo()
    list(robot.play([RoutineStep(Motion.FORWARD, 0.3, neck_sweep=True)], fps=60))
    assert robot.motion == "forward"  # leg motion is preserved
    robot.stop()
    robot.step_n(60)  # after look_center, the neck settles to front-facing (including the rest trim)
    assert robot.positions["neck_yaw"] == 2048
    assert robot.positions["neck_pitch1"] == robot.engine.neck_pitch_center()


def test_play_rejects_unknown_legacy_name() -> None:
    """An unknown motion name in the legacy tuple form raises ValueError."""
    robot = Palmimo()
    with pytest.raises(ValueError, match="Unknown motion"):
        list(robot.play([("moonwalk", 0.1)]))


# ================================================================
# Neck gestures (nod / head_shake)
# ================================================================


def test_nod_and_head_shake_commands() -> None:
    """nod() / head_shake() switch the engine's motion."""
    robot = Palmimo()
    robot.nod()
    assert robot.motion == "nod"
    robot.head_shake()
    assert robot.motion == "head_shake"


def test_set_motion_accepts_gesture_names_and_alias() -> None:
    """set_motion accepts nod / head_shake / shake_head (an alias)."""
    robot = Palmimo()
    robot.set_motion("nod")
    assert robot.motion == "nod"
    robot.set_motion("shake_head")  # alias
    assert robot.motion == "head_shake"
    robot.set_motion("head_shake")
    assert robot.motion == "head_shake"


def test_gesture_knobs_delegate_to_engine() -> None:
    """The nod_* / shake_* knobs delegate to the engine with type conversion."""
    robot = Palmimo()
    robot.nod_amp_deg = 12
    robot.nod_period = 0.5
    robot.nod_count = 3
    robot.nod_decay = 0.7
    robot.shake_amp_deg = 15
    robot.shake_period = 0.35
    robot.shake_swings = 3
    robot.shake_decay = 0.9
    e = robot.engine
    assert (e.nod_amp_deg, e.nod_period, e.nod_count, e.nod_decay) == (12.0, 0.5, 3, 0.7)
    assert (e.shake_amp_deg, e.shake_period, e.shake_swings, e.shake_decay) == (15.0, 0.35, 3, 0.9)
    assert isinstance(e.nod_count, int) and isinstance(e.shake_swings, int)


class _PVRecorder:
    """Minimal driver stub that records set_profile_velocity_units calls."""

    is_connected = True

    def __init__(self) -> None:
        self.calls: list[tuple[int, tuple[str, ...] | None]] = []

    def write_positions(self, positions: dict[str, int]) -> None:
        pass

    def set_profile_velocity_units(self, value: int, motors: list[str] | None = None) -> None:
        self.calls.append((value, tuple(motors) if motors is not None else None))


def test_neck_gesture_pv_applied_and_restored() -> None:
    """During a gesture the three neck axes get PV=0, restored to the default PV on exit (same shape as wave tuning)."""
    driver = _PVRecorder()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()  # idle — no tuning traffic
    assert driver.calls == []
    robot.nod()
    robot.step()  # gesture enter -> PV=0 on the neck axes
    assert driver.calls == [(0, ("neck_pitch1", "neck_pitch2", "neck_yaw"))]
    robot.step()  # steady state -> no re-write
    assert len(driver.calls) == 1
    robot.stop()
    robot.step()  # gesture exit -> default PV restored
    assert driver.calls[-1] == (300, ("neck_pitch1", "neck_pitch2", "neck_yaw"))


def test_return_to_neutral_converges_with_rest_trim() -> None:
    """return_to_neutral converges to a pose that includes the neck's rest trim, without spinning to the safety cap."""
    seen: list[dict[str, int]] = []
    robot = Palmimo(on_step=seen.append)
    robot.forward()
    robot.step_n(30)
    robot.return_to_neutral()
    assert len(seen) - 30 < 120  # convergence detection kicks in (doesn't run to the cap=120)
    pos = robot.positions
    assert pos["neck_pitch1"] == robot.engine.neck_pitch_center()
    assert all(abs(t - 2048) <= 2 for n, t in pos.items() if n != "neck_pitch1")


def test_return_to_neutral_brings_pitch2_back_from_a_look_extreme() -> None:
    """return_to_neutral brings neck_pitch2 back to NEUTRAL once look() has released
    the neck -- without this, a joint the facade doesn't name explicitly (unlike
    neck_pitch1's rest-trim target) could be left stranded off-center."""
    robot = Palmimo()
    robot.look(pitch=1.0)
    robot.step_n(60)
    assert robot.positions["neck_pitch2"] != robot.engine.NEUTRAL
    robot.look_center()
    robot.return_to_neutral()
    assert robot.positions["neck_pitch2"] == robot.engine.NEUTRAL


class _GlideDriver:
    """Minimal driver with read/write/PV support, for verifying the timed-glide and wake paths."""

    is_connected = True

    def __init__(self, pose: int = 2048) -> None:
        self.pose = pose
        self.writes: list[dict[str, int]] = []
        self.pv_calls: list[tuple[int, tuple[str, ...] | None]] = []
        self.profile_velocity = 600  # a driver with a non-default PV

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def read_positions(self) -> dict[str, int]:
        names = [f"leg_{i}_{s}" for i in range(1, 7) for s in ("yaw", "pitch1", "pitch2")]
        names += ["neck_yaw", "neck_pitch1", "neck_pitch2"]
        return dict.fromkeys(names, self.pose)

    def write_positions(self, positions: dict[str, int]) -> None:
        self.writes.append(dict(positions))

    def set_profile_velocity_units(self, value: int, motors: list[str] | None = None) -> None:
        self.pv_calls.append((value, tuple(motors) if motors is not None else None))


def test_timed_return_seeds_neck_so_first_nod_does_not_snap(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a timed glide, the engine's neck is synced to the real pose, so the first nod doesn't snap."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _GlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.return_to_neutral(duration=0.1)
    rest = robot.engine.neck_pitch_center()
    # the engine's neck is seeded to the glide target (the rest-trim position)
    assert robot.positions["neck_pitch1"] == rest
    # the first frame of the initial nod starts near rest, not a snap away from it
    robot.nod()
    first = robot.step()
    assert abs(first["neck_pitch1"] - rest) < 20


def test_wake_targets_trimmed_neck_front(monkeypatch: pytest.MonkeyPatch) -> None:
    """wake()'s glide target is the neck's rest-trim position, not raw center (avoids a bow-like head bounce)."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _GlideDriver(pose=1900)
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.wake(duration=0.1)
    last = driver.writes[-1]
    assert abs(last["neck_pitch1"] - robot.engine.neck_pitch_center()) <= 1
    assert abs(last["leg_1_yaw"] - 2048) <= 1


class _DroopedNeckDriver(_GlideDriver):
    """_GlideDriver whose head rests drooped on the plate, with readable neck hardware errors."""

    def __init__(
        self,
        neck: dict[str, int],
        bits: dict[str, int] | None = None,
        *,
        follows: Sequence[str] = NECK_MOTORS,
        lag: int = 0,
    ) -> None:
        super().__init__(pose=1800)  # legs off neutral, so their glide shows
        self.neck = neck
        self.follows = tuple(follows)  # the neck motors the caught head lets move
        self.lag = lag  # writes a goal takes to show up in the read position
        self.bits = dict.fromkeys(NECK_MOTORS, 0) | (bits or {})
        self.latch_on_write: int | None = None
        self.gain_calls: list[tuple[int | None, tuple[str, ...] | None]] = []

    def read_positions(self) -> dict[str, int]:
        return super().read_positions() | self.neck

    def write_positions(self, positions: dict[str, int]) -> None:
        super().write_positions(positions)
        if len(self.writes) > self.lag:
            self.neck = self.neck | {n: self.writes[-1 - self.lag][n] for n in self.follows}
        if self.latch_on_write == len(self.writes):
            self.bits["neck_pitch1"] = 0x20

    def read_hardware_errors(self, motors: Sequence[str] | None = None) -> HardwareErrorRead:
        return HardwareErrorRead(errors={m: self.bits[m] for m in motors or NECK_MOTORS})

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        self.gain_calls.append((value, tuple(motors) if motors is not None else None))


_WEDGED_NECK = {"neck_pitch1": 2400, "neck_pitch2": 2200, "neck_yaw": 2048}


def test_wake_unhooks_a_drooped_neck_before_the_legs_rise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _DroopedNeckDriver(dict(_WEDGED_NECK))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    targets = robot._neutral_targets()
    robot.wake(duration=0.1)
    writes = driver.writes
    lift = writes.index(next(w for w in writes if w["neck_pitch1"] != 2400))
    assert [w["neck_pitch1"] for w in writes[:lift]] == [2400] * lift
    assert writes[lift - 1]["neck_pitch2"] == 2200 + robot_module._NECK_UNHOOK_TICKS
    legs_move = writes.index(next(w for w in writes if w["leg_1_pitch1"] != 1800))
    assert {n: writes[legs_move - 1][n] for n in NECK_MOTORS} == {n: targets[n] for n in NECK_MOTORS}
    assert writes[-1] == targets


def test_wake_glides_every_joint_together_when_the_neck_does_not_droop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _DroopedNeckDriver({"neck_pitch1": 2048, "neck_pitch2": 2200, "neck_yaw": 2048})
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.wake(duration=0.1)
    assert len(driver.writes) == round(0.1 * robot.fps)
    assert all(w["neck_pitch2"] >= 2048 for w in driver.writes)


def test_wake_relieves_the_goals_and_raises_when_the_neck_latches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _DroopedNeckDriver(dict(_WEDGED_NECK))
    driver.latch_on_write = 40
    robot = Palmimo(driver=cast(ServoDriver, driver))
    with pytest.raises(WakeAbortedError) as excinfo:
        robot.wake(duration=0.1)
    assert excinfo.value.latched == {"neck_pitch1": 0x20}
    assert driver.writes[-1] == driver.read_positions()
    assert all(w["leg_1_pitch1"] == 1800 for w in driver.writes)
    assert robot.positions == driver.read_positions()


def test_wake_waits_for_a_trailing_neck_to_clear_the_edge_before_lifting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _DroopedNeckDriver(dict(_WEDGED_NECK), lag=45)  # ~0.75 s at 60 fps, as on hardware
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.wake(duration=0.1)
    lift = driver.writes.index(next(w for w in driver.writes if w["neck_pitch1"] != 2400))
    assert lift > round(robot_module._NECK_UNHOOK_S * robot.fps)  # kept pushing past the ramp
    assert driver.writes[lift - 1 - driver.lag]["neck_pitch2"] >= 2200 + robot_module._NECK_UNHOOK_CLEAR
    assert driver.writes[-1] == robot._neutral_targets()


@pytest.mark.parametrize(
    ("follows", "stuck"),
    [((), "neck_pitch2 got only"), (("neck_pitch2", "neck_yaw"), "neck_pitch1 reached only")],
    ids=["cannot_push_forward", "cannot_lift"],
)
def test_wake_relieves_the_goals_and_raises_when_the_head_stays_caught(
    monkeypatch: pytest.MonkeyPatch, follows: tuple[str, ...], stuck: str
) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _DroopedNeckDriver(dict(_WEDGED_NECK), follows=follows)
    robot = Palmimo(driver=cast(ServoDriver, driver))
    with pytest.raises(WakeAbortedError, match=stuck) as excinfo:
        robot.wake(duration=0.1)
    assert excinfo.value.latched == {}
    assert driver.writes[-1] == driver.read_positions()
    assert all(w["leg_1_pitch1"] == 1800 for w in driver.writes)


def test_wake_lifts_past_a_latch_that_predates_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _DroopedNeckDriver(dict(_WEDGED_NECK), bits={"neck_yaw": 0x04})
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.wake(duration=0.1)
    assert driver.writes[-1] == robot._neutral_targets()


class _GainGlideDriver(_GlideDriver):
    """_GlideDriver that can also ramp Position_P_Gain, for the sleep/wake path."""

    def __init__(self, pose: int = 2048) -> None:
        super().__init__(pose)
        self.gain_calls: list[tuple[int | None, tuple[str, ...] | None]] = []

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        self.gain_calls.append((value, tuple(motors) if motors is not None else None))


def test_sleep_ramps_the_legs_down_to_where_wake_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two have to meet: sleep's end gain is wake's start gain, or waking
    would either jolt (gap upward) or sag further (gap downward)."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _GainGlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))

    robot.sleep(duration=0.1)

    written = [value for value, motors in driver.gain_calls if motors and "leg_1_yaw" in motors]
    assert written, "the legs never had their gain written"
    # None means "restore the driver default", which the ramp must never do:
    # it would hand the legs full stiffness partway down.
    assert all(gain is not None for gain in written), "the ramp wrote a restore-to-default"
    leg_gains = cast(list[int], written)
    assert leg_gains == sorted(leg_gains, reverse=True), "the leg gain must fall, not rise"
    # Read the constant rather than repeat it: a literal here would keep passing
    # if wake's start moved, which is the one thing this test exists to catch.
    assert leg_gains[-1] == robot_module._WAKE_START_GAIN


def test_sleep_softens_the_neck_last_so_the_head_eases_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """The neck is released after the glide, not during it -- softening it mid-glide
    drops the head while the body is still moving."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _GainGlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))

    robot.sleep(duration=0.1)

    neck_indices = [i for i, (_, motors) in enumerate(driver.gain_calls) if motors and "neck_yaw" in motors]
    leg_indices = [i for i, (_, motors) in enumerate(driver.gain_calls) if motors and "leg_1_yaw" in motors]
    assert neck_indices, "the neck was never softened"
    assert min(neck_indices) > max(leg_indices)
    written = [driver.gain_calls[i][0] for i in neck_indices]
    assert all(gain is not None for gain in written), "the ramp wrote a restore-to-default"
    neck_gains = cast(list[int], written)
    assert neck_gains == sorted(neck_gains, reverse=True)


def test_sleep_glides_to_neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _GainGlideDriver(pose=1900)
    robot = Palmimo(driver=cast(ServoDriver, driver))

    robot.sleep(duration=0.1)

    assert abs(driver.writes[-1]["leg_1_yaw"] - 2048) <= 1


def test_sleep_leaves_the_peripherals_open() -> None:
    """The whole point: a sleeping robot can still hear "wake up". disconnect()
    closes the mic and camera, so sleep must not be built on it."""

    class _Closeable:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    mic, camera = _Closeable(), _Closeable()
    driver = _GainGlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), mic=cast(Any, mic), camera=cast(Any, camera))

    robot.sleep(duration=0.1)

    assert driver.gain_calls, "sleep did not actually run"
    assert not mic.closed
    assert not camera.closed


def test_sleep_without_a_driver_is_a_no_op() -> None:
    Palmimo().sleep()  # must not raise


def test_sleep_rejects_a_non_positive_duration() -> None:
    driver = _GainGlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    with pytest.raises(ValueError, match="duration"):
        robot.sleep(duration=0)


@pytest.mark.parametrize("end_gain", [0, -1, 901])
def test_sleep_rejects_an_end_gain_outside_the_holding_range(end_gain: int) -> None:
    """Zero is torque with no holding force -- the legs fold under the body,
    which is the outcome the docstring promises against. Above the running gain
    the "ramp down" is a ramp up."""
    driver = _GainGlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    with pytest.raises(ValueError, match="end_gain"):
        robot.sleep(duration=0.1, end_gain=end_gain)


def test_sleep_holds_the_neck_where_it_is_rather_than_commanding_neutral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_park_neck drops the neck gain straight after. A goal the head cannot hold
    at that gain is a stored error, and the next gain write snaps the head up out
    of it -- so the neck's goal must stay on the pose it is already holding."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _GainGlideDriver(pose=1700)  # head down, well away from neutral
    robot = Palmimo(driver=cast(ServoDriver, driver))

    robot.sleep(duration=0.1)

    assert driver.writes, "sleep never wrote a frame"
    for frame in driver.writes:
        # Present in every frame: omitting the key is not the same as leaving the
        # neck alone -- a driver backfills an unnamed motor with NEUTRAL.
        assert frame["neck_yaw"] == 1700
        assert frame["neck_pitch1"] == 1700


def test_sleep_releases_gesture_tuning_so_the_next_step_cannot_restore_the_gain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wave leaves Position_P_Gain raised globally and _gesture_tuned stale.
    Carried through sleep, the first step() afterwards takes the release branch
    and restores the default gain on a neck just walked down to limp."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)

    class _WaveTunableDriver(_GainGlideDriver):
        """The wave's tuning needs IIR too, or _sync_gesture_tuning skips it."""

        def set_iir(self, enabled: bool, weight: float = 0.0, motors: list[str] | None = None) -> None:
            pass

    driver = _WaveTunableDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.wave()
    robot.step()  # applies the wave's RAM tuning
    assert robot._gesture_tuned is not None, "the wave never tuned; the test proves nothing"

    robot.sleep(duration=0.1)

    assert robot._gesture_tuned is None, "sleep left the wave's tuning applied"
    # The release must land before the ramp, not after it: a restore-to-default
    # in the middle would hand the legs full stiffness partway down.
    restores = [i for i, (value, _) in enumerate(driver.gain_calls) if value is None]
    ramp = [i for i, (value, motors) in enumerate(driver.gain_calls) if value is not None and motors]
    assert restores and ramp
    assert max(restores) < min(ramp)


def test_sleep_parks_the_neck_even_when_a_write_fails_partway(monkeypatch: pytest.MonkeyPatch) -> None:
    """EIO mid-glide is a documented failure on this bus. It must not skip the
    soft release, nor leave the engine believing a pose never reached."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)

    class _FailsPartway(_GainGlideDriver):
        def write_positions(self, positions: dict[str, int]) -> None:
            super().write_positions(positions)
            if len(self.writes) == 2:
                raise OSError("[Errno 5] Input/output error")

    driver = _FailsPartway(pose=1900)
    robot = Palmimo(driver=cast(ServoDriver, driver))

    with pytest.raises(OSError, match="Input/output error"):
        robot.sleep(duration=1.0)

    neck_softened = [value for value, motors in driver.gain_calls if motors and "neck_yaw" in motors]
    assert neck_softened, "the neck was left held up after the failure"
    # The engine must believe the last frame actually written, not the neutral
    # target: seeding the target would make the next step() jump the remainder.
    assert robot._engine.get_positions()["leg_1_yaw"] == driver.writes[-1]["leg_1_yaw"]


def test_sleep_still_goes_limp_without_position_sense(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the glide needs feedback. DynamixelDriver.read_positions returns {}
    whenever a batch read drops -- routine on this bus -- so a fallback that
    commanded neutral at full stiffness and skipped the ramp would turn a
    transient read failure into "snap upright and stiffen"."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)

    class _NoSense(_GainGlideDriver):
        def read_positions(self) -> dict[str, int]:
            return {}  # what the real driver returns on a dropped sync_read

    driver = _NoSense()
    robot = Palmimo(driver=cast(ServoDriver, driver))

    robot.sleep(duration=0.1)

    leg_ramp = [value for value, motors in driver.gain_calls if motors and "leg_1_yaw" in motors]
    assert leg_ramp, "the gain was never ramped down"
    assert leg_ramp[-1] == robot_module._WAKE_START_GAIN
    neck = [i for i, (_, motors) in enumerate(driver.gain_calls) if motors and "neck_yaw" in motors]
    assert neck, "the neck was never released"
    # The neck must not be on the leg ramp: _park_neck's ladder starts at 700,
    # so ramping it to 300 first would jolt the head UP before letting it down.
    assert not any(motors and "neck_yaw" in motors and "leg_1_yaw" in motors for _, motors in driver.gain_calls)
    # No position command: there is no sensed pose to glide from, and commanding
    # neutral at whatever gain the robot currently has is a snap, not a sleep.
    assert driver.writes == []


def test_sleep_leaves_the_neck_goal_where_the_head_came_to_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    """_park_neck lets the head down onto the top plate, so the goal it held
    during the glide is now far from where the head is. wake() raises the neck
    gain BEFORE writing a position, so that stored error would come out as a
    slam."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)

    class _HeadDrops(_GainGlideDriver):
        """Reports the head resting on the plate once the neck has gone limp."""

        def read_positions(self) -> dict[str, int]:
            poses = super().read_positions()
            if any(motors and "neck_yaw" in motors for _, motors in self.gain_calls):
                poses = {n: (1500 if n in ("neck_yaw", "neck_pitch1") else p) for n, p in poses.items()}
            return poses

    driver = _HeadDrops(pose=2048)
    robot = Palmimo(driver=cast(ServoDriver, driver))

    robot.sleep(duration=0.1)

    assert driver.writes[-1]["neck_yaw"] == 1500, "the neck goal was left where the head no longer is"
    # The legs keep the pose the glide landed on; the settle write must not
    # re-command them (write_positions backfills an unnamed motor with NEUTRAL).
    assert abs(driver.writes[-1]["leg_1_yaw"] - 2048) <= 1
    assert robot._engine.get_positions()["neck_yaw"] == 1500


def test_neck_gesture_pv_restores_to_driver_default() -> None:
    """PV restoration reverts to the driver's own default (e.g. 600), not a hardcoded 300."""
    driver = _GlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.nod()
    robot.step()  # enter -> PV=0
    robot.stop()
    robot.step()  # exit -> restore
    assert driver.pv_calls[0][0] == 0
    assert driver.pv_calls[-1][0] == 600


def test_gesture_tuning_flag_resets_on_reconnect() -> None:
    """After reconnecting, PV tuning tracking is cleared and reapplied on the next gesture."""
    driver = _GlideDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), auto_wake=False)  # wake glide is not under test here
    robot.nod()
    robot.step()  # PV=0 applied (flag set to True)
    robot.disconnect()
    robot.connect()  # connect is expected to rewrite the default PV
    n_before = len(driver.pv_calls)
    robot.nod()
    robot.step()
    assert len(driver.pv_calls) > n_before  # not skipped due to a stale flag
    assert driver.pv_calls[-1][0] == 0


def test_bow_completes_at_custom_fps() -> None:
    """Even with Palmimo(fps=30), BOW completes at its nominal duration (in seconds), legs return to
    neutral and the neck returns to its rest center."""
    robot = Palmimo(fps=30)
    robot.bow()
    e = robot.engine
    total = e.bow_enter_s + e.bow_hold_s + e.bow_exit_s
    robot.step_n(round((total + 1.0) * 30))
    pos = robot.positions
    assert pos["neck_pitch1"] == e.neck_pitch_center()
    assert all(abs(t - e.NEUTRAL) <= 2 for k, t in pos.items() if k != "neck_pitch1")


def test_play_fps_override_restores_engine_dt() -> None:
    """play(fps=...) swaps engine.dt only during playback and restores it afterward."""
    robot = Palmimo()  # fps=60
    baseline = robot.engine.dt
    list(robot.play([RoutineStep(Motion.BOW, seconds=0.2)], fps=30))
    assert robot.engine.dt == baseline


# ----------------------------------------------------------------------
# FaceDisplay bundling (Palmimo owns and exposes display symmetrically to driver)
# ----------------------------------------------------------------------


class RecordingDriver(ServoDriver):
    """Driver double that records its connect/disconnect calls."""

    def __init__(self) -> None:
        self._connected = False
        self.events: list[str] = []

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        self._connected = True
        self.events.append("connect")

    def disconnect(self) -> None:
        self._connected = False
        self.events.append("disconnect")

    def _write_positions(self, positions: dict[str, int]) -> None:
        pass


class FakeFace:
    """FaceDisplay-compatible duck type. Records connect/wake/idle/disconnect/set_expression."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.connected = False

    def connect(self) -> None:
        self.connected = True
        self.calls.append(("connect", ()))

    def wake(self) -> str:
        self.calls.append(("wake", ()))
        return "OK WAKE"

    def idle(self) -> str:
        self.calls.append(("idle", ()))
        return "OK IDLE"

    def disconnect(self) -> None:
        self.connected = False
        self.calls.append(("disconnect", ()))

    def set_expression(self, name: str, hold_ms: int = 0) -> str:
        self.calls.append(("set_expression", (name, hold_ms)))
        return f"OK {name.upper()}"


def test_display_property_exposes_attached_face() -> None:
    """The display property gives access to the injected face (symmetric with driver)."""
    face = FakeFace()
    assert Palmimo(display=cast(FaceDisplay, face)).display is face
    assert Palmimo().display is None


def test_connect_with_display_opens_and_wakes() -> None:
    """connect() connects then wakes the display (works standalone even with driver=None)."""
    face = FakeFace()
    Palmimo(display=cast(FaceDisplay, face)).connect()
    assert [n for n, _ in face.calls] == ["connect", "wake"]
    assert face.connected is True


def test_disconnect_with_display_idles_and_closes() -> None:
    """disconnect() idles then disconnects the display (closes with a neutral face)."""
    face = FakeFace()
    robot = Palmimo(display=cast(FaceDisplay, face))
    robot.connect()
    robot.disconnect()
    assert [n for n, _ in face.calls] == ["connect", "wake", "idle", "disconnect"]
    assert face.connected is False


def test_display_only_context_manager_runs_full_ceremony() -> None:
    """with Palmimo(display=): enter does connect+wake, exit does idle+disconnect."""
    face = FakeFace()
    with Palmimo(display=cast(FaceDisplay, face)):
        pass
    assert [n for n, _ in face.calls] == ["connect", "wake", "idle", "disconnect"]


def test_connect_auto_wake_noops_without_driver() -> None:
    """auto_wake (the default) triggers Palmimo.wake(), which itself no-ops without a driver — a
    display-only (or otherwise driver-less) facade's connect() must succeed without error."""
    face = FakeFace()
    robot = Palmimo(display=cast(FaceDisplay, face))  # auto_wake=True (default), no driver attached
    robot.connect()
    assert robot.is_connected is False  # no driver to connect
    assert face.connected is True


def test_disconnect_swallows_display_errors() -> None:
    """A display I/O failure doesn't take down the whole disconnect (best-effort)."""

    class FlakyFace(FakeFace):
        def idle(self) -> str:
            self.calls.append(("idle", ()))
            raise RuntimeError("USB unplugged")

        def disconnect(self) -> None:
            self.calls.append(("disconnect", ()))
            raise RuntimeError("USB unplugged")

    face = FlakyFace()
    robot = Palmimo(display=cast(FaceDisplay, face))
    robot.connect()
    robot.disconnect()  # the exception doesn't escape
    names = [n for n, _ in face.calls]
    assert "idle" in names and "disconnect" in names


def test_set_expression_delegates_to_display() -> None:
    """set_expression calls display.set_expression(name, hold_ms) and returns its reply."""
    face = FakeFace()
    reply = Palmimo(display=cast(FaceDisplay, face)).set_expression("happy", hold_ms=3000)
    assert ("set_expression", ("happy", 3000)) in face.calls
    assert reply == "OK HAPPY"


def test_set_expression_without_display_is_noop() -> None:
    """Without a display attached, set_expression is a no-op that returns None (same shape as set_p_gain)."""
    assert Palmimo().set_expression("happy") is None


def test_connect_never_arms_the_driver_when_display_fails() -> None:
    """When display startup fails, connect() re-raises without ever arming the driver.

    On the ``with`` path, __exit__ never runs if __enter__ raises, so connect()
    must not leave anything open behind the error.
    """

    class BoomFace(FakeFace):
        def wake(self) -> str:
            self.calls.append(("wake", ()))
            raise RuntimeError("serial boom")

    driver = RecordingDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), display=cast(FaceDisplay, BoomFace()))
    with pytest.raises(RuntimeError, match="serial boom"):
        robot.connect()
    # peripherals open before the driver, so a failing one leaves torque off.
    assert driver.events == []
    assert driver.is_connected is False


def test_disconnect_waits_for_a_connect_still_running_on_another_thread() -> None:
    wake_entered = threading.Event()
    release_wake = threading.Event()

    class SlowWakeRobot(Palmimo):
        def wake(self, *args: Any, **kwargs: Any) -> None:
            wake_entered.set()
            release_wake.wait(timeout=5)
            super().wake(*args, **kwargs)

    driver = RecordingDriver()
    robot = SlowWakeRobot(driver=cast(ServoDriver, driver))
    connecting = threading.Thread(target=robot.connect)
    connecting.start()
    disconnecting = threading.Thread(target=robot.disconnect)
    try:
        assert wake_entered.wait(timeout=5)
        disconnecting.start()
        disconnecting.join(timeout=0.2)
        assert disconnecting.is_alive()
        assert driver.events == ["connect"]
    finally:
        release_wake.set()
        connecting.join(timeout=5)
        if disconnecting.ident is not None:
            disconnecting.join(timeout=5)
    assert driver.events == ["connect", "disconnect"]


def test_connect_keeps_torque_off_while_a_peripheral_stalls() -> None:
    camera_opening = threading.Event()
    release_open = threading.Event()

    class StallingCamera(FakeCamera):
        def open(self) -> None:
            camera_opening.set()
            release_open.wait(timeout=5)
            super().open()

    driver = RecordingDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), camera=cast(HeadCamera, StallingCamera()))
    connecting = threading.Thread(target=robot.connect)
    connecting.start()
    try:
        assert camera_opening.wait(timeout=5)
        assert driver.events == []
    finally:
        release_open.set()
        connecting.join(timeout=5)
    assert driver.events == ["connect"]


def test_connect_stops_when_disconnect_runs_on_the_connecting_thread_mid_connect() -> None:
    driver = RecordingDriver()
    robot: Palmimo

    class DisconnectingCamera(FakeCamera):
        def open(self) -> None:
            robot.disconnect()
            super().open()

    camera = DisconnectingCamera()
    robot = Palmimo(driver=cast(ServoDriver, driver), camera=cast(HeadCamera, camera))

    with pytest.raises(RuntimeError, match="interrupted by disconnect"):
        robot.connect()
    assert driver.events.count("connect") == 0
    assert camera.is_open is False


def test_a_connect_that_starts_while_disconnect_runs_does_not_arm_the_driver() -> None:
    disconnecting_driver = threading.Event()
    release_disconnect = threading.Event()

    class SlowDisconnectDriver(RecordingDriver):
        def disconnect(self) -> None:
            disconnecting_driver.set()
            release_disconnect.wait(timeout=5)
            super().disconnect()

    driver = SlowDisconnectDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.connect()
    outcome: list[BaseException | None] = []

    def connect() -> None:
        try:
            robot.connect()
            outcome.append(None)
        except BaseException as exc:
            outcome.append(exc)

    disconnecting = threading.Thread(target=robot.disconnect)
    disconnecting.start()
    connecting = threading.Thread(target=connect)
    try:
        assert disconnecting_driver.wait(timeout=5)
        connecting.start()
        # Let connect() read the lifecycle state and block on the lock. Too short
        # a wait can only make this test fail, never pass wrongly.
        connecting.join(timeout=0.2)
        assert connecting.is_alive()
    finally:
        release_disconnect.set()
        disconnecting.join(timeout=5)
        connecting.join(timeout=5)

    assert isinstance(outcome[0], RuntimeError)
    assert driver.events == ["connect", "disconnect"]


def test_a_connect_waiting_for_the_lock_while_a_disconnect_comes_and_goes_does_not_arm_the_driver() -> None:
    driver = RecordingDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver))
    connect_waiting = threading.Event()
    let_connect_in = threading.Event()
    real_lock = robot._lifecycle_lock

    class GatedLock:
        """Holds the connecting thread at the lock until the test lets it in."""

        def __enter__(self) -> bool:
            if threading.current_thread() is connecting:
                connect_waiting.set()
                let_connect_in.wait(timeout=5)
            return real_lock.__enter__()

        def __exit__(self, *exc: Any) -> None:
            real_lock.__exit__(*exc)

    robot._lifecycle_lock = GatedLock()  # type: ignore[assignment]
    outcome: list[BaseException | None] = []

    def connect() -> None:
        try:
            robot.connect()
            outcome.append(None)
        except BaseException as exc:
            outcome.append(exc)

    connecting = threading.Thread(target=connect)
    connecting.start()
    try:
        assert connect_waiting.wait(timeout=5)
        robot.disconnect()
    finally:
        let_connect_in.set()
        connecting.join(timeout=5)

    assert isinstance(outcome[0], RuntimeError)
    assert driver.events == ["disconnect"]


def test_connect_disarms_an_already_connected_driver_when_a_peripheral_fails() -> None:
    class BoomCamera(FakeCamera):
        def open(self) -> None:
            raise RuntimeError("camera boom")

    driver = RecordingDriver()
    driver.connect()
    robot = Palmimo(driver=cast(ServoDriver, driver), camera=cast(HeadCamera, BoomCamera()))

    with pytest.raises(RuntimeError, match="camera boom"):
        robot.connect()
    assert driver.events == ["connect", "disconnect"]
    assert driver.is_connected is False


def test_connect_never_arms_the_driver_when_display_connect_times_out() -> None:
    """On a dev machine with no robot attached, the driver connects fine but the
    face display's serial probe never responds. connect() must give up (rather than hang)
    without having armed the driver, same as any other peripheral failure."""
    never_return = threading.Event()  # never set -> the serial open blocks "forever"

    def hanging_serial_factory(port: str, baudrate: int, timeout: float = 1.0) -> Any:
        never_return.wait()
        raise AssertionError("unreachable within the test's lifetime")  # pragma: no cover

    driver = RecordingDriver()
    display = FaceDisplay(port="COM_HANG", serial_factory=hanging_serial_factory, connect_timeout=0.05)
    robot = Palmimo(driver=driver, display=display)

    start = time.perf_counter()
    with pytest.raises(FaceDisplayConnectTimeoutError, match="COM_HANG"):
        robot.connect()
    elapsed = time.perf_counter() - start

    assert elapsed < 2.0, "connect() should fail fast, not hang"
    # peripherals open before the driver, so a failing one leaves torque off.
    assert driver.events == []
    assert driver.is_connected is False
    assert not display.is_connected


# ----------------------------------------------------------------------
# Speaker bundling (Palmimo owns and exposes speaker symmetrically to driver/display)
# ----------------------------------------------------------------------


class FakeSpeaker:
    """Speaker-compatible duck type. Records open/say/close calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.opened = False

    def open(self) -> None:
        self.opened = True
        self.calls.append(("open", ()))

    def say(self, text: str, lang: str | None = None) -> str:
        self.calls.append(("say", (text, lang)))
        return "OK"

    def stop(self) -> None:
        self.calls.append(("stop", ()))

    def close(self) -> None:
        self.opened = False
        self.calls.append(("close", ()))


def test_speaker_property_exposes_attached_speaker() -> None:
    """The speaker property gives access to the injected speaker (symmetric with driver/display)."""
    spk = FakeSpeaker()
    assert Palmimo(speaker=cast(Speaker, spk)).speaker is spk
    assert Palmimo().speaker is None


def test_has_connectable_resource_reflects_attachments() -> None:
    """has_connectable_resource is True if either display or speaker is attached, False if all are None."""
    assert not Palmimo().has_connectable_resource  # compute-only
    assert Palmimo(display=cast(FaceDisplay, FakeFace())).has_connectable_resource
    assert Palmimo(speaker=cast(Speaker, FakeSpeaker())).has_connectable_resource


def test_connect_opens_speaker() -> None:
    """connect() calls speaker.open() (works standalone even with driver=None)."""
    spk = FakeSpeaker()
    Palmimo(speaker=cast(Speaker, spk)).connect()
    assert [n for n, _ in spk.calls] == ["open"]
    assert spk.opened is True


def test_disconnect_closes_speaker() -> None:
    """disconnect() calls speaker.close()."""
    spk = FakeSpeaker()
    robot = Palmimo(speaker=cast(Speaker, spk))
    robot.connect()
    robot.disconnect()
    assert [n for n, _ in spk.calls] == ["open", "close"]
    assert spk.opened is False


def test_speaker_only_context_manager_runs_full_ceremony() -> None:
    """with Palmimo(speaker=): enter does open, exit does close."""
    spk = FakeSpeaker()
    with Palmimo(speaker=cast(Speaker, spk)):
        pass
    assert [n for n, _ in spk.calls] == ["open", "close"]


def test_disconnect_swallows_speaker_errors() -> None:
    """A speaker.close() failure doesn't take down the whole disconnect (best-effort)."""

    class FlakySpeaker(FakeSpeaker):
        def close(self) -> None:
            self.calls.append(("close", ()))
            raise RuntimeError("device hang")

    spk = FlakySpeaker()
    robot = Palmimo(speaker=cast(Speaker, spk))
    robot.connect()
    robot.disconnect()  # the exception doesn't escape
    assert "close" in [n for n, _ in spk.calls]


def test_say_delegates_to_speaker() -> None:
    """say calls speaker.say(text, lang)."""
    spk = FakeSpeaker()
    Palmimo(speaker=cast(Speaker, spk)).say("こんにちは", lang="ja")
    assert ("say", ("こんにちは", "ja")) in spk.calls


def test_say_without_speaker_is_noop() -> None:
    """Without a speaker attached, say is a no-op that returns None (same shape as set_expression)."""
    assert Palmimo().say("hello") is None


def test_stop_speech_delegates_to_speaker() -> None:
    """stop_speech() calls speaker.stop() (barge-in support)."""
    spk = FakeSpeaker()
    Palmimo(speaker=cast(Speaker, spk)).stop_speech()
    assert ("stop", ()) in spk.calls


def test_stop_speech_without_speaker_is_noop() -> None:
    """Without a speaker attached, stop_speech() is a safe no-op."""
    Palmimo().stop_speech()  # must not raise


def test_connect_never_arms_the_driver_when_speaker_open_fails() -> None:
    """When speaker.open() fails, connect() re-raises without ever arming the driver."""

    class BoomSpeaker(FakeSpeaker):
        def open(self) -> None:
            self.calls.append(("open", ()))
            raise RuntimeError("piper boom")

    driver = RecordingDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), speaker=cast(Speaker, BoomSpeaker()))
    with pytest.raises(RuntimeError, match="piper boom"):
        robot.connect()
    # speaker.open() fails before the driver is connected -> the driver is never touched.
    assert driver.events == []
    assert driver.is_connected is False


# ----------------------------------------------------------------------
# HeadCamera bundling (Palmimo owns and exposes camera symmetrically to driver/display/speaker)
# ----------------------------------------------------------------------


class FakeCamera:
    """HeadCamera-compatible duck type. Records open/start_drain/close calls.

    Like the real thing, close() folds in stopping the drain (there's no separate
    stop_drain contract to call).
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.is_open = False

    def open(self) -> None:
        self.is_open = True
        self.calls.append("open")

    def start_drain(self) -> None:
        self.calls.append("start_drain")

    def close(self) -> None:
        self.is_open = False
        self.calls.append("close")


def test_camera_property_exposes_attached_camera() -> None:
    """The camera property gives access to the injected camera, and alone makes
    has_connectable_resource True (symmetric with driver/display/speaker)."""
    cam = FakeCamera()
    robot = Palmimo(camera=cast(HeadCamera, cam))
    assert robot.camera is cam
    assert robot.has_connectable_resource
    assert Palmimo().camera is None


def test_connect_opens_camera_and_starts_drain() -> None:
    """connect() calls camera.open() then start_drain(), in order (works standalone even with driver=None).

    Same shape as display's connect+wake: the facade's connect() bundles each
    peripheral's own startup ceremony.
    """
    cam = FakeCamera()
    Palmimo(camera=cast(HeadCamera, cam)).connect()
    assert cam.calls == ["open", "start_drain"]
    assert cam.is_open is True


def test_disconnect_closes_camera() -> None:
    """disconnect() calls camera.close() (which folds in stopping the drain)."""
    cam = FakeCamera()
    robot = Palmimo(camera=cast(HeadCamera, cam))
    robot.connect()
    robot.disconnect()
    assert cam.calls == ["open", "start_drain", "close"]
    assert cam.is_open is False


def test_camera_only_context_manager_runs_full_ceremony() -> None:
    """with Palmimo(camera=): enter does open+start_drain, exit does close."""
    cam = FakeCamera()
    with Palmimo(camera=cast(HeadCamera, cam)):
        pass
    assert cam.calls == ["open", "start_drain", "close"]


def test_disconnect_swallows_camera_errors() -> None:
    """A camera.close() failure doesn't take down the whole disconnect (best-effort)."""

    class FlakyCamera(FakeCamera):
        def close(self) -> None:
            self.calls.append("close")
            raise RuntimeError("USB unplugged")

    cam = FlakyCamera()
    robot = Palmimo(camera=cast(HeadCamera, cam))
    robot.connect()
    robot.disconnect()  # the exception doesn't escape
    assert "close" in cam.calls


def test_connect_never_arms_the_driver_when_camera_open_fails() -> None:
    """When camera.open() fails, connect() re-raises without ever arming the driver.

    An open failure must not vanish into a background thread's logs — it has to
    reach the caller as an exception from connect() (same treatment as driver/display/speaker).
    """

    class BoomCamera(FakeCamera):
        def open(self) -> None:
            self.calls.append("open")
            raise RuntimeError("cannot open camera 0")

    driver = RecordingDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), camera=cast(HeadCamera, BoomCamera()))
    with pytest.raises(RuntimeError, match="cannot open camera 0"):
        robot.connect()
    # camera.open() fails before the driver is connected -> the driver is never touched.
    assert driver.events == []
    assert driver.is_connected is False


class FakeMic:
    """Microphone-compatible duck type. Records open/close calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.is_open = False

    def open(self) -> None:
        self.is_open = True
        self.calls.append("open")

    def close(self) -> None:
        self.is_open = False
        self.calls.append("close")


def test_mic_property_exposes_attached_mic() -> None:
    """The mic property gives access to the injected mic, and alone makes
    has_connectable_resource True (symmetric with driver/display/speaker/camera)."""
    mic = FakeMic()
    robot = Palmimo(mic=cast(Microphone, mic))
    assert robot.mic is mic
    assert robot.has_connectable_resource
    assert Palmimo().mic is None


def test_mic_only_context_manager_runs_full_ceremony() -> None:
    """with Palmimo(mic=): enter does open (a connectivity probe), exit does close."""
    mic = FakeMic()
    with Palmimo(mic=cast(Microphone, mic)):
        assert mic.calls == ["open"]
    assert mic.calls == ["open", "close"]
    assert mic.is_open is False


def test_disconnect_swallows_mic_errors() -> None:
    """A mic.close() failure doesn't take down the whole disconnect (best-effort)."""

    class FlakyMic(FakeMic):
        def close(self) -> None:
            self.calls.append("close")
            raise RuntimeError("USB unplugged")

    mic = FlakyMic()
    driver = RecordingDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), mic=cast(Microphone, mic))
    robot.connect()
    robot.disconnect()  # the exception doesn't escape, and the driver still gets disconnected
    assert "close" in mic.calls
    assert driver.is_connected is False


def test_connect_rolls_back_others_when_mic_open_fails() -> None:
    """When mic.open() (a connectivity probe) fails, the already-opened camera is closed and the driver is never armed."""

    class BoomMic(FakeMic):
        def open(self) -> None:
            self.calls.append("open")
            raise RuntimeError("cannot access microphone")

    driver = RecordingDriver()
    cam = FakeCamera()
    robot = Palmimo(driver=cast(ServoDriver, driver), camera=cast(HeadCamera, cam), mic=cast(Microphone, BoomMic()))
    with pytest.raises(RuntimeError, match="cannot access microphone"):
        robot.connect()
    # mic opens before the driver -> the camera is closed via rollback, the driver never armed.
    assert cam.calls == ["open", "start_drain", "close"]
    assert driver.events == []


def test_mic_stream_connect_and_close_drive_open_and_close() -> None:
    """connect/disconnect drive open/close even when mic is a MicStream instance.

    MicStream satisfies the same open()/close()/is_open contract as Microphone,
    so the facade needs no logic change — verified with a fake stream factory
    (no real device / sounddevice required)."""
    from palmimo_sdk.io import MicStream, _mic_registry

    class _FakeInputStream:
        def __init__(self, samplerate: int, channels: int, dtype: str, blocksize: int, device: int | None) -> None:
            self.started = False
            self.stopped = False
            self.closed = False

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.stopped = True

        def close(self) -> None:
            self.closed = True

        def read(self, n: int) -> tuple[Any, bool]:
            import numpy as np

            return np.zeros((n, 1), dtype=np.int16), False

    def factory(samplerate: int, channels: int, dtype: str, blocksize: int, device: int | None) -> _FakeInputStream:
        return _FakeInputStream(samplerate, channels, dtype, blocksize, device)

    # processors=[]: this test only cares about open/close lifecycle wiring,
    # not audio processing — MicStream's real default (a Denoiser) would need
    # the `voice` extra / a downloaded model, unrelated to what's under test.
    mic_stream = MicStream(input_stream_factory=factory, device_key="robot-test-mic", processors=[])
    robot = Palmimo(mic=mic_stream)
    assert robot.mic is mic_stream
    try:
        with robot:
            assert mic_stream.is_open
        assert not mic_stream.is_open
    finally:
        # Safety net: don't leak the registry entry into other tests if an
        # assertion above fails mid-test.
        _mic_registry.unregister("robot-test-mic", mic_stream)


# ================================================================
# NECK THERMAL GUARD WIRING (thermal.py's NeckThermalGuard, wired into step())
# ================================================================


class _FakeClock:
    """A manually-advanced clock, injected via Palmimo(thermal_clock=...) in the tests below."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class _NeckTelemetryDriver(ServoDriver):
    """An in-memory driver whose read_telemetry() reports injected neck temperatures."""

    def __init__(self, temperatures: dict[str, int]) -> None:
        self.temperatures = temperatures
        self.writes: list[dict[str, int]] = []
        self._is_connected = True

    @property
    def is_connected(self) -> bool:
        return self._is_connected

    def connect(self) -> None:
        self._is_connected = True

    def disconnect(self) -> None:
        self._is_connected = False

    def _write_positions(self, positions: dict[str, int]) -> None:
        self.writes.append(dict(positions))

    def read_telemetry(self, motors: Sequence[str] | None = None) -> ServoTelemetry:
        wanted = motors if motors is not None else NECK_MOTORS
        return ServoTelemetry(temperature={m: self.temperatures[m] for m in wanted if m in self.temperatures})


def _neck_temps(temp: int) -> dict[str, int]:
    return dict.fromkeys(NECK_MOTORS, temp)


def test_look_reaches_the_neck_target_below_the_warm_threshold() -> None:
    """Below WARM, look() must behave exactly as it always has -- the guard must not
    interfere with an unremarkable, cool-running neck."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_WARM_C - 1))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()  # establishes NORMAL
    assert robot.neck_thermal_state is NeckThermalState.NORMAL
    center = robot.engine.neck_pitch_center()
    robot.look(pitch=0.5, yaw=-0.25)
    for _ in range(30):
        robot.step()
    assert robot.positions["neck_pitch1"] != center
    assert robot.positions["neck_yaw"] != MotionEngine.NEUTRAL


def test_look_still_reaches_the_neck_target_while_warm() -> None:
    """WARM is an early warning, not a lockout -- look() must still take effect at 60C,
    or a WARM neck would lose responsiveness well before the HOT lockout is warranted."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_WARM_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.WARM
    center = robot.engine.neck_pitch_center()
    robot.look(pitch=0.5, yaw=-0.25)
    for _ in range(30):
        robot.step()
    assert robot.positions["neck_pitch1"] != center
    assert robot.positions["neck_yaw"] != MotionEngine.NEUTRAL


def test_hot_forces_the_look_target_back_to_center() -> None:
    """At HOT, a look() issued afterwards must not reach the engine -- otherwise an agent or
    teleop caller could keep driving the overheated neck straight through the lockout."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    center = robot.engine.neck_pitch_center()
    robot.look(pitch=0.5, yaw=-0.25)
    for _ in range(30):
        robot.step()
    assert robot.positions["neck_pitch1"] == center
    assert robot.positions["neck_yaw"] == MotionEngine.NEUTRAL


def test_hot_lockout_holds_through_a_partial_cooldown_and_clears_at_the_cool_threshold() -> None:
    """Without hysteresis, a neck sitting just under HOT would flap the lockout on and off every
    poll; HOT must hold through a reading below HOT but above COOL and only release at/below COOL,
    after which look() works again."""
    clock = _FakeClock()
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), thermal_clock=clock)
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    center = robot.engine.neck_pitch_center()

    clock.advance(1.0)
    driver.temperatures = _neck_temps(NECK_COOL_C + 1)  # below HOT, still above COOL
    robot.look(pitch=0.5)
    for _ in range(30):
        clock.advance(1.0)
        robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    assert robot.positions["neck_pitch1"] == center

    clock.advance(1.0)
    driver.temperatures = _neck_temps(NECK_COOL_C)
    robot.step()
    # NECK_COOL_C == NECK_WARM_C by design (see thermal.py) -- HOT releases straight to WARM,
    # not NORMAL.
    assert robot.neck_thermal_state is NeckThermalState.WARM
    robot.look(pitch=0.5)
    for _ in range(30):
        robot.step()
    assert robot.positions["neck_pitch1"] != center


@pytest.mark.parametrize("select_gesture", [Palmimo.nod, Palmimo.head_shake])
def test_neck_gesture_selection_is_rejected_while_hot(select_gesture: Callable[[Palmimo], object]) -> None:
    """NOD/HEAD_SHAKE move the neck regardless of the look target, so the HOT lockout must also
    reject selecting them directly -- otherwise a caller could route around the look()-forced-
    center guard just by calling nod() instead."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    select_gesture(robot)
    assert robot.motion == "idle"


def test_set_motion_nod_is_rejected_while_hot() -> None:
    """The string-based set_motion() entry point must apply the same HOT rejection as nod()."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    robot.set_motion("nod")
    assert robot.motion == "idle"


def test_telemetry_is_read_at_most_once_per_poll_interval() -> None:
    """A 60fps control loop calling step() every frame must not turn into 60 telemetry sweeps a
    second -- the sweep shares bus time with the position write every frame already needs."""
    clock = _FakeClock()
    driver = _NeckTelemetryDriver(_neck_temps(30))
    # The overload guard polls on its own faster cadence; this test is about the neck guard.
    robot = Palmimo(
        driver=cast(ServoDriver, driver),
        thermal_clock=clock,
        arm_overload_current=None,
        leg_overload_current=None,
        rail_undervoltage_v=None,
    )

    read_calls = 0
    original_read_telemetry = driver.read_telemetry

    def counting_read_telemetry(motors: Sequence[str] | None = None) -> ServoTelemetry:
        nonlocal read_calls
        read_calls += 1
        return original_read_telemetry(motors)

    driver.read_telemetry = counting_read_telemetry  # type: ignore[method-assign]
    for _ in range(60):
        robot.step()
        clock.advance(1.0 / 60)
    assert read_calls == 1


def test_neck_thermal_state_is_unmonitored_when_driver_lacks_telemetry() -> None:
    """A driver with no telemetry support (the ABC default raises NotImplementedError) must report
    UNMONITORED, not a silently-assumed-healthy NORMAL."""
    driver = RecordingDriver()  # defined above: no read_telemetry override
    robot = Palmimo(driver=cast(ServoDriver, driver), auto_wake=False)
    robot.connect()
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.UNMONITORED
    assert robot.neck_temperature_c is None


def test_neck_thermal_state_is_unmonitored_compute_only() -> None:
    """Compute-only mode (driver=None) is a normal, expected mode -- the guard must go quietly
    UNMONITORED rather than erroring or defaulting to NORMAL."""
    robot = Palmimo()
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.UNMONITORED
    assert robot.neck_temperature_c is None


# ================================================================
# NECK THERMAL GUARD -- HOT REACHING EVERY NECK-WRITING PATH
# (not just look()'s target -- gesture keyframes and posture one-shots too)
# ================================================================


def test_hot_holds_the_neck_center_while_legs_keep_walking() -> None:
    """The HOT lockout must only hold the NECK -- a gait's own leg motion must keep running, and a
    look() issued while walking must still be overridden."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.forward()
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    robot.look(pitch=0.5)
    for _ in range(30):
        robot.step()
    center = robot.engine.neck_pitch_center()
    assert abs(robot.positions["neck_pitch1"] - center) <= 5
    assert robot.positions["leg_1_yaw"] != MotionEngine.NEUTRAL  # the gait is still moving the legs


@pytest.mark.parametrize("motion_name", ["stretch", "bow"])
def test_hot_holds_the_neck_center_during_a_posture_one_shot(motion_name: str) -> None:
    """STRETCH/BOW drive the neck through their own keyframes directly (not through look()) -- the
    HOT lockout must override those too, or a stretch/bow started while HOT would still swing the
    head through its chin-up/chin-down pose, while the legs keep moving through the posture."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    robot.set_motion(motion_name)
    center = robot.engine.neck_pitch_center()
    leg_poses_seen = set()
    for _ in range(90):
        robot.step()
        leg_poses_seen.add(tuple(sorted((k, v) for k, v in robot.positions.items() if k not in NECK_MOTORS)))
    assert abs(robot.positions["neck_pitch1"] - center) <= 5
    assert abs(robot.positions["neck_yaw"] - MotionEngine.NEUTRAL) <= 5
    assert len(leg_poses_seen) > 1  # the legs kept moving through the posture one-shot


def test_hot_reached_mid_nod_still_centers_the_neck() -> None:
    """_request_motion only intercepts a NEW nod() call -- a nod already in flight when the neck
    crosses into HOT must be overridden too, or an in-progress nod would keep swinging the neck
    through the lockout."""
    clock = _FakeClock()
    driver = _NeckTelemetryDriver(_neck_temps(NECK_WARM_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), thermal_clock=clock)
    assert robot.nod() is True
    robot.step()
    assert robot.motion == "nod"

    clock.advance(1.0)
    driver.temperatures = _neck_temps(NECK_HOT_C)
    center = robot.engine.neck_pitch_center()
    for _ in range(90):
        clock.advance(1.0)
        robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    assert abs(robot.positions["neck_pitch1"] - center) <= 5


def test_hot_reached_mid_nod_deviation_shrinks_monotonically_within_ten_frames() -> None:
    """Regression: MotionEngine.step() drops an in-flight NOD/HEAD_SHAKE to IDLE the instant the
    neck lock engages, precisely because leaving the motion as NOD let _apply_nod() keep
    re-writing its own keyframe on top of the centering glide every frame -- the two fought, and
    the pitch deviation from center stayed large (measured ~276 ticks on hardware) for many frames
    instead of shrinking. Checking only the final, settled position 90 frames later (as the test
    above does) would still pass with that bug, since the gesture ends on its own eventually --
    this checks that the deviation shrinks EVERY frame across just the first 10 frames of HOT, long
    before a nod would naturally finish, which only holds once the gesture has actually stopped
    fighting the glide."""
    clock = _FakeClock()
    driver = _NeckTelemetryDriver(_neck_temps(NECK_WARM_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), thermal_clock=clock)
    assert robot.nod() is True
    for _ in range(20):  # deep into the (scaled-up) first dip, well before it turns around
        clock.advance(1.0)
        robot.step()

    center = robot.engine.neck_pitch_center()
    driver.temperatures = _neck_temps(NECK_HOT_C)
    deviations = []
    for _ in range(10):
        clock.advance(1.0)
        robot.step()
        deviations.append(abs(robot.positions["neck_pitch1"] - center))

    assert robot.neck_thermal_state is NeckThermalState.HOT
    assert robot.motion == "idle"  # dropped out of NOD instead of left fighting the centering glide
    assert deviations == sorted(deviations, reverse=True)  # never grows back frame-over-frame
    assert deviations[-1] < deviations[0]  # and it actually shrank, not just held flat


def test_hot_holds_the_neck_center_through_a_play_neck_sweep_cue() -> None:
    """play()'s neck_sweep cue calls look() every single frame -- the HOT lockout must still win
    over a target that keeps being re-set, while the cue's own leg motion keeps running."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    center = robot.engine.neck_pitch_center()
    frames = list(robot.play([RoutineStep(motion=Motion.FORWARD, seconds=1.0, neck_sweep=True)]))
    assert abs(frames[-1]["neck_pitch1"] - center) <= 5
    assert abs(frames[-1]["neck_yaw"] - MotionEngine.NEUTRAL) <= 5
    assert frames[-1]["leg_1_yaw"] != MotionEngine.NEUTRAL  # the gait kept moving the legs


# ================================================================
# NECK THERMAL GUARD -- CALLER-VISIBLE REJECTION (bool returns)
# ================================================================


def test_look_returns_true_below_the_hot_lockout() -> None:
    """Below the lockout, look() must report success, not just silently work."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_WARM_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.look(pitch=0.5) is True


def test_look_returns_false_while_locked() -> None:
    """A caller (an agent, teleop) must be able to tell "moved" from "ignored" -- returning None/True
    either way would let a caller believe a look() landed when the guard silently dropped it."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.look(pitch=0.5) is False


def test_nod_returns_true_when_accepted() -> None:
    """Below the lockout, nod() must report success, mirroring look()'s True."""
    robot = Palmimo()
    assert robot.nod() is True


def test_set_motion_nod_returns_false_while_hot() -> None:
    """The string-based set_motion() entry point must surface the same rejection nod() does."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver))
    robot.step()
    assert robot.set_motion("nod") is False


# ================================================================
# NECK THERMAL GUARD -- TELEMETRY STALENESS AND sleep()
# ================================================================


def test_neck_telemetry_age_s_tracks_time_since_the_last_complete_sweep() -> None:
    clock = _FakeClock()
    driver = _NeckTelemetryDriver(_neck_temps(30))
    robot = Palmimo(driver=cast(ServoDriver, driver), thermal_clock=clock)
    assert robot.neck_telemetry_age_s is None  # no sweep has completed yet
    robot.step()
    clock.advance(2.5)
    assert robot.neck_telemetry_age_s == pytest.approx(2.5)


def test_stale_after_hot_keeps_the_lock_until_a_cool_complete_sweep() -> None:
    """A neck that was HOT and then loses telemetry (one motor stops answering) must stay LOCKED
    even once neck_thermal_state falls back to UNMONITORED -- reporting "unmonitored" while quietly
    dropping the lockout would let a caller drive an unobserved, possibly still-hot neck. The lock
    must only release once a COMPLETE sweep actually shows the neck has cooled."""
    clock = _FakeClock()
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), thermal_clock=clock)
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT

    driver.temperatures = {m: NECK_HOT_C for m in NECK_MOTORS if m != "neck_yaw"}  # one motor drops out
    clock.advance(NECK_STALE_S)
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.UNMONITORED
    assert robot.neck_lock_active is True
    assert robot.look(pitch=0.5) is False

    clock.advance(1.0)
    driver.temperatures = _neck_temps(50)  # a complete sweep, well below NECK_COOL_C
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.NORMAL
    assert robot.neck_lock_active is False
    assert robot.look(pitch=0.5) is True


class _NeckTelemetryGainDriver(_NeckTelemetryDriver):
    """_NeckTelemetryDriver that also tracks Position_P_Gain writes -- for the HOT sleep() path,
    which needs those to confirm _park_neck's release ladder ran.
    """

    def __init__(self, temperatures: dict[str, int]) -> None:
        super().__init__(temperatures)
        self.gain_calls: list[tuple[int | None, tuple[str, ...] | None]] = []

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        self.gain_calls.append((value, tuple(motors) if motors is not None else None))

    def read_positions(self) -> dict[str, int]:
        return dict(self.writes[-1]) if self.writes else {}


def test_sleep_skips_the_timed_hold_and_parks_directly_while_hot(monkeypatch: pytest.MonkeyPatch) -> None:
    """HOT means the neck needs relief now, not after another `duration` seconds held at full gain
    -- sleep() must settle the legs and run _park_neck's release immediately instead."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    driver = _NeckTelemetryGainDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), auto_wake=False)
    robot.connect()
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT
    calls_before = len(driver.gain_calls)

    robot.sleep(duration=5.0)  # would be a long timed hold at full gain if not skipped

    assert len(driver.gain_calls) > calls_before  # _park_neck's ladder ran
    assert driver.gain_calls[-1][0] == robot_module._NECK_RELEASE_GAINS[-1]


def test_disconnect_then_reconnect_re_judges_the_neck_immediately() -> None:
    """A disconnect must drop straight to UNMONITORED (nothing left to watch), and a reconnect must
    give the guard a fresh, IMMEDIATE read rather than waiting out the poll interval -- a stale HOT
    judgement surviving a power cycle (or a fresh judgement being throttled away right after
    reconnect) would both be wrong."""
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), auto_wake=False)
    robot.connect()
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT

    robot.disconnect(park=False)
    assert robot.neck_thermal_state is NeckThermalState.UNMONITORED
    assert robot.neck_lock_active is False

    driver.temperatures = _neck_temps(30)
    robot.connect()
    robot.step()  # the very first poll after reconnect must not be throttled away
    assert robot.neck_thermal_state is NeckThermalState.NORMAL


def test_disconnect_drops_the_neck_judgement_when_the_driver_disconnect_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _NeckTelemetryDriver(_neck_temps(NECK_HOT_C))
    robot = Palmimo(driver=cast(ServoDriver, driver), auto_wake=False)
    robot.connect()
    robot.step()
    assert robot.neck_thermal_state is NeckThermalState.HOT

    def _port_gone() -> None:
        raise OSError("port gone")

    monkeypatch.setattr(driver, "disconnect", _port_gone)
    with pytest.raises(OSError):
        robot.disconnect(park=False)

    assert robot.neck_thermal_state is NeckThermalState.UNMONITORED
    assert robot.neck_lock_active is False


# ================================================================
# LEG OVERLOAD GUARD WIRING (overload.py's OverloadGuard, wired into step())
# ================================================================

_ARM_6 = leg_motors([6])
_POLL_DT = 2 * OVERLOAD_POLL_INTERVAL_S  # comfortably past the poll interval despite float error


class _OverloadDriver(ServoDriver):
    """An in-memory driver that reports injected leg currents/positions and records every tuning call."""

    def __init__(self, *, gain_raises: bool = False, torque_supported: bool = True) -> None:
        self.currents: dict[str, int] = {}
        self.positions: dict[str, int] = {**dict.fromkeys(LEG_MOTORS, 2500), **dict.fromkeys(NECK_MOTORS, 2048)}
        self.voltages: dict[str, float] = dict.fromkeys(LEG_MOTORS, 4.2)
        self.writes: list[dict[str, int]] = []
        self.telemetry_requests: list[tuple[str, ...] | None] = []
        self.gain_calls: list[tuple[int | None, tuple[str, ...] | None]] = []
        self.torque_calls: list[tuple[bool, tuple[str, ...] | None]] = []
        self.gain_raises = gain_raises
        self.torque_supported = torque_supported
        self.profile_velocity = 300
        self.telemetry_error: Exception | None = None
        self.silent: set[str] = set()
        self.on_write: Callable[[], None] | None = None
        self._connected = True

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def _write_positions(self, positions: dict[str, int]) -> None:
        self.writes.append(dict(positions))
        if self.on_write is not None:
            self.on_write()

    def read_positions(self) -> dict[str, int]:
        return dict(self.positions)

    def read_telemetry(self, motors: Sequence[str] | None = None) -> ServoTelemetry:
        self.telemetry_requests.append(None if motors is None else tuple(motors))
        if self.telemetry_error is not None:
            raise self.telemetry_error
        wanted = list(motors if motors is not None else LEG_MOTORS)
        silent: tuple[str, ...] = ()
        unreached: tuple[str, ...] = ()
        # Like the real bus: the sweep stops at the first silent motor.
        for i, motor in enumerate(wanted):
            if motor in self.silent:
                silent, unreached = (motor,), tuple(wanted[i + 1 :])
                wanted = wanted[:i]
                break
        return ServoTelemetry(
            current={m: self.currents[m] for m in wanted if m in self.currents},
            position={m: self.positions[m] for m in wanted if m in self.positions},
            voltage={m: self.voltages[m] for m in wanted if m in self.voltages},
            silent=silent,
            unreached=unreached,
        )

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        if self.gain_raises and value == SOFT_RETURN_GAIN:
            raise RuntimeError("gain write failed")
        self.gain_calls.append((value, None if motors is None else tuple(motors)))

    def set_torque_enabled(self, enabled: bool, motors: Sequence[str] | None = None) -> None:
        if not self.torque_supported:
            raise NotImplementedError
        self.torque_calls.append((enabled, None if motors is None else tuple(motors)))

    def set_profile_velocity_units(self, value: int, motors: list[str] | None = None) -> None:
        pass

    def set_iir(self, enabled: bool, alpha: float | None = None, motors: list[str] | None = None) -> None:
        pass


def _overload_robot(driver: _OverloadDriver, **kwargs: Any) -> tuple[Palmimo, _FakeClock]:
    clock = _FakeClock()
    robot = Palmimo(driver=cast(ServoDriver, driver), thermal_clock=clock, auto_wake=False, **kwargs)
    return robot, clock


def _poll_steps(robot: Palmimo, clock: _FakeClock, n: int = 1) -> None:
    """Step *n* frames, each one a poll interval apart on the injected clock."""
    for _ in range(n):
        robot.step()
        clock.advance(_POLL_DT)


def _soft_gain_calls(driver: _OverloadDriver) -> list[tuple[int | None, tuple[str, ...] | None]]:
    return [c for c in driver.gain_calls if c[0] == SOFT_RETURN_GAIN]


def test_invalid_overload_threshold_is_rejected() -> None:
    with pytest.raises(ValueError, match="threshold"):
        Palmimo(arm_overload_current=0)
    with pytest.raises(ValueError, match="threshold"):
        Palmimo(leg_overload_current=-5)


def test_wave_arm_trip_drops_to_idle_and_softens_only_the_arm() -> None:
    """Three strained samples on the waving arm stop the motion and leave just that arm at the soft gain."""
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 800, "leg_1_yaw": 800}  # only the arm is over ITS threshold (leg: 1200)
    _poll_steps(robot, clock, 2)
    assert robot.motion == "wave"
    _poll_steps(robot, clock)

    assert robot.motion == "idle"
    assert _soft_gain_calls(driver) == [(SOFT_RETURN_GAIN, _ARM_6)]
    assert driver.torque_calls == []
    (trip,) = robot.drain_overload_trips()
    assert (trip.motor, trip.current, trip.threshold, trip.samples) == ("leg_6_yaw", 800, 700, 3)
    assert (trip.channel, trip.motion) == ("arm", "wave")
    assert robot.drain_overload_trips() == []
    assert robot.last_overload_trip == trip


def test_arm_trips_when_a_motor_ahead_of_it_on_the_bus_stays_silent() -> None:
    """A silent axis cuts every sweep short, so it is set aside rather than hiding the arm behind it."""
    driver = _OverloadDriver()
    driver.silent = {"leg_1_yaw"}
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 800}

    _poll_steps(robot, clock, 12)

    assert robot.motion == "idle"
    (trip,) = robot.drain_overload_trips()
    assert (trip.motor, trip.channel, trip.motion) == ("leg_6_yaw", "arm", "wave")
    assert robot.unwatched_motors == ("leg_1_yaw",)
    (change,) = robot.drain_watch_changes()
    assert (change.motor, change.watched) == ("leg_1_yaw", False)


def _glide_robot(driver: _OverloadDriver) -> Palmimo:
    """A robot waving with *driver*'s clock advancing one poll per written frame."""
    robot, clock = _overload_robot(driver)
    driver.on_write = lambda: clock.advance(_POLL_DT)
    robot.wave()
    return robot


def test_return_to_neutral_glide_judges_the_lowered_arm_on_the_leg_channel_and_only_records() -> None:
    driver = _OverloadDriver()
    robot = _glide_robot(driver)
    # The waving arm lands and takes weight on the way: over the arm threshold, under the leg one.
    driver.currents = {"leg_6_yaw": 800, "leg_2_pitch1": 1300}

    robot.return_to_neutral(duration=0.3)

    (trip,) = robot.drain_overload_trips()
    assert (trip.motor, trip.channel, trip.motion) == ("leg_2_pitch1", "leg", "return_to_neutral")
    assert _soft_gain_calls(driver) == []
    assert driver.torque_calls == []
    assert len(driver.writes) == 18  # round(0.3 s * 60 fps): the glide ran to its last frame


def test_return_to_neutral_glide_keeps_its_duration_when_each_frame_takes_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _OverloadDriver()
    robot = _glide_robot(driver)
    elapsed = [0.0]
    monkeypatch.setattr(time, "perf_counter", lambda: elapsed[0])
    monkeypatch.setattr(time, "sleep", lambda s: elapsed.__setitem__(0, elapsed[0] + s))
    on_write = driver.on_write
    assert on_write is not None

    def slow_write() -> None:
        on_write()
        elapsed[0] += 0.005  # the bus time a frame spends

    driver.on_write = slow_write

    robot.return_to_neutral(duration=0.3)

    assert elapsed[0] == pytest.approx(0.3)


def test_wake_glide_records_a_trip_under_its_name() -> None:
    driver = _OverloadDriver()
    robot = _glide_robot(driver)
    driver.currents = {"leg_2_pitch1": 1300}

    robot.wake(duration=0.3)

    (trip,) = robot.drain_overload_trips()
    assert (trip.motor, trip.channel, trip.motion) == ("leg_2_pitch1", "leg", "wake")


def test_wake_ramps_an_arm_left_soft_by_a_step_trip_without_restoring_it_to_full_gain_first() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 800}
    _poll_steps(robot, clock, 12)
    assert _soft_gain_calls(driver) == [(SOFT_RETURN_GAIN, _ARM_6)]
    driver.currents = {}
    before = len(driver.gain_calls)

    robot.wake(duration=0.3)

    assert (None, _ARM_6) not in driver.gain_calls[before:]


def test_sleep_glide_records_a_trip_without_softening_the_arm() -> None:
    driver = _OverloadDriver()
    robot = _glide_robot(driver)
    driver.currents = {"leg_6_yaw": 1300}

    robot.sleep(duration=0.3)

    (trip,) = robot.drain_overload_trips()
    assert (trip.motor, trip.channel, trip.motion) == ("leg_6_yaw", "leg", "sleep")
    assert (SOFT_RETURN_GAIN, _ARM_6) not in _soft_gain_calls(driver)
    assert driver.torque_calls == []


class _RearmDriver(_OverloadDriver):
    """Logs, in order, every write a re-arm makes, and reports injected latched hardware errors."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.latched: dict[str, int] = {}
        self.log: list[tuple[str, tuple[str, ...] | None]] = []
        self.gains: list[tuple[int | None, tuple[str, ...] | None]] = []
        self.arm_failures = 0

    def read_hardware_errors(self, motors: Sequence[str] | None = None) -> HardwareErrorRead:
        asked = list(motors if motors is not None else LEG_MOTORS)
        return HardwareErrorRead(errors={m: self.latched.get(m, 0) for m in asked if m not in self.silent})

    def arm(self, motors: Sequence[str]) -> None:
        if self.arm_failures:
            self.arm_failures -= 1
            raise ConnectionError("no status packet")
        self.log.append(("arm", tuple(motors)))

    def reboot(self, motors: Sequence[str]) -> None:
        self.log.append(("reboot", tuple(motors)))
        for motor in motors:
            if motor in self.silent:
                raise ConnectionError(f"{motor} did not answer after the reboot.")
            self.latched.pop(motor, None)

    def set_position_p_gain(self, value: int | None, motors: list[str] | None = None) -> None:
        super().set_position_p_gain(value, motors)
        self.log.append(("gain", None if motors is None else tuple(motors)))
        self.gains.append((value, None if motors is None else tuple(motors)))

    def set_torque_enabled(self, enabled: bool, motors: Sequence[str] | None = None) -> None:
        super().set_torque_enabled(enabled, motors)
        self.log.append(("torque on" if enabled else "torque off", None if motors is None else tuple(motors)))


def _silence_then_answer(robot: Palmimo, clock: _FakeClock, driver: _RearmDriver, motor: str) -> None:
    """Leave *motor* silent long enough to be set aside, then let it answer its re-check."""
    driver.silent = {motor}
    _poll_steps(robot, clock, 12)
    assert motor in robot.unwatched_motors
    driver.silent = set()
    driver.log.clear()
    _poll_steps(robot, clock, round(RECHECK_INTERVAL_S / _POLL_DT) + 2)
    assert motor not in robot.unwatched_motors


def test_a_motor_that_answers_again_is_rearmed_holding_where_it_is() -> None:
    driver = _RearmDriver()
    robot, clock = _overload_robot(driver)

    _silence_then_answer(robot, clock, driver, "leg_1_yaw")

    one = ("leg_1_yaw",)
    assert driver.log[:2] == [("gain", one), ("arm", one)]
    (rearm,) = robot.drain_rearms()
    assert (rearm.motor, rearm.armed, rearm.reason) == ("leg_1_yaw", True, "")
    assert robot.unarmed_motors == {}


def test_a_rearmed_motor_gets_back_the_gain_the_robot_last_gave_it() -> None:
    driver = _RearmDriver()
    robot, clock = _overload_robot(driver)
    robot.set_p_gain(300)

    _silence_then_answer(robot, clock, driver, "leg_1_yaw")

    assert (300, ("leg_1_yaw",)) in driver.gains


def test_a_motor_with_a_latched_hardware_error_is_not_rearmed() -> None:
    driver = _RearmDriver()
    driver.latched = {"leg_1_yaw": 0x20}
    robot, clock = _overload_robot(driver)

    _silence_then_answer(robot, clock, driver, "leg_1_yaw")

    assert [c for c in driver.log if c[1] == ("leg_1_yaw",)] == []
    (rearm,) = robot.drain_rearms()
    assert not rearm.armed
    assert "Overload" in robot.unarmed_motors["leg_1_yaw"]


def test_a_rearm_that_fails_on_the_bus_is_tried_again() -> None:
    driver = _RearmDriver()
    driver.arm_failures = 1
    robot, clock = _overload_robot(driver)

    _silence_then_answer(robot, clock, driver, "leg_1_yaw")
    _poll_steps(robot, clock, round(REARM_RETRY_INTERVAL_S / _POLL_DT) + 1)

    assert ("arm", ("leg_1_yaw",)) in driver.log
    failed, retried = robot.drain_rearms()
    assert (failed.armed, retried.armed) == (False, True)
    assert robot.unarmed_motors == {}


def test_an_arm_whose_torque_the_overload_guard_cut_is_not_rearmed() -> None:
    driver = _RearmDriver(gain_raises=True)
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 800}
    _poll_steps(robot, clock, 3)
    assert ("torque off", _ARM_6) in driver.log
    driver.currents = {}

    _silence_then_answer(robot, clock, driver, "leg_6_yaw")

    assert not [c for c in driver.log if c[0] == "arm"]
    assert "cut its torque" in robot.unarmed_motors["leg_6_yaw"]


def test_reboot_servos_clears_a_latched_error_then_rearms_with_the_gain_the_robot_last_gave_it() -> None:
    driver = _RearmDriver()
    robot, _clock = _overload_robot(driver)
    robot.set_p_gain(300)
    driver.latched = {"leg_1_yaw": 0x20}
    driver.log.clear()

    (record,) = robot.reboot_servos(["leg_1_yaw"])

    one = ("leg_1_yaw",)
    assert driver.log[:3] == [("reboot", one), ("gain", one), ("arm", one)]
    assert (300, one) in driver.gains
    assert (record.motor, record.armed, record.reason) == ("leg_1_yaw", True, "")
    assert robot.drain_rearms() == [record]
    assert robot.unarmed_motors == {}


def test_reboot_servos_leaves_an_arm_whose_torque_the_overload_guard_cut_alone() -> None:
    driver = _RearmDriver(gain_raises=True)
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 800}
    _poll_steps(robot, clock, 3)
    assert ("torque off", _ARM_6) in driver.log
    driver.log.clear()

    (record,) = robot.reboot_servos(["leg_6_yaw"])

    assert driver.log == []
    assert not record.armed
    assert "cut its torque" in robot.unarmed_motors["leg_6_yaw"]


def test_reboot_servos_carries_on_past_a_motor_that_does_not_come_back() -> None:
    driver = _RearmDriver()
    robot, _clock = _overload_robot(driver)
    driver.silent = {"leg_1_yaw"}

    first, second = robot.reboot_servos(["leg_1_yaw", "leg_2_yaw"])

    assert not first.armed
    assert "did not answer" in robot.unarmed_motors["leg_1_yaw"]
    assert second.armed
    assert ("arm", ("leg_1_yaw",)) not in driver.log


def test_reboot_servos_rearms_on_a_later_step_when_the_servo_boots_late() -> None:
    driver = _RearmDriver()
    robot, clock = _overload_robot(driver)
    driver.silent = {"leg_1_yaw"}
    robot.reboot_servos(["leg_1_yaw"])
    driver.silent = set()
    driver.log.clear()

    _poll_steps(robot, clock, round(REARM_RETRY_INTERVAL_S / _POLL_DT) + 1)

    assert ("arm", ("leg_1_yaw",)) in driver.log
    assert "reboot" not in [name for name, _ in driver.log]
    assert robot.unarmed_motors == {}


def test_reboot_servos_cancels_the_pending_retry_of_a_motor_it_rearms() -> None:
    driver = _RearmDriver()
    robot, clock = _overload_robot(driver)
    driver.silent = {"leg_1_yaw"}
    robot.reboot_servos(["leg_1_yaw"])
    driver.silent = set()
    robot.reboot_servos(["leg_1_yaw"])
    driver.log.clear()

    _poll_steps(robot, clock, round(REARM_RETRY_INTERVAL_S / _POLL_DT) + 1)

    assert ("arm", ("leg_1_yaw",)) not in driver.log


def test_reboot_servos_drops_the_overload_streak_the_motor_built_before_the_reboot() -> None:
    driver = _RearmDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 800}
    _poll_steps(robot, clock, 2)

    robot.reboot_servos(["leg_6_yaw"])
    _poll_steps(robot, clock)

    assert robot.drain_overload_trips() == []
    assert robot.motion == "wave"


def test_reboot_servos_rejects_an_unknown_motor() -> None:
    robot, _clock = _overload_robot(_RearmDriver())

    with pytest.raises(ValueError, match="leg_9_yaw"):
        robot.reboot_servos(["leg_9_yaw"])


def test_blind_guards_names_the_leg_guard_once_the_bus_reads_empty() -> None:
    driver = _RearmDriver()
    robot, clock = _overload_robot(driver)
    driver.silent = set(LEG_MOTORS)
    _poll_steps(robot, clock, 20)
    assert robot.blind_guards == ("leg telemetry guard",)

    driver.silent = set()
    _poll_steps(robot, clock, round(RECHECK_INTERVAL_S / _POLL_DT) * 3)
    assert robot.blind_guards == ()


def test_wave_exit_restores_the_gain_when_the_iir_release_fails() -> None:
    class _IirReleaseFails(_OverloadDriver):
        def set_iir(self, enabled: bool, alpha: float | None = None, motors: list[str] | None = None) -> None:
            if not enabled:
                raise RuntimeError("iir release failed")

    driver = _IirReleaseFails()
    robot, _ = _overload_robot(driver)
    robot.wave()
    robot.step()
    robot.stop()

    robot.step()

    assert driver.gain_calls[-1] == (None, None)


def test_trip_frame_is_computed_but_not_written() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    seen: list[dict[str, int]] = []
    robot._on_step = seen.append
    robot.set_motion("pushup")
    driver.currents = {"leg_2_pitch1": 1300}
    _poll_steps(robot, clock, 2)
    writes_before = len(driver.writes)

    _poll_steps(robot, clock)

    assert len(driver.writes) == writes_before
    assert len(seen) == 3  # on_step still ran for the tripping frame


def test_soft_return_gain_survives_the_frames_after_the_trip() -> None:
    """The wave's gesture release writes the default gain to every axis; it must land BEFORE the
    soft gain, and nothing afterwards may lift the arm back to full stiffness."""
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    _poll_steps(robot, clock)  # wave tuning applied
    driver.currents = {"leg_6_yaw": 900}
    _poll_steps(robot, clock, 3)
    assert robot.motion == "idle"

    gain_values = [c[0] for c in driver.gain_calls]
    assert gain_values.index(None) < gain_values.index(SOFT_RETURN_GAIN)  # release, then soft apply
    calls_after_trip = list(driver.gain_calls)
    driver.currents = {"leg_6_yaw": 1500}  # still strained: the leg channel records it, and reacts to nothing
    _poll_steps(robot, clock, 8)

    assert driver.gain_calls == calls_after_trip
    assert driver.torque_calls == []
    assert [(t.channel, t.motion) for t in robot.drain_overload_trips()] == [("arm", "wave"), ("leg", "idle")]


def test_arm_gain_failure_cuts_torque_on_the_arm_only() -> None:
    driver = _OverloadDriver(gain_raises=True)
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_pitch2": 900}

    _poll_steps(robot, clock, 3)

    assert robot.motion == "idle"
    assert driver.torque_calls == [(False, _ARM_6)]
    _poll_steps(robot, clock, 5)  # the failed soft return is not retried or re-cut
    assert driver.torque_calls == [(False, _ARM_6)]


def test_arm_trip_without_gain_or_torque_support_only_records() -> None:
    driver = _OverloadDriver(gain_raises=True, torque_supported=False)
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_pitch2": 900}

    _poll_steps(robot, clock, 3)

    assert robot.motion == "idle"
    assert len(robot.drain_overload_trips()) == 1


def test_soft_return_ends_once_the_arm_settles_at_neutral() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 900}
    _poll_steps(robot, clock, 3)
    driver.currents = {}
    _poll_steps(robot, clock, 10)  # positions still far from neutral
    assert driver.gain_calls[-1] == (SOFT_RETURN_GAIN, _ARM_6)

    driver.positions = dict.fromkeys(LEG_MOTORS, MotionEngine.NEUTRAL + 59)
    _poll_steps(robot, clock, 4)
    assert driver.gain_calls[-1] == (SOFT_RETURN_GAIN, _ARM_6)  # four settled polls are not enough
    _poll_steps(robot, clock, 2)

    assert driver.gain_calls[-1] == (None, _ARM_6)


def test_soft_return_holds_when_a_position_read_is_missing() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 900}
    _poll_steps(robot, clock, 3)
    driver.currents = {}
    driver.positions = dict.fromkeys(LEG_MOTORS, MotionEngine.NEUTRAL)
    _poll_steps(robot, clock, 4)
    del driver.positions["leg_6_pitch1"]
    _poll_steps(robot, clock, 1)  # one gap zeroes the settle streak
    driver.positions["leg_6_pitch1"] = MotionEngine.NEUTRAL
    _poll_steps(robot, clock, 4)
    assert driver.gain_calls[-1] == (SOFT_RETURN_GAIN, _ARM_6)

    _poll_steps(robot, clock, 1)
    assert driver.gain_calls[-1] == (None, _ARM_6)


def test_a_new_motion_ends_the_soft_return() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 900}
    _poll_steps(robot, clock, 3)
    driver.currents = {}
    assert driver.gain_calls[-1] == (SOFT_RETURN_GAIN, _ARM_6)

    robot.stretch()
    _poll_steps(robot, clock)

    assert (None, _ARM_6) in driver.gain_calls[driver.gain_calls.index((SOFT_RETURN_GAIN, _ARM_6)) :]
    assert driver.gain_calls[-1] != (SOFT_RETURN_GAIN, _ARM_6)


def test_wake_ends_the_soft_return() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 900}
    _poll_steps(robot, clock, 3)
    driver.currents = {}

    robot.wake(duration=0.05)
    calls_after_wake = len(driver.gain_calls)
    _poll_steps(robot, clock, 3)

    assert all(c[0] != SOFT_RETURN_GAIN for c in driver.gain_calls[calls_after_wake:])
    assert driver.gain_calls[-1][0] is None


def test_sleep_ramps_a_soft_returning_arm_from_its_soft_gain(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held arm must never be handed running stiffness: not by the first frame of sleep's
    ramp, and not by a soft-return release on a step() taken while asleep."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda s: None)
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.wave()
    driver.currents = {"leg_6_yaw": 900}
    _poll_steps(robot, clock, 3)
    driver.currents = {}
    assert driver.gain_calls[-1] == (SOFT_RETURN_GAIN, _ARM_6), "the arm never softened; the test proves nothing"
    calls_before_sleep = len(driver.gain_calls)

    robot.sleep(duration=0.2)
    driver.positions = dict.fromkeys(LEG_MOTORS, MotionEngine.NEUTRAL)
    _poll_steps(robot, clock, 8)  # long enough for a surviving soft return to settle and release

    arm_gains = [
        value for value, motors in driver.gain_calls[calls_before_sleep:] if motors is None or set(motors) & set(_ARM_6)
    ]
    assert arm_gains, "sleep never ramped the arm"
    assert all(value is not None and value <= 300 for value in arm_gains), arm_gains
    assert arm_gains[-1] == 300


def test_leg_trip_drops_pushup_to_idle_at_normal_gain() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_4_pitch2": -1250}  # magnitude, not sign

    _poll_steps(robot, clock, 3)

    assert robot.motion == "idle"
    assert _soft_gain_calls(driver) == []
    assert driver.torque_calls == []
    (trip,) = robot.drain_overload_trips()
    assert (trip.channel, trip.motion, trip.motor, trip.current) == ("leg", "pushup", "leg_4_pitch2", -1250)


def test_leg_strain_with_no_leg_motion_is_reported_once_and_stops_nothing() -> None:
    """A nod moves no leg, so a strained leg under it has nothing to stop: the trip is a record,
    made once per stretch of strain rather than every three polls."""
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("nod")
    _poll_steps(robot, clock)
    assert robot.motion == "nod", "the nod never started; the test proves nothing"
    driver.currents = {"leg_2_pitch1": 1300}

    _poll_steps(robot, clock, 4)
    assert robot.motion == "nod"
    robot.stop()
    writes_before = len(driver.writes)
    _poll_steps(robot, clock, 20)

    (trip,) = robot.drain_overload_trips()
    assert (trip.channel, trip.motion) == ("leg", "nod")
    assert len(driver.writes) == writes_before + 20

    driver.currents = {"leg_2_pitch1": 0}  # read and below the threshold; an unread axis would keep its streak
    _poll_steps(robot, clock)
    driver.currents = {"leg_2_pitch1": 1300}
    _poll_steps(robot, clock, 3)

    assert [t.motion for t in robot.drain_overload_trips()] == ["idle"]


def test_healthy_currents_let_a_motion_run_to_completion() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = dict.fromkeys(LEG_MOTORS, 1199)

    _poll_steps(robot, clock, 60)

    assert robot.motion == "pushup"
    assert robot.drain_overload_trips() == []
    assert robot.last_overload_trip is None
    assert len(driver.writes) == 60


def test_overload_channels_can_be_disabled_independently() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver, leg_overload_current=None)
    robot.set_motion("pushup")
    driver.currents = dict.fromkeys(LEG_MOTORS, 5000)
    _poll_steps(robot, clock, 5)
    assert robot.motion == "pushup"  # the leg channel is off

    robot.wave()
    _poll_steps(robot, clock, 3)
    assert robot.motion == "idle"  # the arm channel still watches


def test_leg_guards_read_no_telemetry_when_all_are_disabled() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(
        driver, arm_overload_current=None, leg_overload_current=None, rail_undervoltage_v=None
    )
    robot.wave()
    driver.currents = dict.fromkeys(LEG_MOTORS, 5000)

    _poll_steps(robot, clock, 10)

    assert [r for r in driver.telemetry_requests if r is not None and r != NECK_MOTORS] == []
    assert robot.motion == "wave"


def test_overload_poll_is_throttled_and_reads_all_leg_axes_once() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    for _ in range(10):
        robot.step()  # the clock never moves
    leg_reads = [r for r in driver.telemetry_requests if r != NECK_MOTORS]
    assert leg_reads == [LEG_MOTORS]

    clock.advance(_POLL_DT)
    robot.step()
    assert len([r for r in driver.telemetry_requests if r != NECK_MOTORS]) == 2


def test_axis_missing_from_a_sweep_neither_advances_nor_resets_its_streak() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock, 2)
    driver.currents = {}  # silent this sweep
    _poll_steps(robot, clock, 3)
    assert robot.motion == "pushup"  # a gap did not count as a strained sample
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock)

    assert robot.motion == "idle"  # ...and did not reset the two earlier ones


def test_switching_motion_restarts_the_streaks() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock, 2)
    robot.set_motion("forward")
    _poll_steps(robot, clock, 2)
    assert robot.motion == "forward"

    _poll_steps(robot, clock)
    assert robot.motion == "idle"


def test_switching_the_waving_leg_restarts_the_streaks() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("wave_right")
    driver.currents = {"leg_3_yaw": 900}
    _poll_steps(robot, clock, 2)
    robot.set_motion("wave_left")  # leg 3 is now the arm: same motion, different channel set
    _poll_steps(robot, clock, 2)
    assert robot.motion == "wave"

    _poll_steps(robot, clock)
    assert robot.motion == "idle"


def test_reconnect_leaves_no_streak_behind() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock, 2)

    robot.connect()
    _poll_steps(robot, clock, 2)
    assert robot.motion == "pushup"

    _poll_steps(robot, clock)
    assert robot.motion == "idle"


def test_overload_streak_does_not_carry_across_a_pause_in_stepping() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock, 2)

    clock.advance(60.0)  # the caller stopped stepping for a while
    _poll_steps(robot, clock, 2)
    assert robot.motion == "pushup"

    _poll_steps(robot, clock)
    assert robot.motion == "idle"


def test_last_overload_trip_survives_a_reconnect() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock, 3)
    trip = robot.last_overload_trip
    assert trip is not None

    robot.connect()

    assert robot.last_overload_trip == trip


def test_overload_trip_queue_keeps_the_newest_64() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    driver.currents = {"leg_1_yaw": 1300}
    for _ in range(70):
        robot.set_motion("pushup")
        _poll_steps(robot, clock, 3)

    trips = robot.drain_overload_trips()

    assert len(trips) == 64
    assert robot.drain_overload_trips() == []


def test_failed_telemetry_read_keeps_streaks_and_does_not_stop_the_motion() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    driver.currents = {"leg_1_yaw": 1300}
    _poll_steps(robot, clock, 2)
    driver.telemetry_error = RuntimeError("bus glitch")
    _poll_steps(robot, clock)
    assert robot.motion == "pushup"
    driver.telemetry_error = None

    _poll_steps(robot, clock)

    assert robot.motion == "idle"


def test_driver_without_telemetry_disables_the_overload_guard_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    robot = Palmimo(driver=cast(ServoDriver, RecordingDriver()), auto_wake=False)
    robot.connect()
    robot.set_motion("pushup")

    with caplog.at_level("WARNING"):
        for _ in range(5):
            robot.step()

    assert robot.motion == "pushup"
    assert len([r for r in caplog.records if "leg telemetry guard is disabled" in r.getMessage()]) == 1


def test_driver_missing_a_leg_motor_disables_the_overload_guard_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = _OverloadDriver()
    driver.telemetry_error = KeyError("Unknown motor(s) for a span read: ['leg_6_yaw']")
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")

    with caplog.at_level("WARNING"):
        _poll_steps(robot, clock, 5)

    assert driver.telemetry_requests.count(LEG_MOTORS) == 1
    assert len([r for r in caplog.records if "leg telemetry guard is disabled" in r.getMessage()]) == 1


# ================================================================
# RAIL UNDERVOLTAGE GUARD WIRING (rail.py's RailGuard, wired into step())
# ================================================================

_SAG_V = 3.5


def _sag(driver: _OverloadDriver, volts: float = _SAG_V, motor: str = "leg_4_pitch2") -> None:
    driver.voltages = {**dict.fromkeys(LEG_MOTORS, 4.2), motor: volts}


def test_invalid_rail_undervoltage_threshold_is_rejected() -> None:
    with pytest.raises(ValueError, match="threshold"):
        Palmimo(rail_undervoltage_v=0)


def test_sustained_rail_sag_drops_to_idle_and_records_the_trip() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("forward")
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE - 1)
    assert robot.motion == "forward"
    _poll_steps(robot, clock)

    assert robot.motion == "idle"
    (trip,) = robot.drain_rail_trips()
    assert (trip.motor, trip.voltage, trip.threshold, trip.samples) == ("leg_4_pitch2", _SAG_V, 3.8, RAIL_CONSECUTIVE)
    assert trip.motion == "forward"
    assert robot.drain_rail_trips() == []
    assert robot.last_rail_trip == trip
    assert robot.drain_overload_trips() == []
    assert driver.gain_calls == [] or all(c[0] != SOFT_RETURN_GAIN for c in driver.gain_calls)


def test_short_rail_sag_does_not_stop_the_motion() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("forward")
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE - 1)
    _sag(driver, 4.2)
    _poll_steps(robot, clock, 10)

    assert robot.motion == "forward"
    assert robot.last_rail_trip is None


def test_rail_guard_is_off_when_undervoltage_threshold_is_none() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver, rail_undervoltage_v=None)
    robot.set_motion("forward")
    _sag(driver)
    _poll_steps(robot, clock, 3 * RAIL_CONSECUTIVE)

    assert robot.motion == "forward"
    assert robot.last_rail_trip is None


def test_rail_guard_runs_when_both_overload_channels_are_disabled() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver, arm_overload_current=None, leg_overload_current=None)
    robot.set_motion("forward")
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE)

    assert robot.motion == "idle"


def test_rail_sag_while_idle_is_recorded_once_until_it_clears() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    _sag(driver)
    _poll_steps(robot, clock, 4 * RAIL_CONSECUTIVE)
    assert robot.motion == "idle"
    (trip,) = robot.drain_rail_trips()
    assert trip.motion == "idle"

    _sag(driver, 4.2)
    _poll_steps(robot, clock)
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE)

    assert [t.motion for t in robot.drain_rail_trips()] == ["idle"]


def test_switching_motion_keeps_the_rail_streak() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE - 2)
    robot.set_motion("forward")
    _poll_steps(robot, clock, 1)
    assert robot.motion == "forward"

    _poll_steps(robot, clock)

    assert robot.motion == "idle"
    assert [t.motion for t in robot.drain_rail_trips()] == ["forward"]


def test_rail_streak_does_not_carry_across_a_pause_in_stepping() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("forward")
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE - 1)

    clock.advance(60.0)  # the caller stopped stepping for a while
    _poll_steps(robot, clock, RAIL_CONSECUTIVE - 1)
    assert robot.motion == "forward"

    _poll_steps(robot, clock)
    assert robot.motion == "idle"


def test_rail_and_overload_trips_in_one_sweep_are_both_recorded_and_stop_the_motion_once() -> None:
    driver = _OverloadDriver()
    robot, clock = _overload_robot(driver)
    robot.set_motion("pushup")
    _sag(driver)
    _poll_steps(robot, clock, RAIL_CONSECUTIVE - 3)
    driver.currents = {"leg_1_yaw": 1300}  # both streaks reach their limit on this sweep
    _poll_steps(robot, clock, 3)

    assert robot.motion == "idle"
    assert len(robot.drain_rail_trips()) == 1
    assert len(robot.drain_overload_trips()) == 1


class _SpanDriver(_OverloadDriver):
    """Sweeps like the real bus, stopping at the first silent motor: ``script`` lists the silent
    motors for each successive sweep, then ``always_silent`` stays silent for every sweep after that."""

    def __init__(self) -> None:
        super().__init__()
        self.script: list[set[str]] = []
        self.always_silent: set[str] = set()
        self.span_requests: list[tuple[str, ...] | None] = []

    def read_positions_span(self, motors: Sequence[str] | None = None) -> ServoPositions:
        self.span_requests.append(None if motors is None else tuple(motors))
        silent = self.script.pop(0) if self.script else self.always_silent
        asked = list(self.positions) if motors is None else list(motors)
        for i, motor in enumerate(asked):
            if motor in silent:
                return ServoPositions(
                    positions={m: self.positions[m] for m in asked[:i]},
                    silent=(motor,),
                    unreached=tuple(asked[i + 1 :]),
                )
        return ServoPositions(positions={m: self.positions[m] for m in asked})


def _span_robot(silent: str = "leg_3_pitch1") -> tuple[Palmimo, _SpanDriver]:
    driver = _SpanDriver()
    driver.always_silent = {silent}
    return Palmimo(driver=cast(ServoDriver, driver), auto_wake=False), driver


def test_wake_names_the_silent_motor_and_writes_nothing() -> None:
    robot, driver = _span_robot()
    with pytest.raises(RuntimeError, match=r"of: leg_3_pitch1\. Nothing"):
        robot.wake(duration=0.05)
    assert driver.writes == []
    assert driver.gain_calls == []


def test_timed_return_to_neutral_names_the_silent_motor_and_writes_nothing() -> None:
    robot, driver = _span_robot()
    with pytest.raises(RuntimeError, match="leg_3_pitch1"):
        robot.return_to_neutral(duration=0.05)
    assert driver.writes == []
    assert driver.gain_calls == []


def test_sleep_skips_the_glide_but_still_ramps_gain_when_a_motor_is_silent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    robot, driver = _span_robot()
    robot.sleep(duration=0.05)
    assert driver.writes == []
    assert driver.gain_calls
    assert "leg_3_pitch1" in caplog.text


def test_settle_neck_goal_writes_nothing_when_a_neck_motor_is_silent() -> None:
    robot, driver = _span_robot(silent="neck_yaw")
    robot._settle_neck_goal(cast(ServoDriver, driver), dict.fromkeys(LEG_MOTORS, 2048))
    assert driver.writes == []


def test_dance_end_hold_writes_nothing_when_a_leg_is_silent() -> None:
    robot, driver = _span_robot()
    robot._dance_end_hold(0.01, 0)
    assert driver.writes == []


def test_pose_read_asks_again_only_for_the_motors_that_were_silent() -> None:
    robot, driver = _span_robot()
    driver.always_silent = set()
    driver.script = [{"leg_3_pitch1"}]
    robot.wake(duration=0.05)
    first = cast("tuple[str, ...]", driver.span_requests[0])
    missed = first[first.index("leg_3_pitch1") :]
    assert driver.span_requests[1:] == [(m,) for m in missed]
    assert driver.writes  # the glide ran


def test_wake_raises_when_a_motor_stays_silent_through_its_retries() -> None:
    robot, driver = _span_robot()
    with pytest.raises(RuntimeError, match="leg_3_pitch1"):
        robot.wake(duration=0.05)
    assert driver.span_requests.count(("leg_3_pitch1",)) == 3


def test_pose_read_falls_back_to_read_positions_without_span() -> None:
    driver = _OverloadDriver()
    robot = Palmimo(driver=cast(ServoDriver, driver), auto_wake=False)
    robot.wake(duration=0.05)
    assert driver.writes
    driver.positions.pop("leg_3_pitch1")
    with pytest.raises(RuntimeError, match="leg_3_pitch1"):
        robot.wake(duration=0.05)
