# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jizai Inc.
"""palmimo_sdk — the single window into the Palmimo software stack.

Users import the facade :class:`Palmimo` and (when driving hardware) attach a
:class:`ServoDriver`; everything else (gait/IK computation, servo I/O) lives
behind them.

    from palmimo_sdk import Palmimo

    robot = Palmimo()              # compute-only (sim / tests)
    robot.forward()
    for _ in range(100):
        pos = robot.step()      # dict like {"leg_1_yaw": 2048, ...}

To drive hardware, attach a concrete :class:`ServoDriver` and use the ``with``
protocol (connect / neutral-return / disconnect). :class:`DynamixelDriver` is
the bundled hardware backend (Dynamixel serial bus); it needs the optional
``palmimo-sdk[hardware]`` extra. With no driver attached the facade is
compute-only, and any :class:`ServoDriver` (e.g. the in-memory fake used in the
tests) can be injected by the caller.

Peripherals hang off the same facade: :class:`FaceDisplay`, :class:`Speaker`,
:class:`HeadCamera`, and :class:`Microphone` (or :class:`MicStream`, for a
shared streaming mic) are attached as
``Palmimo(display=..., speaker=..., camera=..., mic=...)`` and share the driver's
connect/disconnect lifecycle. Their ``*Config`` companions are exported
alongside them.

:class:`MicStream` and :class:`Microphone` push captured audio through a
``processors`` chain of :class:`AudioProcessor` (a WAV-bytes-in/WAV-bytes-out
``Protocol``) before handing it to consumers; :class:`EchoCanceller` (DTLN-AEC)
is :class:`MicStream`'s default, cancelling a loudspeaker's echo out of a
microphone channel given a reference channel from the same read. :class:`Denoiser`
is the bundled GTCRN-based noise-removal implementation for a continuous
stream — the fallback when the capture device lacks the extra channel
``EchoCanceller`` needs — and :class:`ClipDenoiser` is its offline counterpart
for a complete, self-contained clip (e.g. :class:`Microphone`'s recordings).

:class:`Speaker` delegates synthesis to a pluggable :class:`TtsEngine`
(:class:`PiperEngine`, over ``piper-plus``, is its default); pass a different
:class:`TtsEngine` to ``Speaker(engine=...)`` to swap backends —
:class:`OpenAiEngine` is the other one built in.
:class:`TtsVoice` is the per-utterance handle an engine's ``load_voice``
returns, and :class:`StreamingTtsVoice` one that starts speaking before its
synthesis has finished.

:func:`find_mixer` sets and reads the hardware volume of the card a speaker or
microphone hint names; :class:`MixerError` is raised when it has none.

:func:`find_servo_port` auto-detects the servo bus's serial port (its
USB-to-servo bridge) without hard-coding platform-specific paths;
:class:`PortDetectionError` is raised when detection fails.
:class:`DynamixelDriver` runs the same detection itself when built with
``port=None`` (the default).
"""

from . import kinematics, shutdown
from ._flight_recorder import CodeVersion, default_incident_dir
from .audio import AudioProcessor, ClipDenoiser, Denoiser, EchoCanceller
from .engine import Motion, MotionEngine
from .hardware_error import HARDWARE_ERROR_BITS, describe_hardware_error
from .io import (
    SAFE_MAX_TICK,
    SAFE_MIN_TICK,
    SUPPORTED_MOTOR_MODELS,
    AlsaMixer,
    DynamixelConnectTimeoutError,
    DynamixelDriver,
    FaceDisplay,
    FaceDisplayConnectTimeoutError,
    FaceDisplayError,
    FaceDisplayFirmwareError,
    HardwareErrorRead,
    HeadCamera,
    HeadCameraConfig,
    Microphone,
    MicrophoneConfig,
    MicStream,
    MixerError,
    OpenAiEngine,
    PiperEngine,
    PortDetectionError,
    ServoDriver,
    ServoPositions,
    ServoTelemetry,
    Speaker,
    SpeakerConfig,
    SpeechHandle,
    StreamingTtsVoice,
    Subscription,
    TtsEngine,
    TtsVoice,
    find_face_port,
    find_mixer,
    find_servo_port,
    palmimo_motor_ids,
    resolve_alsa_device,
    supports_volume,
)
from .keyframes import MAX_JOINT_SPEED_DEG_S, Keyframe, load_keyframes, save_keyframes
from .name_match import PALMIMO_NAMES, NameMatch, NameMatcher, name_skeleton
from .overload import (
    ARM_OVERLOAD_CURRENT,
    LEG_OVERLOAD_CURRENT,
    OVERLOAD_CONSECUTIVE,
    OverloadTrip,
)
from .rail import RAIL_CONSECUTIVE, RAIL_UNDERVOLTAGE_V, RailTrip
from .reservation import ReservationSetupError, ResourceBusyError
from .robot import (
    MotionCancelled,
    NeckPitchDegrees,
    NeckPitchNormalized,
    NeckYawDegrees,
    NeckYawNormalized,
    Palmimo,
    RoutineStep,
    WakeAbortedError,
)
from .thermal import NeckThermalState


__all__ = [
    "ARM_OVERLOAD_CURRENT",
    "HARDWARE_ERROR_BITS",
    "LEG_OVERLOAD_CURRENT",
    "MAX_JOINT_SPEED_DEG_S",
    "OVERLOAD_CONSECUTIVE",
    "PALMIMO_NAMES",
    "RAIL_CONSECUTIVE",
    "RAIL_UNDERVOLTAGE_V",
    "SAFE_MAX_TICK",
    "SAFE_MIN_TICK",
    "SUPPORTED_MOTOR_MODELS",
    "AlsaMixer",
    "AudioProcessor",
    "ClipDenoiser",
    "CodeVersion",
    "Denoiser",
    "DynamixelConnectTimeoutError",
    "DynamixelDriver",
    "EchoCanceller",
    "FaceDisplay",
    "FaceDisplayConnectTimeoutError",
    "FaceDisplayError",
    "FaceDisplayFirmwareError",
    "HardwareErrorRead",
    "HeadCamera",
    "HeadCameraConfig",
    "Keyframe",
    "MicStream",
    "Microphone",
    "MicrophoneConfig",
    "MixerError",
    "Motion",
    "MotionCancelled",
    "MotionEngine",
    "NameMatch",
    "NameMatcher",
    "NeckPitchDegrees",
    "NeckPitchNormalized",
    "NeckThermalState",
    "NeckYawDegrees",
    "NeckYawNormalized",
    "OpenAiEngine",
    "OverloadTrip",
    "Palmimo",
    "PiperEngine",
    "PortDetectionError",
    "RailTrip",
    "ReservationSetupError",
    "ResourceBusyError",
    "RoutineStep",
    "ServoDriver",
    "ServoPositions",
    "ServoTelemetry",
    "Speaker",
    "SpeakerConfig",
    "SpeechHandle",
    "StreamingTtsVoice",
    "Subscription",
    "TtsEngine",
    "TtsVoice",
    "WakeAbortedError",
    "default_incident_dir",
    "describe_hardware_error",
    "find_face_port",
    "find_mixer",
    "find_servo_port",
    "kinematics",
    "load_keyframes",
    "name_skeleton",
    "palmimo_motor_ids",
    "resolve_alsa_device",
    "save_keyframes",
    "shutdown",
    "supports_volume",
]
