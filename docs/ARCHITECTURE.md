# SignalBridge Test Suite — Architecture Reference

> **Purpose:** This document is the authoritative guide for Claude Code when implementing new features or modifying existing code. All changes must conform to the patterns described here.

---

## 1. Layer Overview

```
┌─────────────────────────────────────────────────────┐
│            main.py  ·  runner_cli.py                 │  Entry points
│       (interactive menu)  (non-interactive CLI)     │
├─────────────────────────────────────────────────────┤
│               ApplicationManager                    │  Orchestration
│   (Mode enum, ModuleConfig, menu, message routing)  │
├──────────┬──────────────────────────┬───────────────┤
│ BaseTest │   Module layer           │ VisualizeRes. │  Test modes
│ (abstract│  LatencyTest             │ (no serial)   │
│  base)   │  BaudRateTest            │               │
│          │  StatusMode              │               │
│          │  RegressionTest          │               │
│          │  CommandMode             │               │
│          │  StressTest              │               │
│          │  KeypadAdcMonitor        │               │
│          │  (+ stress_config,       │               │
│          │   stress_evaluator,      │               │
│          │   stress_reporter,       │               │
│          │   fault_frames)          │               │
├──────────┴──────────────────────────┴───────────────┤
│               SerialInterface                        │  Transport
│  (COBS encode/decode, threads, flow control)        │
├─────────────────────────────────────────────────────┤
│  checksum · const · result_format · ui_console ·    │  Utilities
│  logger_config                                      │
└─────────────────────────────────────────────────────┘
```

---

## 2. Module Registration — The Only Way to Add a Test Mode

New test modes are registered **exclusively** through the `module_configs` list in `ApplicationManager.__init__`. Do not add ad-hoc attributes or call module code directly from `run()`.

### `ModuleConfig` dataclass fields

| Field | Type | Description |
|---|---|---|
| `key` | `str` | Menu key the user presses (sequential integer string) |
| `mode` | `Mode` | Unique `Mode` enum value |
| `description` | `str` | Text shown in the menu |
| `builder` | `Callable[[], Any]` | Factory called after serial connects; returns the module instance |
| `runner` | `Callable[[Any], None]` | Called when the user selects the mode; receives the module instance |
| `handler` | `Callable[[Any, int, bytes, bytes], None] \| None` | Called for every incoming message while this mode is active; `None` if the module never reads from the device |
| `requires_serial` | `bool` | `True` → built after serial connects, torn down on disconnect; `False` → built at startup, always available (e.g. `VisualizeResults`) |

### Example — adding a new mode

```python
# 1. Add a new value to the Mode enum
class Mode(Enum):
    ...
    MY_NEW_MODE = 7  # next integer after the current max


# 2. Append a ModuleConfig entry (in __init__, after the existing entries)
(
    ModuleConfig(
        key="7",
        mode=Mode.MY_NEW_MODE,
        description="My new test",
        builder=lambda: MyNewMode(self.serial_interface),
        runner=lambda module: module.execute_test(),
        handler=lambda module, command, data, _unused: module.handle_message(
            command, data
        ),
        requires_serial=True,
    ),
)
```

`ApplicationManager` automatically:
- Inserts the menu item
- Routes messages to the handler while the mode is active
- Builds/tears down the module on serial connect/disconnect

---

## 3. Message Routing

```
SerialInterface._process_complete_message()
  │  COBS decode → extract command byte (data[1] & 0x1F)
  └─► ApplicationManager.handle_message(command, decoded_data, byte_string)
        │  look up self.modules[self.mode]
        └─► ModuleConfig.handler(module, command, decoded_data, byte_string)
              └─► module.handle_message(command, decoded_data)
```

**Rules:**
- Only the **active mode's** handler receives messages; no broadcasting.
- `ApplicationManager.handle_message` is the single entry point registered with `SerialInterface.set_message_handler()`.
- `handler` lambdas in `ModuleConfig` must match the signature `(module, command: int, decoded_data: bytes, byte_string: bytes) -> None`. Use `_unused` for parameters the module does not need.

---

## 4. Base Class — Mandatory for Serial Test Modes

Every test mode that communicates with the device **must** extend `BaseTest` (`src/base_test.py`).

### What `BaseTest` provides

