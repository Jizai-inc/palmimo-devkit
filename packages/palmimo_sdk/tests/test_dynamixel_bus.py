"""Span reads — the address maths and the partial-sweep split, without hardware.

The bus itself needs a serial port, but the two decisions a span read makes
(which bytes to ask for, and what a half-answered sweep means) are pure
functions here, so they are pinned without one.
"""

import time
from collections.abc import Callable

import dynamixel_sdk
import pytest

from palmimo_sdk.io._dynamixel_bus import (
    CONTROL_TABLE,
    DynamixelBus,
    SpanRead,
    collect_span,
    slice_field,
    span_of,
)
from palmimo_sdk.io.dynamixel import _TORQUE_OFF_RETRY


# Comm results, matching the vendored SDK's robotis_def constants.
COMM_SUCCESS = 0
COMM_TX_FAIL = -1001
COMM_RX_FAIL = -1002

TELEMETRY = ("Present_Current", "Present_Input_Voltage", "Present_Temperature")
# Present_Current(126,2) .. Present_Temperature(146,1) — the range the guards read.
SPAN_START, SPAN_LENGTH = 126, 21


def build_buffer(current: int, decivolts: int, celsius: int) -> list[int]:
    """One motor's answer to the telemetry span, as the servo would send it."""
    buffer = [0] * SPAN_LENGTH
    raw_current = current if current >= 0 else (1 << 16) + current
    buffer[0] = raw_current & 0xFF
    buffer[1] = (raw_current >> 8) & 0xFF
    buffer[144 - SPAN_START] = decivolts & 0xFF
    buffer[145 - SPAN_START] = (decivolts >> 8) & 0xFF
    buffer[146 - SPAN_START] = celsius
    return buffer


def test_span_of_covers_every_requested_register() -> None:
    assert span_of(TELEMETRY) == (SPAN_START, SPAN_LENGTH)


def test_span_of_spans_the_registers_in_between() -> None:
    """The gap between two registers rides along; one request beats two."""
    start, length = span_of(("Present_Current", "Present_Temperature"))
    position_addr, position_size = CONTROL_TABLE["Present_Position"]
    assert start <= position_addr and position_addr + position_size <= start + length


def test_span_of_rejects_an_empty_field_list() -> None:
    with pytest.raises(ValueError):
        span_of(())


def test_span_of_rejects_an_unlisted_register() -> None:
    with pytest.raises(KeyError):
        span_of(("Present_Nonsense",))


def test_slice_field_decodes_each_register_at_its_own_offset() -> None:
    buffer = build_buffer(current=812, decivolts=47, celsius=41)
    assert slice_field(buffer, SPAN_START, "Present_Current") == 812
    assert slice_field(buffer, SPAN_START, "Present_Input_Voltage") == 47
    assert slice_field(buffer, SPAN_START, "Present_Temperature") == 41


def test_slice_field_decodes_current_as_signed() -> None:
    """Present_Current is two's complement — a reverse-torque draw reads negative."""
    buffer = build_buffer(current=-1300, decivolts=47, celsius=41)
    assert slice_field(buffer, SPAN_START, "Present_Current") == -1300


def test_slice_field_leaves_unsigned_registers_alone() -> None:
    """A voltage with the high bit set is a large positive, not a negative."""
    buffer = build_buffer(current=0, decivolts=0xFF01, celsius=0)
    assert slice_field(buffer, SPAN_START, "Present_Input_Voltage") == 0xFF01


def test_collect_span_reads_every_motor_when_all_answer() -> None:
    names = ["leg_1_yaw", "leg_2_yaw"]
    buffers = {n: build_buffer(current=100, decivolts=47, celsius=30) for n in names}
    sweep = collect_span(names, buffers, TELEMETRY, SPAN_START, SPAN_LENGTH)
    assert set(sweep.values) == set(names)
    assert sweep.silent == ()
    assert sweep.unreached == ()


