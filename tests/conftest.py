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

"""Configuration for pytest."""

import importlib.util
import os
import sys
from pathlib import Path

# Ensure headless matplotlib backend for CI/mutation runs
os.environ.setdefault("MPLBACKEND", "Agg")
# Ensure Rich tables render with enough width to show all columns in tests
os.environ.setdefault("COLUMNS", "200")
import logging

logger = logging.getLogger(__name__)

try:  # Best effort: force Agg before any pyplot import
    import matplotlib as mpl

    mpl.use("Agg", force=True)  # type: ignore[call-arg]
except (ImportError, AttributeError):  # fmt: skip
    # If matplotlib isn't installed or already configured, log the exception
    logger.exception("Could not configure matplotlib backend.")


# Dependencies come before their importers: a module loaded later would leave
# earlier ones bound to a second, stale copy of it.
MUTATED_MODULE_PATHS = (
    "src/checksum.py",
    "src/logger_config.py",
    "src/serial_interface.py",
    "src/base_test.py",
    "src/latency_test.py",
    "src/baud_rate_test.py",
    "src/command_mode.py",
    "src/regression_test.py",
    "src/status_mode.py",
    "src/stress_config.py",
    "src/stress_evaluator.py",
    "src/stress_reporter.py",
    "src/stress_test.py",
    "src/visualize_results.py",
    "src/application_manager.py",
    "src/main.py",
)


def _load_mutated_modules(mutants_root: Path) -> None:
    for rel_path in MUTATED_MODULE_PATHS:
        module_name = Path(rel_path).stem
        module_path = mutants_root / rel_path
        if not module_path.exists():
            continue
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)


# Normal test imports are handled by pytest.ini (pythonpath = src).
# In mutmut's subprocess (cwd=mutants), preload the mutated source files so that
# coverage is measured against mutants/src/ during BOTH the initial coverage-gathering
# pass and individual mutant test runs. MUTANT_UNDER_TEST is only set during the
# latter, so we must NOT gate on it — the condition must be cwd == 'mutants' only.
if Path.cwd().name == "mutants":
    root_src = Path.cwd().parent / "src"
    if root_src.exists():
        sys.path.insert(0, str(root_src))
    _load_mutated_modules(Path.cwd())