| Provided | Detail |
|---|---|
| `_run_id` | 8-character hex string (`uuid4().hex[:8]`) uniquely identifying this test instance; used in result filenames |
| `publish(counter, length)` | Build and send an echo message; record send timestamp |
| `handle_message(command, decoded_data)` | Dispatch on command ID: ECHO → latency, STATISTICS → `_statistics_values`, TASK_STATUS → `_task_values` |
| `_calculate_test_results(...)` | Aggregate latency stats (avg/min/max/P95 via numpy) |
| `_write_output_to_file(path, data)` | Serialize results list to JSON |
| `_request_status_snapshot(timeout_s)` | Poll all 23 statistics + 10 task items; return `{statistics, tasks, received, complete}` |
| `_calculate_status_delta(before, after)` | Compute counter deltas between two snapshots |
| `_get_user_input(prompt, default_value)` | Prompt with default, auto-cast to `type(default_value)`; `bool` defaults are parsed by word and an unconvertible entry falls back to the default |
| `_status_lock` | `threading.Lock` — always acquire before reading/writing `_statistics_values` or `_task_values` |
| `_latency_lock` | `threading.Lock` — guards `latency_msg_sent` / `latency_msg_received` |
| `_latency_snapshot()` | Returns `(latencies, sent_count, received_count)` copied under `_latency_lock` |
| `_reset_latency()` | Clears both latency dicts under `_latency_lock` |

### Thread-safety rule

`handle_message` is called from the **processing thread**. Every write to `_statistics_values` or `_task_values` must be done inside `with self._status_lock:`. Reads of those dicts in the main thread must also be inside the lock.

The same rule applies to the latency dictionaries under `_latency_lock`.
Test modes must **not** read `latency_msg_sent` / `latency_msg_received`
directly — iterating them while a late echo arrives raises
`RuntimeError: dictionary changed size during iteration`. Use
`_latency_snapshot()` to read and `_reset_latency()` to clear.

`SerialStatistics` owns its own lock. Its counters are written by the read
thread (`bytes_received`) and the processing thread (`commands_received`)
while the main thread — and, under the headless runner, the heartbeat thread
— reads them. Mutate only through its `record_*` methods and read only via
`snapshot()`; never iterate the live `commands_sent` / `commands_received`
dictionaries.

`SerialInterface.write()` and `write_raw()` share `_write_lock`, so concurrent
producers (echo publisher, status pollers, raw fault injection) cannot
interleave bytes mid-frame.

### Status snapshot cost

`_request_status_snapshot()` paces one request per item, so its floor is set by
the number of items, not by how fast the device answers. Pass
`include_tasks=False` when only `status_delta` is consumed — it skips the
per-task round-trips entirely. Scenarios that snapshot in a loop should carry
each "after" snapshot over as the next iteration's "before" rather than polling
twice per step; `_run_fault_injection` is the reference for both.

### Flow control

The host does not use RTS for backpressure. `SerialInterface.open()` disables
OS-managed RTS/CTS and asserts both DTR and RTS; firmware requires both lines
asserted and treats a change to either as a new USB session. Do not toggle these
lines during a session: a transition clears RX, drops queued inbound frames,
discards the partial TX packet, and republishes key/ADC snapshots.

USB bulk transfers provide transport-level backpressure. The host also uses a
bounded frame queue; if its consumer falls behind until the queue is full,
incoming frames are dropped and counted in `dropped_frames`.

### Logging setup

`setup_logging()` configures the process once and ignores later calls. Eight
modules invoke it at import time, and each real run re-reads the ini file,
re-opens the handlers, and restarts the `QueueListener` thread. Pass
`force=True` only for a deliberate reconfiguration.

---

## 5. Threading Model

```
Main thread          Processing thread       Read thread
─────────────────    ──────────────────      ────────────────
User I/O             message_queue.get()     ser.read()
test execution       COBS decode             buffer management
menu loop            command dispatch        bounded queue backpressure
                     calls message_handler   enqueues COBS frames
```

- The read thread timestamps each frame as it arrives and queues `(received_at, frame)`. While the handler runs, that value is available as `serial_interface.frame_received_at`; latency measurements must use it, not the time the handler happens to run.
- Do not log per frame at `INFO` or above on the publish/receive path: the logging cost shows up in the measured latency. Use `logger.debug`. To see per-frame traffic, point `LOG_CFG` at a config that sets the `serial_interface` and root loggers to `DEBUG`.
- All threads are **daemon threads** (`daemon=True`) and use a shared `stop_event` (`threading.Event`) for cooperative shutdown.
- Python threads cannot be restarted; `set_baudrate()` creates new `Thread` objects after calling `close()`.
- Do not call blocking I/O in the processing thread. Do not call `serial.write()` from the read thread.

---

## 6. Serial Protocol

### Wire format

```
[COBS_ENCODED( payload + XOR_CHECKSUM )][0x00]
```