def test_collect_span_keeps_the_answers_collected_before_a_silent_motor() -> None:
    """The point of reading the buffers directly: a failure does not void the rest."""
    names = ["leg_1_yaw", "leg_2_yaw", "leg_3_yaw"]
    buffers: dict[str, list[int]] = {
        "leg_1_yaw": build_buffer(current=100, decivolts=47, celsius=30),
        "leg_2_yaw": [],
        "leg_3_yaw": [],
    }
    sweep = collect_span(names, buffers, TELEMETRY, SPAN_START, SPAN_LENGTH)
    assert set(sweep.values) == {"leg_1_yaw"}
    assert sweep.silent == ("leg_2_yaw",)
    assert sweep.unreached == ("leg_3_yaw",)


def test_collect_span_blames_only_the_motor_that_stopped_the_sweep() -> None:
    """Motors after the silent one were never asked, so they are not silent."""
    names = ["leg_1_yaw", "leg_2_yaw", "leg_3_yaw"]
    buffers: dict[str, list[int]] = {"leg_1_yaw": [], "leg_2_yaw": [], "leg_3_yaw": []}
    sweep = collect_span(names, buffers, TELEMETRY, SPAN_START, SPAN_LENGTH)
    assert sweep.silent == ("leg_1_yaw",)
    assert sweep.unreached == ("leg_2_yaw", "leg_3_yaw")


def test_collect_span_treats_a_short_buffer_as_no_answer() -> None:
    """A truncated reply is not a partial reading; it is not a reading."""
    names = ["leg_1_yaw"]
    buffers = {"leg_1_yaw": build_buffer(current=100, decivolts=47, celsius=30)[:-1]}
    sweep = collect_span(names, buffers, TELEMETRY, SPAN_START, SPAN_LENGTH)
    assert sweep.values == {}
    assert sweep.silent == ("leg_1_yaw",)


def test_collect_span_reports_nothing_for_an_empty_sweep() -> None:
    sweep = collect_span([], {}, TELEMETRY, SPAN_START, SPAN_LENGTH)
    assert sweep.values == {}
    assert sweep.silent == ()
    assert sweep.unreached == ()


class FakeSyncReader:
    """Stands in for ``dynamixel_sdk.GroupSyncRead``, down to how it fails.

    The real reader overwrites its per-motor buffers in place and stops at the
    first motor that does not answer, which is what the span read's failure
    handling is built around — so the fake reproduces exactly that.
    """

    def __init__(self, answers: dict[int, list[int]], tx_results: list[int] | None = None) -> None:
        self.answers = answers
        self.tx_results = tx_results if tx_results is not None else [COMM_SUCCESS]
        self.data_dict: dict[int, list[int]] = {}
        self.start_address = 0
        self.data_length = 0
        self.tx_calls = 0
        self.rx_calls = 0

    def clearParam(self) -> None:  # noqa: N802 - mirrors the vendored SDK's name
        self.data_dict.clear()

    def addParam(self, motor_id: int) -> None:  # noqa: N802 - mirrors the vendored SDK's name
        self.data_dict[motor_id] = []

    def txPacket(self) -> int:  # noqa: N802 - mirrors the vendored SDK's name
        result = self.tx_results[min(self.tx_calls, len(self.tx_results) - 1)]
        self.tx_calls += 1
        return result

    def rxPacket(self) -> int:  # noqa: N802 - mirrors the vendored SDK's name
        self.rx_calls += 1
        for motor_id in self.data_dict:
            answer = self.answers.get(motor_id)
            if answer is None:
                return COMM_RX_FAIL
            self.data_dict[motor_id] = list(answer)
        return COMM_SUCCESS


def make_bus(reader: FakeSyncReader, motors: dict[str, int]) -> DynamixelBus:
    """A bus wired to *reader*, skipping the constructor's dynamixel_sdk import."""
    bus = object.__new__(DynamixelBus)
    bus.motors = motors
    bus.sync_reader = reader
    bus._comm_success = COMM_SUCCESS
    return bus


MOTORS = {"leg_1_yaw": 1, "leg_1_pitch1": 2, "leg_1_pitch2": 3}


