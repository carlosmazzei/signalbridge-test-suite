# Copyright (C) 2026 SignalBridge contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tests for BaseTest module."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

import numpy as np
import pytest

from base_test import (
    DEFAULT_MESSAGE_LENGTH,
    HEADER_BYTES,
    STATISTICS_HEADER_BYTES,
    STATISTICS_ITEMS,
    STATUS_REQUEST_SPACING_S,
    TASK_HEADER_BYTES,
    TASK_ITEMS,
    BaseTest,
)
from result_format import FORMAT_LATENCY_SERIES
from serial_interface import SerialCommand, SerialInterface, frame_received_at


@pytest.fixture
def mock_serial() -> Mock:
    """Fixture for a mocked SerialInterface."""
    ser = Mock(spec=SerialInterface)
    ser.baudrate = 115200
    return ser


@pytest.fixture
def base_test(mock_serial: Mock) -> BaseTest:
    """Fixture for BaseTest with a mocked serial interface."""
    return BaseTest(mock_serial)


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------
class TestBaseTestInit:
    """Tests for BaseTest.__init__."""

    def test_attributes_initialized(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """All attributes should be set to correct initial values."""
        assert base_test.ser is mock_serial
        assert base_test.latency_msg_sent == {}
        assert base_test.latency_msg_received == {}
        assert isinstance(base_test._status_lock, type(threading.Lock()))

    def test_statistics_values_initialized_to_zero(self, base_test: BaseTest) -> None:
        """All statistics values should start at 0."""
        assert set(base_test._statistics_values.keys()) == set(STATISTICS_ITEMS.keys())
        assert all(v == 0 for v in base_test._statistics_values.values())

    def test_statistics_items_include_input_hysteresis_suppressed(self) -> None:
        """The diagnostic hysteresis counter is the 23rd statistics item."""
        assert len(STATISTICS_ITEMS) == 23
        assert STATISTICS_ITEMS[22] == "input_hysteresis_suppressed"

    def test_statistics_updated_at_initialized_to_zero(
        self, base_test: BaseTest
    ) -> None:
        """All statistics timestamps should start at 0.0."""
        assert all(v == 0.0 for v in base_test._statistics_updated_at.values())

    def test_task_values_initialized(self, base_test: BaseTest) -> None:
        """All task values should be initialized with zeroed sub-dicts."""
        for idx in TASK_ITEMS:
            assert idx in base_test._task_values
            assert base_test._task_values[idx]["absolute_time_us"] == 0
            assert base_test._task_values[idx]["percent_time"] == 0
            assert base_test._task_values[idx]["high_watermark"] == 0

    def test_task_updated_at_initialized_to_zero(self, base_test: BaseTest) -> None:
        """All task timestamps should start at 0.0."""
        assert all(v == 0.0 for v in base_test._task_updated_at.values())

    def test_run_id_is_8_hex_chars(self, base_test: BaseTest) -> None:
        """_run_id must be an 8-character lowercase hex string."""
        import re

        assert re.fullmatch(r"[0-9a-f]{8}", base_test._run_id)

    def test_run_id_unique_across_instances(self, mock_serial: Mock) -> None:
        """Each BaseTest instance should get a distinct _run_id."""
        a = BaseTest(mock_serial)
        b = BaseTest(mock_serial)
        assert a._run_id != b._run_id


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------
class TestPublish:
    """Tests for BaseTest.publish."""

    def test_publish_calls_write_and_flush(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """publish() must call ser.write() then ser.flush()."""
        base_test.publish(0, DEFAULT_MESSAGE_LENGTH)
        mock_serial.write.assert_called_once()
        mock_serial.flush.assert_called_once()

    def test_publish_payload_starts_with_header(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """The payload written should start with HEADER_BYTES."""
        base_test.publish(0, DEFAULT_MESSAGE_LENGTH)
        written = mock_serial.write.call_args[0][0]
        assert written[:2] == HEADER_BYTES

    def test_publish_counter_encoded_big_endian(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """Counter bytes should be big-endian encoded at bytes [3:5]."""
        counter = 300
        base_test.publish(counter, DEFAULT_MESSAGE_LENGTH)
        written = mock_serial.write.call_args[0][0]
        assert written[3:5] == counter.to_bytes(2, byteorder="big")

    def test_publish_records_send_time(self, base_test: BaseTest) -> None:
        """publish() should record the send timestamp in latency_msg_sent."""
        before = time.perf_counter()
        base_test.publish(42, DEFAULT_MESSAGE_LENGTH)
        after = time.perf_counter()
        assert 42 in base_test.latency_msg_sent
        assert before <= base_test.latency_msg_sent[42] <= after

    def test_publish_different_counters_stored_independently(
        self, base_test: BaseTest
    ) -> None:
        """Each counter should have its own entry in latency_msg_sent."""
        base_test.publish(1, DEFAULT_MESSAGE_LENGTH)
        base_test.publish(2, DEFAULT_MESSAGE_LENGTH)
        assert 1 in base_test.latency_msg_sent
        assert 2 in base_test.latency_msg_sent
        assert len(base_test.latency_msg_sent) == 2

    def test_publish_payload_length_matches_message_length(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """Payload should be exactly `message_length` bytes long."""
        for length in [6, 7, 8, 9, 10]:
            mock_serial.reset_mock()
            base_test.publish(0, length)
            written = mock_serial.write.call_args[0][0]
            assert len(written) == length


# ---------------------------------------------------------------------------
# handle_message — ECHO_COMMAND
# ---------------------------------------------------------------------------
class TestHandleMessageEcho:
    """Tests for BaseTest.handle_message, ECHO_COMMAND branch."""

    def _make_echo_data(self, counter: int) -> bytes:
        """Build a fake decoded_data for an ECHO_COMMAND with the given counter."""
        # bytes[3,4] hold the big-endian counter
        prefix = bytes([0x00, 0x00, 0x00])
        return prefix + counter.to_bytes(2, byteorder="big")

    def test_echo_command_stores_latency(self, base_test: BaseTest) -> None:
        """ECHO_COMMAND stores received latency for the correct counter."""
        counter = 5
        base_test.latency_msg_sent[counter] = time.perf_counter() - 0.01
        data = self._make_echo_data(counter)
        base_test.handle_message(SerialCommand.ECHO_COMMAND.value, data)
        assert counter in base_test.latency_msg_received
        assert base_test.latency_msg_received[counter] > 0

    def test_echo_command_index_error_does_not_raise(self, base_test: BaseTest) -> None:
        """IndexError should be caught silently."""
        # Too-short data triggers IndexError
        base_test.handle_message(SerialCommand.ECHO_COMMAND.value, bytes([0x00]))

    def test_echo_command_key_error_does_not_raise(self, base_test: BaseTest) -> None:
        """KeyError (counter not in sent dict) should be caught silently."""
        data = self._make_echo_data(999)  # counter not in sent dict
        base_test.handle_message(SerialCommand.ECHO_COMMAND.value, data)
        # Should not raise; counter not stored
        assert 999 not in base_test.latency_msg_received


# ---------------------------------------------------------------------------
# handle_message — STATISTICS_STATUS_COMMAND
# ---------------------------------------------------------------------------
class TestHandleMessageStatistics:
    """Tests for BaseTest.handle_message, STATISTICS_STATUS_COMMAND branch."""

    def _make_stats_data(self, index: int, value: int) -> bytes:
        """Build fake decoded_data for a statistics status message."""
        prefix = bytes([0x00, 0x00, 0x00, index])
        return prefix + value.to_bytes(4, byteorder="big")

    def test_statistics_stores_value(self, base_test: BaseTest) -> None:
        """Valid statistics status updates _statistics_values."""
        idx = 0
        expected_value = 42
        data = self._make_stats_data(idx, expected_value)
        base_test.handle_message(SerialCommand.STATISTICS_STATUS_COMMAND.value, data)
        assert base_test._statistics_values[idx] == expected_value

    def test_statistics_updates_timestamp(self, base_test: BaseTest) -> None:
        """Valid statistics status updates _statistics_updated_at."""
        idx = 2
        data = self._make_stats_data(idx, 7)
        before = time.perf_counter()
        base_test.handle_message(SerialCommand.STATISTICS_STATUS_COMMAND.value, data)
        assert base_test._statistics_updated_at[idx] >= before

    def test_statistics_unknown_index_not_stored(self, base_test: BaseTest) -> None:
        """Index not in STATISTICS_ITEMS should be ignored."""
        unknown_idx = 99
        data = self._make_stats_data(unknown_idx, 1)
        base_test.handle_message(SerialCommand.STATISTICS_STATUS_COMMAND.value, data)
        assert unknown_idx not in base_test._statistics_values

    def test_statistics_index_error_caught(self, base_test: BaseTest) -> None:
        """Short message should not raise."""
        base_test.handle_message(
            SerialCommand.STATISTICS_STATUS_COMMAND.value, bytes([0x00])
        )


# ---------------------------------------------------------------------------
# handle_message — TASK_STATUS_COMMAND
# ---------------------------------------------------------------------------
class TestHandleMessageTask:
    """Tests for BaseTest.handle_message, TASK_STATUS_COMMAND branch."""

    def _make_task_data(
        self, index: int, abs_time: int, perc_time: int, h_watermark: int
    ) -> bytes:
        prefix = bytes([0x00, 0x00, 0x00, index])
        return (
            prefix
            + abs_time.to_bytes(4, byteorder="big")
            + perc_time.to_bytes(4, byteorder="big")
            + h_watermark.to_bytes(4, byteorder="big")
        )

    def test_task_stores_values(self, base_test: BaseTest) -> None:
        """Task status message stores abs_time, perc_time, h_watermark."""
        idx = 0
        data = self._make_task_data(idx, 1000, 50, 512)
        base_test.handle_message(SerialCommand.TASK_STATUS_COMMAND.value, data)
        entry = base_test._task_values[idx]
        assert entry["absolute_time_us"] == 1000
        assert entry["percent_time"] == 50
        assert entry["high_watermark"] == 512

    def test_watchdog_task_status_is_not_heap(self, base_test: BaseTest) -> None:
        """Index 9 stores supervisor metrics without changing the heap value."""
        idx = 9
        data = self._make_task_data(idx, 2000, 25, 77)
        base_test.handle_message(SerialCommand.TASK_STATUS_COMMAND.value, data)

        assert TASK_ITEMS[idx] == "watchdog_task"
        assert base_test._task_values[idx] == {
            "absolute_time_us": 2000,
            "percent_time": 25,
            "high_watermark": 77,
        }
        assert base_test._min_free_heap_bytes == 0

    def test_task_status_updates_timestamp(self, base_test: BaseTest) -> None:
        """Task status message updates _task_updated_at."""
        idx = 1
        data = self._make_task_data(idx, 0, 0, 0)
        before = time.perf_counter()
        base_test.handle_message(SerialCommand.TASK_STATUS_COMMAND.value, data)
        assert base_test._task_updated_at[idx] >= before

    def test_task_unknown_index_not_stored(self, base_test: BaseTest) -> None:
        """Unknown task index should be ignored."""
        data = self._make_task_data(99, 1000, 50, 512)
        base_test.handle_message(SerialCommand.TASK_STATUS_COMMAND.value, data)
        assert 99 not in base_test._task_values

    def test_task_index_error_caught(self, base_test: BaseTest) -> None:
        """Short message should not raise."""
        base_test.handle_message(SerialCommand.TASK_STATUS_COMMAND.value, bytes([0x00]))


# ---------------------------------------------------------------------------
# _calculate_test_results
# ---------------------------------------------------------------------------
class TestCalculateTestResults:
    """Tests for BaseTest._calculate_test_results."""

    def test_returns_zeros_when_no_results(self, base_test: BaseTest) -> None:
        """Empty received dict returns a zeroed result."""
        result = base_test._calculate_test_results(
            test=0, samples=10, waiting_time=0.05, bitrate=1000.0
        )
        assert result["latency_avg"] == 0
        assert result["latency_min"] == 0
        assert result["latency_max"] == 0
        assert result["latency_p95"] == 0
        assert result["dropped_messages"] == 0

    def test_calculates_correct_averages(self, base_test: BaseTest) -> None:
        """avg/min/max should match expected values from known latencies."""
        latencies = {0: 0.01, 1: 0.02, 2: 0.03}
        base_test.latency_msg_sent = dict.fromkeys(latencies, 0.0)
        base_test.latency_msg_received = dict(latencies)
        result = base_test._calculate_test_results(
            test=1, samples=3, waiting_time=0.0, bitrate=100.0
        )
        assert result["latency_avg"] == pytest.approx(0.02)
        assert result["latency_min"] == pytest.approx(0.01)
        assert result["latency_max"] == pytest.approx(0.03)

    def test_p95_latency_calculated(self, base_test: BaseTest) -> None:
        """p95 should be correct percentile of known values."""
        latencies = {i: float(i + 1) for i in range(20)}
        base_test.latency_msg_sent = dict.fromkeys(latencies, 0.0)
        base_test.latency_msg_received = dict(latencies)
        result = base_test._calculate_test_results(
            test=0, samples=20, waiting_time=0.0, bitrate=500.0
        )
        expected_p95 = float(np.percentile(list(latencies.values()), 95))
        assert result["latency_p95"] == pytest.approx(expected_p95)

    def test_dropped_messages_count(self, base_test: BaseTest) -> None:
        """dropped_messages = len(sent) - len(received)."""
        base_test.latency_msg_sent = {0: 0.0, 1: 0.0, 2: 0.0}
        base_test.latency_msg_received = {0: 0.01}
        result = base_test._calculate_test_results(
            test=0, samples=3, waiting_time=0.0, bitrate=0.0
        )
        assert result["dropped_messages"] == 2

    def test_result_dict_contains_all_fields(self, base_test: BaseTest) -> None:
        """Result dict must include all expected keys."""
        base_test.latency_msg_received = {0: 0.01}
        base_test.latency_msg_sent = {0: 0.0}
        result = base_test._calculate_test_results(
            test=2, samples=1, waiting_time=0.1, bitrate=5000.0, jitter=True
        )
        assert result["test"] == 2
        assert result["waiting_time"] == pytest.approx(0.1)
        assert result["samples"] == 1
        assert result["jitter"] is True
        assert result["bitrate"] == pytest.approx(5000.0)

    def test_zero_result_dict_contains_all_fields(self, base_test: BaseTest) -> None:
        """Zero result dict must include all expected keys."""
        result = base_test._calculate_test_results(
            test=0, samples=5, waiting_time=0.05, bitrate=9600.0, jitter=False
        )
        assert "test" in result
        assert "waiting_time" in result
        assert "samples" in result
        assert "latency_avg" in result
        assert "latency_min" in result
        assert "latency_max" in result
        assert "latency_p95" in result
        assert "jitter" in result
        assert "bitrate" in result
        assert "dropped_messages" in result


# ---------------------------------------------------------------------------
# _write_output_to_file
# ---------------------------------------------------------------------------
class TestWriteOutputToFile:
    """Tests for BaseTest._write_output_to_file."""

    def test_writes_json_to_file(self, base_test: BaseTest) -> None:
        """Must call json.dump with the correct data."""
        data = [{"test": 0, "latency_avg": 0.01}]
        m = mock_open()
        with patch("pathlib.Path.open", m):
            base_test._write_output_to_file(Path("output.json"), data)
        handle = m()
        written = "".join(call.args[0] for call in handle.write.call_args_list)
        parsed = json.loads(written)
        assert parsed["format_type"] == FORMAT_LATENCY_SERIES
        assert parsed["format_version"] == 1
        assert parsed["payload"] == data

    def test_oserror_is_caught(self, base_test: BaseTest) -> None:
        """OSError during file write should not propagate."""
        with patch("pathlib.Path.open", side_effect=OSError("disk full")):
            base_test._write_output_to_file(Path("output.json"), [])


# ---------------------------------------------------------------------------
# _status_update
# ---------------------------------------------------------------------------
class TestStatusUpdate:
    """Tests for BaseTest._status_update."""

    def test_writes_correct_payload(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """Payload = header + [0x01] + index_byte."""
        header = STATISTICS_HEADER_BYTES
        index = 5
        base_test._status_update(header, index)
        expected = header + bytes([0x01]) + index.to_bytes(1, byteorder="big")
        mock_serial.write.assert_called_once_with(expected)

    def test_task_header_used_correctly(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """TASK_HEADER_BYTES should appear at the start of task update payloads."""
        base_test._status_update(TASK_HEADER_BYTES, 3)
        written = mock_serial.write.call_args[0][0]
        assert written[: len(TASK_HEADER_BYTES)] == TASK_HEADER_BYTES

    def test_index_big_endian_single_byte(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """Index should be encoded as a single byte."""
        base_test._status_update(STATISTICS_HEADER_BYTES, 10)
        written = mock_serial.write.call_args[0][0]
        # Format: header(2) + 0x01(1) + index(1)
        assert written[-1] == 10
        assert len(written) == len(STATISTICS_HEADER_BYTES) + 2


# ---------------------------------------------------------------------------
# _calculate_status_delta
# ---------------------------------------------------------------------------
class TestCalculateStatusDelta:
    """Tests for BaseTest._calculate_status_delta."""

    def _make_snapshot(self, stat_val: int = 0, task_val: int = 0) -> dict:
        statistics = dict.fromkeys(STATISTICS_ITEMS.values(), stat_val)
        tasks = {
            name: {
                "absolute_time_us": task_val,
                "percent_time": task_val,
                "high_watermark": task_val,
            }
            for name in TASK_ITEMS.values()
        }
        return {"statistics": statistics, "tasks": tasks}

    def test_zero_delta_when_snapshots_equal(self, base_test: BaseTest) -> None:
        """Delta should be 0 for all keys when before == after."""
        snap = self._make_snapshot(10, 100)
        delta = base_test._calculate_status_delta(snap, snap)
        assert all(v == 0 for v in delta["statistics"].values())

    def test_positive_delta_computed_correctly(self, base_test: BaseTest) -> None:
        """Statistics delta should be after - before."""
        before = self._make_snapshot(5, 0)
        after = self._make_snapshot(12, 0)
        delta = base_test._calculate_status_delta(before, after)
        assert all(v == 7 for v in delta["statistics"].values())

    def test_task_delta_computed_correctly(self, base_test: BaseTest) -> None:
        """Task delta should compute differences for each sub-field."""
        before = self._make_snapshot(0, 100)
        after = self._make_snapshot(0, 250)
        delta = base_test._calculate_status_delta(before, after)
        for task_delta in delta["tasks"].values():
            assert task_delta["absolute_time_us"] == 150
            assert task_delta["percent_time"] == 150
            assert task_delta["high_watermark"] == 150

    def test_delta_keys_match_statistics_items(self, base_test: BaseTest) -> None:
        """Statistics delta dict keys should match STATISTICS_ITEMS names."""
        snap = self._make_snapshot()
        delta = base_test._calculate_status_delta(snap, snap)
        assert set(delta["statistics"].keys()) == set(STATISTICS_ITEMS.values())

    def test_delta_keys_match_task_items(self, base_test: BaseTest) -> None:
        """Task delta dict keys should match TASK_ITEMS names."""
        snap = self._make_snapshot()
        delta = base_test._calculate_status_delta(snap, snap)
        assert set(delta["tasks"].keys()) == set(TASK_ITEMS.values())


# ---------------------------------------------------------------------------
# _get_user_input
# ---------------------------------------------------------------------------
class TestGetUserInput:
    """Tests for BaseTest._get_user_input."""

    def test_returns_default_on_empty_input(self, base_test: BaseTest) -> None:
        """Empty input (just Enter) should return the default value."""
        with patch("builtins.input", return_value=""):
            result = base_test._get_user_input("prompt", 42)
        assert result == 42

    def test_returns_converted_value_on_non_empty_input(
        self, base_test: BaseTest
    ) -> None:
        """Non-empty input should be converted to the type of default."""
        with patch("builtins.input", return_value="99"):
            result = base_test._get_user_input("prompt", 10)
        assert result == 99
        assert isinstance(result, int)

    def test_returns_default_for_whitespace_only(self, base_test: BaseTest) -> None:
        """Whitespace-only input should be treated as empty."""
        with patch("builtins.input", return_value="   "):
            result = base_test._get_user_input("prompt", 5)
        assert result == 5

    def test_float_conversion(self, base_test: BaseTest) -> None:
        """Float default causes float conversion."""
        with patch("builtins.input", return_value="3.14"):
            result = base_test._get_user_input("prompt", 0.0)
        assert result == pytest.approx(3.14)

    def test_includes_default_in_prompt(self, base_test: BaseTest) -> None:
        """Prompt string should mention the default value."""
        with patch("base_test.console.input", return_value="") as mock_input:
            base_test._get_user_input("Enter value", 77)
        call_arg = mock_input.call_args[0][0]
        assert "77" in call_arg


# ---------------------------------------------------------------------------
# _request_status_snapshot
# ---------------------------------------------------------------------------
class TestRequestStatusSnapshot:
    """Tests for BaseTest._request_status_snapshot."""

    def test_returns_incomplete_when_ser_is_none(self, mock_serial: Mock) -> None:
        """When ser is None, should return incomplete snapshot."""
        bt = BaseTest(mock_serial)
        bt.ser = None
        result = bt._request_status_snapshot()
        assert result["complete"] is False
        assert result["statistics"] == {}
        assert result["tasks"] == {}
        assert result["received"]["statistics"] == 0
        assert result["received"]["tasks"] == 0

    def test_sends_status_update_for_all_items(self, base_test: BaseTest) -> None:
        """Should call _status_update for every STATISTICS and TASK item."""
        with (
            patch("base_test.time.sleep", return_value=None),
            patch.object(base_test, "_status_update") as mock_update,
            # Make perf_counter exceed deadline immediately so we don't loop
            patch(
                "base_test.time.perf_counter",
                side_effect=[
                    100.0,  # snapshot_marker
                    100.0,  # deadline = perf_counter() + timeout_s
                    200.0,  # first while check -> exceeds deadline, exit loop
                    200.0,  # (any extra calls)
                ],
            ),
        ):
            base_test._request_status_snapshot(timeout_s=1.0)

        stat_calls = [
            c for c in mock_update.call_args_list if c[0][0] == STATISTICS_HEADER_BYTES
        ]
        task_calls = [
            c for c in mock_update.call_args_list if c[0][0] == TASK_HEADER_BYTES
        ]
        assert len(stat_calls) == len(STATISTICS_ITEMS)
        assert len(task_calls) == len(TASK_ITEMS)

    def test_complete_when_all_responses_received(self, base_test: BaseTest) -> None:
        """Should return complete=True when all items respond before deadline."""
        marker_time = 100.0

        # Pre-populate all timestamps as if responses came back after marker
        for idx in STATISTICS_ITEMS:
            base_test._statistics_updated_at[idx] = marker_time + 0.5
        for idx in TASK_ITEMS:
            base_test._task_updated_at[idx] = marker_time + 0.5

        call_count = [0]

        def fake_perf_counter() -> float:
            call_count[0] += 1
            # First call: snapshot_marker
            if call_count[0] == 1:
                return marker_time
            # Second call: deadline calculation
            if call_count[0] == 2:
                return marker_time + 0.01
            # Subsequent: within deadline so the loop checks and finds complete
            return marker_time + 0.02

        with (
            patch("base_test.time.sleep", return_value=None),
            patch("base_test.time.perf_counter", side_effect=fake_perf_counter),
        ):
            result = base_test._request_status_snapshot(timeout_s=5.0)

        assert result["complete"] is True
        assert result["received"]["statistics"] == len(STATISTICS_ITEMS)
        assert result["received"]["tasks"] == len(TASK_ITEMS)

    def test_incomplete_when_timeout_exceeded(self, base_test: BaseTest) -> None:
        """Should return complete=False when timeout expires with partial responses."""
        marker_time = 100.0

        # Only update a subset of statistics timestamps
        for idx in list(STATISTICS_ITEMS.keys())[:5]:
            base_test._statistics_updated_at[idx] = marker_time + 0.5

        call_count = [0]

        def fake_perf_counter() -> float:
            call_count[0] += 1
            if call_count[0] == 1:
                return marker_time
            if call_count[0] == 2:
                return marker_time + 0.01
            # Immediately exceed deadline
            return marker_time + 10.0

        with (
            patch("base_test.time.sleep", return_value=None),
            patch("base_test.time.perf_counter", side_effect=fake_perf_counter),
        ):
            result = base_test._request_status_snapshot(timeout_s=1.0)

        assert result["complete"] is False
        assert result["received"]["statistics"] == 5
        assert result["received"]["tasks"] == 0

    def test_statistics_values_returned_in_snapshot(self, base_test: BaseTest) -> None:
        """Snapshot should contain the current statistics values."""
        base_test._statistics_values[0] = 42
        base_test._statistics_values[12] = 999

        # Exceed deadline immediately
        with (
            patch("base_test.time.sleep", return_value=None),
            patch(
                "base_test.time.perf_counter",
                side_effect=[
                    100.0,
                    100.0,
                    200.0,
                    200.0,
                ],
            ),
        ):
            result = base_test._request_status_snapshot(timeout_s=1.0)

        assert result["statistics"]["queue_send_error"] == 42
        assert result["statistics"]["bytes_sent"] == 999

    def test_task_values_returned_in_snapshot(self, base_test: BaseTest) -> None:
        """Snapshot should contain the current task values."""
        base_test._task_values[0] = {
            "absolute_time_us": 5000,
            "percent_time": 25,
            "high_watermark": 1024,
        }

        with (
            patch("base_test.time.sleep", return_value=None),
            patch(
                "base_test.time.perf_counter",
                side_effect=[
                    100.0,
                    100.0,
                    200.0,
                    200.0,
                ],
            ),
        ):
            result = base_test._request_status_snapshot(timeout_s=1.0)

        assert result["tasks"]["cdc_task"]["absolute_time_us"] == 5000
        assert result["tasks"]["cdc_task"]["percent_time"] == 25
        assert result["tasks"]["cdc_task"]["high_watermark"] == 1024


# ---------------------------------------------------------------------------
# publish — trailer byte verification
# ---------------------------------------------------------------------------
class TestPublishTrailerByte:
    """Tests for trailer byte content in publish payloads."""

    def test_publish_trailer_byte_value(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """Trailer section of payload should be filled with 0x02 bytes."""
        message_length = 10
        base_test.publish(0, message_length)
        written = mock_serial.write.call_args[0][0]
        # Layout: HEADER(2) + m_length(1) + counter(2) + trailer(remaining)
        trailer = written[5:]
        assert len(trailer) > 0
        assert all(b == 0x02 for b in trailer)

    def test_publish_trailer_all_0x02_various_lengths(
        self, base_test: BaseTest, mock_serial: Mock
    ) -> None:
        """Trailer bytes should all be 0x02 for different message lengths."""
        for length in [7, 8, 9, 10]:
            mock_serial.reset_mock()
            base_test.publish(0, length)
            written = mock_serial.write.call_args[0][0]
            trailer = written[5:]
            expected_trailer_len = length - len(HEADER_BYTES) - 3
            assert len(trailer) == expected_trailer_len
            assert trailer == bytes([0x02] * expected_trailer_len)


# ---------------------------------------------------------------------------
# handle_message — ECHO latency bounds
# ---------------------------------------------------------------------------
class TestEchoLatencyBounds:
    """Tests for echo latency being positive and bounded."""

    def _make_echo_data(self, counter: int) -> bytes:
        """Build a fake decoded_data for an ECHO_COMMAND with the given counter."""
        prefix = bytes([0x00, 0x00, 0x00])
        return prefix + counter.to_bytes(2, byteorder="big")

    def test_echo_latency_is_positive_and_bounded(self, base_test: BaseTest) -> None:
        """Echo latency should be > 0 and < 1.0 second."""
        counter = 10
        base_test.latency_msg_sent[counter] = time.perf_counter() - 0.005
        data = self._make_echo_data(counter)
        base_test.handle_message(SerialCommand.ECHO_COMMAND.value, data)
        latency = base_test.latency_msg_received[counter]
        assert latency > 0
        assert latency < 1.0

    def test_echo_latency_reflects_send_time_difference(
        self, base_test: BaseTest
    ) -> None:
        """Latency should approximately reflect the time delta from send."""
        counter = 20
        base_test.latency_msg_sent[counter] = time.perf_counter() - 0.050
        data = self._make_echo_data(counter)
        base_test.handle_message(SerialCommand.ECHO_COMMAND.value, data)
        latency = base_test.latency_msg_received[counter]
        assert latency >= 0.040
        assert latency < 1.0


# ---------------------------------------------------------------------------
# handle_message — STATISTICS with multiple values
# ---------------------------------------------------------------------------
class TestStatisticsWithDifferentValues:
    """Tests for statistics handling with multiple distinct values."""

    def _make_stats_data(self, index: int, value: int) -> bytes:
        """Build fake decoded_data for a statistics status message."""
        prefix = bytes([0x00, 0x00, 0x00, index])
        return prefix + value.to_bytes(4, byteorder="big")

    def test_statistics_with_different_values(self, base_test: BaseTest) -> None:
        """Multiple statistics values should be stored independently."""
        test_cases = [
            (0, 100),
            (1, 200),
            (5, 999),
            (12, 54321),
        ]
        for idx, value in test_cases:
            data = self._make_stats_data(idx, value)
            base_test.handle_message(
                SerialCommand.STATISTICS_STATUS_COMMAND.value, data
            )

        for idx, expected in test_cases:
            assert base_test._statistics_values[idx] == expected

    def test_statistics_slice_bounds_correct(self, base_test: BaseTest) -> None:
        """Verify bytes [4:8] are read correctly for the 4-byte value."""
        # Use a value that would differ if slicing is off by one
        idx = 3
        value = 0x01020304
        data = self._make_stats_data(idx, value)
        base_test.handle_message(SerialCommand.STATISTICS_STATUS_COMMAND.value, data)
        assert base_test._statistics_values[idx] == 0x01020304

    def test_statistics_value_zero_vs_nonzero(self, base_test: BaseTest) -> None:
        """Setting a value and then overwriting with zero should store zero."""
        idx = 7
        data_nonzero = self._make_stats_data(idx, 500)
        base_test.handle_message(
            SerialCommand.STATISTICS_STATUS_COMMAND.value, data_nonzero
        )
        assert base_test._statistics_values[idx] == 500

        data_zero = self._make_stats_data(idx, 0)
        base_test.handle_message(
            SerialCommand.STATISTICS_STATUS_COMMAND.value, data_zero
        )
        assert base_test._statistics_values[idx] == 0


# ---------------------------------------------------------------------------
# _write_output_to_file — encoding verification
# ---------------------------------------------------------------------------
class TestWriteOutputEncoding:
    """Tests for _write_output_to_file encoding parameter."""

    def test_write_output_encoding_utf8(self, base_test: BaseTest) -> None:
        """open() should be called with encoding='utf-8'."""
        data = [{"test": 0}]
        m = mock_open()
        with patch("pathlib.Path.open", m):
            base_test._write_output_to_file(Path("output.json"), data)
        m.assert_called_once_with("w", encoding="utf-8")


# ---------------------------------------------------------------------------
# _calculate_status_delta — missing keys
# ---------------------------------------------------------------------------
class TestStatusDeltaMissingKeys:
    """Tests for _calculate_status_delta with missing keys."""

    def test_status_delta_missing_keys_in_before(self, base_test: BaseTest) -> None:
        """When 'before' has empty statistics, defaults to 0 via .get()."""
        before = {"statistics": {}, "tasks": {}}
        after = {
            "statistics": dict.fromkeys(STATISTICS_ITEMS.values(), 10),
            "tasks": {
                name: {
                    "absolute_time_us": 100,
                    "percent_time": 50,
                    "high_watermark": 200,
                }
                for name in TASK_ITEMS.values()
            },
        }
        delta = base_test._calculate_status_delta(before, after)
        for key in STATISTICS_ITEMS.values():
            assert delta["statistics"][key] == 10
        for task_delta in delta["tasks"].values():
            assert task_delta["absolute_time_us"] == 100
            assert task_delta["percent_time"] == 50
            assert task_delta["high_watermark"] == 200

    def test_status_delta_missing_keys_in_after(self, base_test: BaseTest) -> None:
        """When 'after' has empty statistics, defaults to 0 via .get()."""
        before = {
            "statistics": dict.fromkeys(STATISTICS_ITEMS.values(), 10),
            "tasks": {
                name: {
                    "absolute_time_us": 100,
                    "percent_time": 50,
                    "high_watermark": 200,
                }
                for name in TASK_ITEMS.values()
            },
        }
        after = {"statistics": {}, "tasks": {}}
        delta = base_test._calculate_status_delta(before, after)
        for key in STATISTICS_ITEMS.values():
            assert delta["statistics"][key] == -10
        for task_delta in delta["tasks"].values():
            assert task_delta["absolute_time_us"] == -100
            assert task_delta["percent_time"] == -50
            assert task_delta["high_watermark"] == -200

    def test_status_delta_both_empty(self, base_test: BaseTest) -> None:
        """When both snapshots have empty dicts, all deltas should be 0."""
        before = {"statistics": {}, "tasks": {}}
        after = {"statistics": {}, "tasks": {}}
        delta = base_test._calculate_status_delta(before, after)
        for key in STATISTICS_ITEMS.values():
            assert delta["statistics"][key] == 0
        for task_delta in delta["tasks"].values():
            assert task_delta["absolute_time_us"] == 0
            assert task_delta["percent_time"] == 0
            assert task_delta["high_watermark"] == 0

    def test_status_delta_partial_keys(self, base_test: BaseTest) -> None:
        """When only some keys are present, missing ones default to 0."""
        first_stat = next(iter(STATISTICS_ITEMS.values()))
        first_task = next(iter(TASK_ITEMS.values()))
        before = {
            "statistics": {first_stat: 5},
            "tasks": {
                first_task: {
                    "absolute_time_us": 10,
                    "percent_time": 20,
                    "high_watermark": 30,
                }
            },
        }
        after = {
            "statistics": {first_stat: 15},
            "tasks": {
                first_task: {
                    "absolute_time_us": 50,
                    "percent_time": 60,
                    "high_watermark": 70,
                }
            },
        }
        delta = base_test._calculate_status_delta(before, after)
        assert delta["statistics"][first_stat] == 10
        assert delta["tasks"][first_task]["absolute_time_us"] == 40
        assert delta["tasks"][first_task]["percent_time"] == 40
        assert delta["tasks"][first_task]["high_watermark"] == 40
        # Other stats should be 0 - 0 = 0
        second_stat = list(STATISTICS_ITEMS.values())[1]
        assert delta["statistics"][second_stat] == 0


class TestBooleanPromptParsing:
    """Boolean prompts must be parseable as words, not cast via bool()."""

    @pytest.mark.parametrize(
        ("entered", "expected"),
        [
            ("False", False),
            ("false", False),
            ("no", False),
            ("n", False),
            ("0", False),
            ("anything else", False),
            ("True", True),
            ("true", True),
            ("yes", True),
            ("y", True),
            ("1", True),
            ("  TRUE  ", True),
        ],
    )
    def test_bool_input_parsed_by_word(self, entered: str, *, expected: bool) -> None:
        """bool("False") is True, so a plain cast would make "no" impossible."""
        base = BaseTest(Mock())
        with patch("base_test.console.input", return_value=entered):
            assert base._get_user_input("Enable?", default_value=False) is expected

    def test_bool_empty_input_keeps_default(self) -> None:
        """An empty answer keeps whichever default was offered."""
        base = BaseTest(Mock())
        with patch("base_test.console.input", return_value=""):
            assert base._get_user_input("Enable?", default_value=True) is True
            assert base._get_user_input("Enable?", default_value=False) is False

    def test_invalid_numeric_input_falls_back_to_default(self) -> None:
        """A non-numeric answer must not abort the whole mode."""
        base = BaseTest(Mock())
        with patch("base_test.console.input", return_value="abc"):
            assert base._get_user_input("Samples", 255) == 255
            assert base._get_user_input("Wait", 1.5) == 1.5

    def test_valid_numeric_input_still_cast(self) -> None:
        """Normal numeric entry keeps working."""
        base = BaseTest(Mock())
        with patch("base_test.console.input", return_value="42"):
            assert base._get_user_input("Samples", 255) == 42


class TestLatencyThreadSafety:
    """The latency dicts are written from the processing thread."""

    def test_snapshot_stable_while_echoes_arrive(self) -> None:
        """_latency_snapshot must not raise while handle_message inserts."""
        base = BaseTest(Mock())
        stop = threading.Event()

        def writer() -> None:
            counter = 0
            while not stop.is_set():
                # Cycle over a bounded key range: an ever-growing dict would
                # make each snapshot copy progressively slower, not more racy.
                key = counter % 64
                with base._latency_lock:
                    base.latency_msg_sent[key] = 0.0
                    base.latency_msg_received[key] = 0.001
                    if key == 0:
                        base.latency_msg_sent.clear()
                        base.latency_msg_received.clear()
                counter += 1

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            for _ in range(2000):
                # Copying the live dict here would raise
                # "dictionary changed size during iteration".
                latencies, sent, received = base._latency_snapshot()
                assert len(latencies) == received
                assert sent >= received
        finally:
            stop.set()
            thread.join(timeout=5)

    def test_reset_clears_both_dicts(self) -> None:
        """_reset_latency replaces the paired clear() calls."""
        base = BaseTest(Mock())
        base.latency_msg_sent[1] = 0.0
        base.latency_msg_received[1] = 0.5

        base._reset_latency()

        assert base._latency_snapshot() == ([], 0, 0)


class TestStatusSnapshotCost:
    """Pacing dominates snapshot cost, so the request count matters."""

    @staticmethod
    def _tester() -> BaseTest:
        base = BaseTest(Mock(spec=SerialInterface))
        # Mark every slot as fresh so the collection loop exits immediately.
        for idx in STATISTICS_ITEMS:
            base._statistics_updated_at[idx] = float("inf")
        for idx in TASK_ITEMS:
            base._task_updated_at[idx] = float("inf")
        return base

    def test_full_snapshot_requests_every_item(self) -> None:
        """The default still polls all statistics and task slots."""
        base = self._tester()
        with patch.object(base, "_status_update") as upd, patch("base_test.time.sleep"):
            result = base._request_status_snapshot()
        assert upd.call_count == len(STATISTICS_ITEMS) + len(TASK_ITEMS)
        assert result["complete"] is True
        assert set(result["tasks"]) == set(TASK_ITEMS.values())

    def test_stats_only_snapshot_skips_task_requests(self) -> None:
        """include_tasks=False drops the per-task round-trips entirely."""
        base = self._tester()
        with patch.object(base, "_status_update") as upd, patch("base_test.time.sleep"):
            result = base._request_status_snapshot(include_tasks=False)
        assert upd.call_count == len(STATISTICS_ITEMS)
        assert result["tasks"] == {}
        # Completeness must not be judged against tasks that were never asked for.
        assert result["complete"] is True
        assert result["received"]["tasks"] == 0

    def test_no_trailing_sleep_after_last_request(self) -> None:
        """The gap is only needed between requests, not after the final one."""
        base = self._tester()
        with (
            patch.object(base, "_status_update"),
            patch("base_test.time.sleep") as sleep_mock,
        ):
            base._request_status_snapshot(include_tasks=False)
        pacing_sleeps = [
            c
            for c in sleep_mock.call_args_list
            if c.args == (STATUS_REQUEST_SPACING_S,)
        ]
        assert len(pacing_sleeps) == len(STATISTICS_ITEMS) - 1


def test_echo_latency_uses_read_thread_arrival_time(base_test: BaseTest) -> None:
    """Latency ends when the frame was read, not when the handler runs."""
    base_test.latency_msg_sent[1] = 10.0
    token = frame_received_at.set(10.5)
    try:
        base_test.handle_message(
            SerialCommand.ECHO_COMMAND.value, bytes([0x00, 0x34, 0x03, 0x00, 0x01])
        )
    finally:
        frame_received_at.reset(token)
    assert base_test.latency_msg_received[1] == pytest.approx(0.5)