### Payload structure (before encoding)

```
Byte 0    Byte 1            Byte 2    Byte 3+    Last byte
─────────────────────────────────────────────────────────
ID high   ID low | CMD(5b)  length    data…      XOR checksum
```

- **Command extraction:** `data[1] & 0x1F` (5-bit command ID).
- **Checksum:** XOR of all payload bytes, computed by `checksum.calculate_checksum(data)` and appended automatically by `SerialInterface.write()`.
- **COBS framing:** encoding and decoding are handled entirely inside `SerialInterface`; modules never deal with raw COBS.

### Known command IDs (`SerialCommand` enum)

| Name | Value | Direction | Description |
|---|---|---|---|
| `ECHO_COMMAND` | 20 | TX/RX | Roundtrip echo |
| `KEY_COMMAND` | 4 | RX | Keypad event |
| `ANALOG_COMMAND` | 3 | RX | ADC reading |
| `STATISTICS_STATUS_COMMAND` | 23 | TX/RX | Error, byte, and diagnostic counters (23 items) |
| `TASK_STATUS_COMMAND` | 24 | TX/RX | FreeRTOS task metrics (10 items) |

Add new commands to the `SerialCommand` enum only; do not hard-code integer literals.

### Header constants (defined in `base_test.py`)

| Constant | Value | Purpose |
|---|---|---|
| `HEADER_BYTES` | `0x00 0x34` | Echo message header |
| `STATISTICS_HEADER_BYTES` | `0x00 0x37` | Statistics request header |
| `TASK_HEADER_BYTES` | `0x00 0x38` | Task status request header |

---

## 7. Output Format — JSON Test Results

All test modes that produce results write JSON to `test_results/YYYYMMDD-HHMMSS-<run_id>-<test_type>.json`. The filename is built by `make_result_filename()` in `result_format.py`, and `<run_id>` is an 8-character hex string generated once per `BaseTest` instance. Each latency/baud-sweep file contains a JSON array where each element represents one test iteration; stress files contain a single run-result object.

### Minimum required fields per iteration

```json
{
  "test": 0,
  "waiting_time": 3.0,
  "samples": 255,
  "latency_avg": 0.001234,
  "latency_min": 0.000800,
  "latency_max": 0.003200,
  "latency_p95": 0.002100,
  "jitter": false,
  "bitrate": 18360.0,
  "dropped_messages": 0
}
```

Additional fields (e.g. `baudrate`, `status_delta`, `results` list of individual latencies, `outstanding_messages`) are appended by specific test modes. `VisualizeResults` reads these optional fields with `.get()` guards, so new fields are backward-compatible as long as they are additive.

---

## 8. Buffering and Backpressure

| Constant | Value | Meaning |
|---|---|---|
| `MAX_QUEUE_SIZE` | 10,000 frames | Bound on queued inbound messages; extra frames are dropped and counted |

USB bulk transfers provide transport backpressure; the host never toggles RTS
for queue pressure. DTR and RTS remain asserted for the USB session because
firmware treats a line-state change as a new session. Queue saturation is
accounted for by the host-side `dropped_frames` counter.

---

## 9. Code Conventions

> This section is the **single source of truth** for code conventions. `README.md`
> and `CLAUDE.md` keep only short summaries that link back here.

### Python version and tooling

- Target: **Python 3.13**. Use `from __future__ import annotations` at the top of every module to enable PEP 563 postponed evaluation of annotations.
- Linter/formatter: **ruff** with `select = ["ALL"]`. Run `ruff check src/ && ruff format src/` before committing. Resolve all warnings; do not suppress rules without a comment explaining why.
- Pre-commit hooks run ruff, pytest, and mutmut automatically.

### Type annotations

- Every function parameter and return type must be annotated.
- `TYPE_CHECKING` guard for imports used only in annotations:

```python
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
```

### Logging

- Obtain a module-level logger: `logger = logging.getLogger(__name__)`.
- Do not use `print()` for diagnostic output; use `logger.info/debug/warning/error`.
- Use `logger.exception()` inside `except` blocks to attach the traceback automatically.

### Constants

- Application-wide tuneable values (port, baud rate, timeout, results folder) live in `const.py` only.
- Protocol constants (header bytes, status item counts, default test parameters) live in `base_test.py`.
- Buffer constants live as class attributes in `SerialInterface`.

### Threading

- Use `threading.Lock` for shared mutable state; prefer `with lock:` over `lock.acquire()/release()`.
- Use `threading.Event` for stop signals.
- Name daemon threads explicitly for easier debugging.

---

## 10. Testing Requirements