@pytest.mark.parametrize("direction", [-1, 0, 1])
def test_read_telemetry_converts_signed_register_bytes_to_physical_units(direction: int) -> None:
    from palmimo_sdk.io.dynamixel import DynamixelDriver

    # Wire bytes, including two's complement, independent of the decoder's table.
    answer = [0] * 23
    answer[0:2] = list((direction * 885).to_bytes(2, "little", signed=True))
    answer[4:8] = list((direction * 100).to_bytes(4, "little", signed=True))
    reader = FakeSyncReader({1: answer})
    bus = make_bus(reader, {"leg_1_yaw": 1})
    driver = DynamixelDriver()
    driver._bus = bus

    telemetry = driver.read_telemetry()

    assert telemetry.velocity == {"leg_1_yaw": pytest.approx(direction * 137.4)}
    assert telemetry.pwm == {"leg_1_yaw": pytest.approx(direction * 100.0)}
    assert reader.tx_calls == 1
    assert (reader.start_address, reader.data_length) == (124, 23)


def test_sync_read_span_reads_every_motor_that_answers() -> None:
    answer = build_buffer(current=812, decivolts=47, celsius=41)
    bus = make_bus(FakeSyncReader({1: answer, 2: answer, 3: answer}), MOTORS)

    sweep = bus.sync_read_span(TELEMETRY)

    assert sweep.values["leg_1_yaw"]["Present_Current"] == 812
    assert set(sweep.values) == set(MOTORS)
    assert sweep.silent == ()


def test_sync_read_span_blames_only_the_motor_that_stopped_the_sweep() -> None:
    answer = build_buffer(current=100, decivolts=47, celsius=30)
    bus = make_bus(FakeSyncReader({1: answer, 3: answer}), MOTORS)  # motor 2 is quiet

    sweep = bus.sync_read_span(TELEMETRY)

    assert set(sweep.values) == {"leg_1_yaw"}
    assert sweep.silent == ("leg_1_pitch1",)
    assert sweep.unreached == ("leg_1_pitch2",)


def test_sync_read_span_blames_no_motor_when_the_request_never_goes_out() -> None:
    """A dead port is not one servo's fault — blaming one would blacklist a healthy servo."""
    answer = build_buffer(current=100, decivolts=47, celsius=30)
    reader = FakeSyncReader({1: answer, 2: answer, 3: answer}, tx_results=[COMM_TX_FAIL])
    bus = make_bus(reader, MOTORS)

    sweep = bus.sync_read_span(TELEMETRY)

    assert sweep.values == {}
    assert sweep.silent == ()
    assert sweep.unreached == tuple(MOTORS)
    assert reader.rx_calls == 0


def test_sync_read_span_retries_only_the_send() -> None:
    answer = build_buffer(current=100, decivolts=47, celsius=30)
    reader = FakeSyncReader({1: answer, 2: answer, 3: answer}, tx_results=[COMM_TX_FAIL, COMM_SUCCESS])
    bus = make_bus(reader, MOTORS)

    sweep = bus.sync_read_span(TELEMETRY, num_retry=1)

    assert set(sweep.values) == set(MOTORS)
    assert reader.tx_calls == 2
    assert reader.rx_calls == 1  # one receive, so a retry cannot overwrite collected answers


def test_sync_read_span_does_not_re_ask_a_motor_that_stayed_quiet() -> None:
    """Retrying the receive would cost the sweep the answers it already has."""
    answer = build_buffer(current=100, decivolts=47, celsius=30)
    reader = FakeSyncReader({1: answer, 3: answer})  # motor 2 is quiet
    bus = make_bus(reader, MOTORS)

    sweep = bus.sync_read_span(TELEMETRY, num_retry=3)

    assert reader.rx_calls == 1
    assert set(sweep.values) == {"leg_1_yaw"}


def test_sync_read_span_sweeps_only_the_named_motors_in_bus_order() -> None:
    answer = build_buffer(current=100, decivolts=47, celsius=30)
    reader = FakeSyncReader({1: answer, 3: answer})
    bus = make_bus(reader, MOTORS)

    sweep = bus.sync_read_span(TELEMETRY, motors=["leg_1_pitch2", "leg_1_yaw"])

    assert list(reader.data_dict) == [1, 3]
    assert set(sweep.values) == {"leg_1_yaw", "leg_1_pitch2"}


def test_sync_read_span_rejects_an_unknown_motor() -> None:
    bus = make_bus(FakeSyncReader({}), MOTORS)
    with pytest.raises(KeyError, match="leg_9_yaw"):
        bus.sync_read_span(TELEMETRY, motors=["leg_9_yaw"])


def test_sync_read_span_reports_nothing_for_an_empty_motor_set() -> None:
    reader = FakeSyncReader({})
    bus = make_bus(reader, MOTORS)

    sweep = bus.sync_read_span(TELEMETRY, motors=[])

    assert sweep == SpanRead()
    assert reader.tx_calls == 0


class FakePacketHandler:
    """Stands in for ``dynamixel_sdk.PacketHandler`` acknowledged writes.

    *silent* ids never answer; an id in *drops* loses that many replies before answering.
    Every reply carries *error*, or the per-id value in *errors*.
    """

    def __init__(
        self,
        silent: set[int],
        error: int = 0,
        errors: dict[int, int] | None = None,
        drops: dict[int, int] | None = None,
    ) -> None:
        self.silent = silent
        self.error = error
        self.errors = errors or {}
        self.drops = dict(drops or {})
        self.writes: list[int] = []

    def writeTxRx(self, port: object, motor_id: int, address: int, length: int, data: list[int]) -> tuple[int, int]:  # noqa: N802 - mirrors the vendored SDK's name
        self.writes.append(motor_id)
        if self.drops.get(motor_id, 0) > 0:
            self.drops[motor_id] -= 1
            return COMM_RX_FAIL, 0
        return (COMM_RX_FAIL if motor_id in self.silent else COMM_SUCCESS), self.errors.get(motor_id, self.error)

    def reboot(self, port: object, motor_id: int) -> tuple[int, int]:
        return self.writeTxRx(port, motor_id, 0, 0, [])

    def ping(self, port: object, motor_id: int) -> tuple[int, int, int]:
        return 1200, COMM_SUCCESS, self.errors.get(motor_id, self.error)

    def getTxRxResult(self, comm: int) -> str:  # noqa: N802 - mirrors the vendored SDK's name
        return "[TxRxResult] There is no status packet!"

    def getRxPacketError(self, error: int) -> str:  # noqa: N802 - mirrors the vendored SDK's name
        return f"[RxPacketError] {error:#04x}"


def make_write_bus(handler: FakePacketHandler) -> DynamixelBus:
    """A bus whose acknowledged writes go to *handler*."""
    bus = make_bus(FakeSyncReader({}), MOTORS)
    bus.packet_handler = handler
    bus.port_handler = object()
    bus._dxl = dynamixel_sdk
    return bus


def test_disable_torque_still_reaches_the_motors_after_a_silent_one() -> None:
    """One unplugged servo must not leave every servo behind it armed."""
    handler = FakePacketHandler(silent={2})
    bus = make_write_bus(handler)

    with pytest.raises(ConnectionError, match=r"1 motor\(s\): leg_1_pitch1"):
        bus.disable_torque()

    assert handler.writes == [1, 2, 3]


@pytest.mark.parametrize(
    ("drops", "raises", "writes"),
    [(1, False, [1, 2, 2, 3]), (2, True, [1, 2, 2, 3])],
    ids=["one_drop_recovers", "two_drops_give_up"],
)
def test_disable_torque_retries_a_dropped_reply_a_bounded_number_of_times(
    drops: int, raises: bool, writes: list[int]
) -> None:
    """With num_retry=1 a single lost reply is survivable, and a silent servo costs exactly two tries."""
    handler = FakePacketHandler(silent=set(), drops={2: drops})
    bus = make_write_bus(handler)

    if raises:
        with pytest.raises(ConnectionError, match=r"1 motor\(s\): leg_1_pitch1"):
            bus.disable_torque(num_retry=1)
    else:
        bus.disable_torque(num_retry=1)

    assert handler.writes == writes