Every new module or function must have a corresponding test file `tests/test_<module_name>.py`.

### Mandatory patterns

```python
# Hardware mocking — never open a real serial port in tests
from unittest.mock import MagicMock, patch


@pytest.fixture
def serial_interface():
    mock = MagicMock(spec=SerialInterface)
    mock.is_open.return_value = True
    return mock
```

- Mock `SerialInterface` for all tests that exercise test-mode classes.
- Use `unittest.mock.patch` for `time.perf_counter`, `time.sleep`, and file I/O where determinism matters.
- Use `tests/conftest.py` for shared fixtures (matplotlib Agg backend is already forced there).
- Tests must pass under `pytest` with coverage (configured via `pytest.ini`).

### Mutation testing targets

`mutmut` mutates every file under `src/` (`setup.cfg [mutmut] paths_to_mutate = src/`). New modules are therefore picked up automatically; no config change is needed. Because the hook is expensive it is declared as a manual pre-commit stage and must be invoked explicitly with `uv run mutmut run` or `pre-commit run mutmut --hook-stage manual`.

---

## 11. Dependency Graph (import direction)

```
main.py            (interactive entry point)
runner_cli.py      (non-interactive entry point — CI / external orchestration)
└── application_manager.py
    ├── serial_interface.py ──► checksum.py
    │                       ──► logger_config.py
    ├── base_test.py ────────► serial_interface.py, result_format.py,
    │                          ui_console.py
    ├── latency_test.py ─────► base_test.py
    ├── baud_rate_test.py ───► base_test.py, latency_test.py
    ├── status_mode.py ──────► base_test.py, serial_interface.py
    ├── command_mode.py ─────► serial_interface.py
    ├── regression_test.py ──► serial_interface.py
    ├── keypad_adc_monitor.py ► serial_interface.py
    ├── stress_test.py ──────► base_test.py, stress_config.py,
    │                          stress_evaluator.py, stress_reporter.py,
    │                          fault_frames.py
    ├── stress_evaluator.py ─► stress_config.py
    ├── stress_reporter.py ──► stress_config.py, result_format.py
    ├── fault_frames.py (leaf — used by stress_test.py)
    ├── result_format.py (leaf — used by base_test.py, visualize_results.py)
    └── visualize_results.py (no serial dependency)
```

**Rules:**
- `serial_interface.py` must not import from any test-mode module.
- `base_test.py` must not import from any concrete test-mode module.
- `const.py` must not import from any other project module.
- Circular imports are forbidden; use `TYPE_CHECKING` guards when an annotation-only import would create a cycle.

---

## 12. Connection Lifecycle

```
ApplicationManager.initialize()
  │
  ├─ Build requires_serial=False modules (e.g. VisualizeResults)
  ├─ connect_serial()
  │    ├─ SerialInterface.open()
  │    ├─ set_message_handler(self.handle_message)
  │    ├─ start_reading()          # spawns read + processing threads
  │    └─ Build requires_serial=True modules
  └─ Start monitor thread (polls every 0.5 s)

On disconnect (user action or cable pull):
  disconnect_serial()
    ├─ SerialInterface.close()    # sets stop_event, joins threads
    ├─ Pop serial-dependent modules from self.modules
    └─ Set mode = Mode.IDLE
```

Modules must not cache a reference to `SerialInterface.ser` directly; they receive the `SerialInterface` instance and call its public API.

---

## 13. Checklist for New Features

Before submitting a new test mode or protocol extension:

- [ ] New `Mode` value added to the `Mode` enum.
- [ ] `ModuleConfig` entry appended to `module_configs` in `ApplicationManager.__init__`.
- [ ] Module class extends `BaseTest` if it communicates with the device.
- [ ] Module class exposes a runner entry point — default `execute_test(self) -> None`. A specialised verb is acceptable when it reads more naturally (existing examples: `execute_baud_test`, `execute_command_mode`, `execute_monitor`, `execute_visualization`). Whichever verb you pick must match the lambda in the module's `ModuleConfig`.
- [ ] Module class has `handle_message(self, command: int, decoded_data: bytes) -> None` if it receives messages.
- [ ] All shared state mutations inside `with self._status_lock:`.
- [ ] New serial commands added to `SerialCommand` enum (integer literals forbidden in handler logic).
- [ ] Results written via `_write_output_to_file()` to `test_results/`.
- [ ] Test file `tests/test_<module>.py` created with mocked `SerialInterface`.
- [ ] `ruff check src/ && ruff format src/` passes cleanly.
- [ ] `pytest` passes with no regressions.