class SilentSerial:
    """A serial port that takes every packet and never answers, like an unplugged servo."""

    def __init__(self) -> None:
        self.packets_sent = 0

    def write(self, packet: bytes) -> int:
        self.packets_sent += 1
        return len(packet)

    def read(self, length: int) -> bytes:
        return b""

    def reset_input_buffer(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("cut", "tries"),
    [
        (lambda bus: bus.disable_torque(num_retry=_TORQUE_OFF_RETRY), 1 + _TORQUE_OFF_RETRY),
        (lambda bus: bus.disconnect(), 6),
    ],
    ids=["guard_cut", "disconnect"],
)
def test_disable_torque_on_a_silent_servo_stalls_for_tens_of_milliseconds_per_try(
    cut: Callable[[DynamixelBus], None], tries: int
) -> None:
    """The SDK's own per-packet timeout (about 34 ms at 1 Mbaud) bounds the stall, through the real handlers."""
    bus = DynamixelBus(port="/dev/null", motors={"leg_1_yaw": 1}, model="xc330-m288")
    serial = SilentSerial()
    bus.port_handler.ser = serial
    bus.port_handler.is_open = True
    bus.port_handler.baudrate = 1_000_000
    bus.port_handler.tx_time_per_byte = 1000.0 / bus.port_handler.baudrate * 10.0

    start = time.monotonic()
    with pytest.raises(ConnectionError, match=r"1 motor\(s\): leg_1_yaw"):
        cut(bus)
    elapsed = time.monotonic() - start

    assert serial.packets_sent == tries
    assert elapsed < tries * 0.1


@pytest.mark.parametrize(
    ("error", "raises"),
    [(0x80, False), (0x80 | 0x04, True), (0x04, True)],
    ids=["alert_only", "alert_and_other", "other_only"],
)
def test_write_fails_only_on_a_status_error_beyond_the_alert_bit(error: int, raises: bool) -> None:
    """The Alert bit flags a latched hardware error; the write itself was processed."""
    bus = make_write_bus(FakePacketHandler(silent=set(), error=error))

    if raises:
        # The message names the rejection code alone, not the masked-off alert.
        with pytest.raises(RuntimeError, match=r"Failed to write 'Torque_Enable' on id 1: \[RxPacketError\] 0x04$"):
            bus.write("Torque_Enable", "leg_1_yaw", 0)
    else:
        bus.write("Torque_Enable", "leg_1_yaw", 0)


@pytest.mark.parametrize("alerted", [False, True], ids=["clean", "alert_on_one"])
def test_enable_torque_stops_at_the_first_motor_that_reports_an_alert(alerted: bool) -> None:
    """A servo that shut down answers the torque write with Alert; torque is not holding."""
    handler = FakePacketHandler(silent=set(), errors={2: 0x80} if alerted else {})
    bus = make_write_bus(handler)

    if alerted:
        with pytest.raises(RuntimeError, match=r"hardware error latched on leg_1_pitch1"):
            bus.enable_torque()
    else:
        bus.enable_torque()

    assert handler.writes == ([1, 2] if alerted else [1, 2, 3])


@pytest.mark.parametrize(
    ("error", "found"),
    [(0x80, True), (0x80 | 0x04, False), (0x04, False)],
    ids=["alert_only", "alert_and_other", "other_only"],
)
def test_ping_counts_a_servo_with_only_the_alert_bit_as_present(error: int, found: bool) -> None:
    bus = make_write_bus(FakePacketHandler(silent=set(), error=error))

    assert (bus._ping(1) == 1200) is found


@pytest.mark.parametrize(
    ("drops", "error"),
    [
        pytest.param(1, 0, id="one_drop_recovers"),
        pytest.param(0, dynamixel_sdk.ERRBIT_ALERT, id="alert_only"),
    ],
)
def test_reboot_retries_a_dropped_reply_and_accepts_the_alert_bit(drops: int, error: int) -> None:
    handler = FakePacketHandler(silent=set(), error=error, drops={2: drops})
    bus = make_write_bus(handler)

    bus.reboot("leg_1_pitch1", num_retry=1)

    assert handler.writes == [2] * (drops + 1)


def test_reboot_raises_when_the_servo_never_acknowledges() -> None:
    handler = FakePacketHandler(silent={2})
    bus = make_write_bus(handler)

    with pytest.raises(ConnectionError, match="reboot id 2"):
        bus.reboot("leg_1_pitch1", num_retry=1)
    assert handler.writes == [2, 2]
