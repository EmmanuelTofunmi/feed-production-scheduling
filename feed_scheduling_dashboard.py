"""Tkinter decision-support interface for the feed scheduling study.

The interface keeps the fictional example values as defaults, permits controlled
scenario changes, runs the existing CP-SAT and discrete-event simulation
functions, presents a compact dashboard, and exports detailed results.

Workforce sensitivity is deliberately separated from the ordinary run because
it solves many schedules and can require several minutes on a modest computer.
No production-history database is maintained; exported workbooks are the
persistent record of a run.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import csv
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

import feed_scheduling_cp_des_model as model
from confidence_intervals import mean_ci, wilson_ci
from weekly_schedule_model import choose_weekly_schedule, solve_weekly_with_carryover
from weekly_schedule_validation import validate_week
from weekly_overtime_policy import WeeklyTrial


PRODUCTS = tuple(model.PRODUCTS)
DAYS = tuple(model.DAY_NAMES)
_CAPACITY_RESULT_CACHE: dict[tuple[str, bool], dict] = {}


def _data_directory():
    """Keep packaged-app user data in a writable per-user location."""
    if getattr(sys, 'frozen', False):
        directory = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'FeedSchedulingPrototype'
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    return Path(__file__).resolve().parent


def _run_cache_path():
    return _data_directory() / 'saved_run_cache.json'


def _run_cache_identity(kind, payload):
    """Exact settings, solver and model fingerprint for reproducible reuse."""
    import ortools
    import simpy
    digest = hashlib.sha256(json.dumps([kind, payload], sort_keys=True).encode('utf-8'))
    base = Path(__file__).resolve().parent
    for filename in ('feed_scheduling_dashboard.py', 'feed_scheduling_cp_des_model.py',
                     'weekly_schedule_model.py', 'weekly_schedule_validation.py',
                     'weekly_overtime_policy.py', 'confidence_intervals.py'):
        digest.update((base / filename).read_bytes())
    digest.update(ortools.__version__.encode('ascii'))
    digest.update(simpy.__version__.encode('ascii'))
    digest.update(repr(sys.version_info[:3]).encode('ascii'))
    digest.update(b'saved-run-v1')
    return digest.hexdigest()


def _read_run_cache():
    try:
        value = json.loads(_run_cache_path().read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_run_cache(key, value):
    path = _run_cache_path()
    cache = _read_run_cache()
    cache[key] = value
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='saved_run_', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(cache, handle, indent=2)
        temporary.replace(path)
    except OSError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class ProductDefinition:
    """A configurable feed product using the common batch-processing route."""

    name: str
    batches: int
    grind_minutes: int
    mix_minutes: int
    grinders: str
    mixers: str
    weekday_percentages: tuple[float, float, float, float, float] | None = None
    dedicated_grinders: str = ""
    dedicated_mixers: str = ""


DEFAULT_PRODUCT_DEFINITIONS = (
    ProductDefinition("Starter", 5, 32, 38, "1", "1,2", None, "1", "1,2"),
    ProductDefinition("Grower", 10, 28, 33, "2,3,4,5,6", "3,4,5,6,7,8,9,10,11"),
    ProductDefinition("Layer", 15, 28, 38, "2,3,4,5,6", "3,4,5,6,7,8,9,10,11"),
    ProductDefinition("Breeder", 10, 28, 38, "2,3,4,5,6", "3,4,5,6,7,8,9,10,11"),
)


@dataclass
class DashboardInputs:
    product_definitions: tuple[ProductDefinition, ...] = field(default_factory=lambda: DEFAULT_PRODUCT_DEFINITIONS)
    starter_batches: int = 5
    grower_batches: int = 10
    layer_batches: int = 15
    breeder_batches: int = 10
    workers: int = 12
    grinder_count: int = 6
    mixer_count: int = 11
    shift_minutes: int = 480
    shift_start_time: str = "9:00 AM"
    shift_end_time: str = "5:00 PM"
    preparation_minutes: int = 30
    overtime_limit_minutes: int = 0
    loading_minutes: int = 12
    transfer_minutes: int = 8
    bagging_minutes: int = 20
    cleaning_minutes: int = 8
    loading_workers: int = 2
    transfer_workers: int = 2
    bagging_workers: int = 3
    standard_grinding_limit: int = 2
    standard_mixing_limit: int = 4
    upgraded_grinding_limit: int = 3
    upgraded_mixing_limit: int = 6
    use_upgraded_capacity: bool = False
    starter_grind_minutes: int = 32
    starter_mix_minutes: int = 38
    grower_grind_minutes: int = 28
    grower_mix_minutes: int = 33
    layer_grind_minutes: int = 28
    layer_mix_minutes: int = 38
    breeder_grind_minutes: int = 28
    breeder_mix_minutes: int = 38
    use_material_delay: bool = False
    use_worker_fatigue: bool = False
    use_bearing_failure: bool = True
    failure_input_mode: str = "expected_stoppages"
    disruption_probability: float = 0.05
    expected_stoppages: float = 1.0
    affected_operations: int = 20
    repair_minutes: int = 90
    material_delay_probability: float = 0.20
    material_delay_min_minutes: int = 5
    material_delay_max_minutes: int = 15
    mix_material_delay_probability: float = 0.20
    mix_material_delay_min_minutes: int = 5
    mix_material_delay_max_minutes: int = 15
    fatigue_start_minutes: int = 300
    fatigue_slowdown_percent: float = 15.0
    simulation_replications: int = 50
    confidence_level: int = 95
    solver_time_limit_seconds: float = 30.0
    time_format: str = "12-hour"
    cleanout_rules: dict[str, int] = field(default_factory=lambda: {
        "Layer|Breeder": 8,
        "Grower|Breeder": 8,
    })
    starter_grinders: str = "1"
    grower_grinders: str = "2,3,4,5,6"
    layer_grinders: str = "2,3,4,5,6"
    breeder_grinders: str = "2,3,4,5,6"
    starter_mixers: str = "1,2"
    grower_mixers: str = "3,4,5,6,7,8,9,10,11"
    layer_mixers: str = "3,4,5,6,7,8,9,10,11"
    breeder_mixers: str = "3,4,5,6,7,8,9,10,11"

    def mix(self) -> dict[str, int]:
        return {product.name: product.batches for product in self.product_definitions}

    def _parse_clock_time(self, value: str, label: str) -> int:
        """Convert the selected user-facing clock format to minutes after midnight."""
        value = value.strip()
        if self.time_format == "12-hour":
            match = re.fullmatch(r"(0?[1-9]|1[0-2]):([0-5]\d)\s*([AaPp])\.?[Mm]\.?", value)
            if match:
                hour, minute, suffix = int(match.group(1)), int(match.group(2)), match.group(3).lower()
                return (hour % 12 + (12 if suffix == "p" else 0)) * 60 + minute
            raise ValueError(f"{label} must use 12-hour format, for example 9:00 AM.")
        match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value)
        if not match:
            raise ValueError(f"{label} must use 24-hour HH:MM format, for example 09:00 or 06:30.")
        return int(match.group(1)) * 60 + int(match.group(2))

    def shift_start_minutes(self) -> int:
        return self._parse_clock_time(self.shift_start_time, "Shift start time")

    def shift_end_minutes(self) -> int:
        return self._parse_clock_time(self.shift_end_time, "Shift end time")

    def shift_duration_minutes(self) -> int:
        duration = self.shift_end_minutes() - self.shift_start_minutes()
        if duration <= 0:
            raise ValueError("Shift end time must be later than shift start time on the same day.")
        return duration

    @property
    def product_names(self) -> tuple[str, ...]:
        return tuple(product.name for product in self.product_definitions)

    def custom_weekday_proportions(self) -> dict[str, dict[str, float]]:
        return {
            product.name: {
                day: percentage / 100
                for day, percentage in zip(DAYS, product.weekday_percentages)
            }
            for product in self.product_definitions
            if product.weekday_percentages is not None
        }

    def cleanout_transitions(self) -> dict[tuple[str, str], int]:
        transitions = {}
        for key, minutes in self.cleanout_rules.items():
            if "|" not in key or minutes <= 0:
                continue
            source, target = (part.strip() for part in key.split("|", 1))
            if source in self.product_names and target in self.product_names and source != target:
                transitions[(source, target)] = minutes
        return transitions

    def disruptions(self) -> tuple[str, ...]:
        selected = []
        if self.use_material_delay:
            selected.append("material_delay")
        if self.use_worker_fatigue:
            selected.append("worker_fatigue")
        if self.use_bearing_failure:
            selected.append("bearing_failure")
        return tuple(selected)

    def failure_probability(self, actual_opportunities: int | None = None) -> float:
        if not self.use_bearing_failure:
            return 0.0
        if self.failure_input_mode == "expected_stoppages":
            denominator = actual_opportunities or self.affected_operations
            return min(1.0, self.expected_stoppages / max(1, denominator))
        if self.failure_input_mode == "one_every_n_operations":
            return 1.0 / self.affected_operations
        scenario_values = {"low_scenario": 0.01, "moderate_scenario": 0.05, "severe_scenario": 0.15}
        return scenario_values.get(self.failure_input_mode, self.disruption_probability)

    @staticmethod
    def parse_machine_list(value: str, maximum: int, label: str) -> tuple[int, ...]:
        try:
            machines = tuple(sorted({int(item.strip()) for item in value.split(",") if item.strip()}))
        except ValueError as exc:
            raise ValueError(f"{label} must be a comma-separated list of machine numbers.") from exc
        if not machines or any(machine < 1 or machine > maximum for machine in machines):
            raise ValueError(f"{label} must contain machine numbers from 1 to {maximum}.")
        return machines

    def grinder_eligibility(self) -> dict[str, tuple[int, ...]]:
        return self._machine_eligibility("dedicated_grinders", self.grinder_count, "grinders")

    def mixer_eligibility(self) -> dict[str, tuple[int, ...]]:
        return self._machine_eligibility("dedicated_mixers", self.mixer_count, "mixers")

    def _machine_eligibility(self, dedicated_attribute, maximum, label):
        """Dedicated products use their reserved machines; others use the shared pool."""
        shared_pool = set(range(1, maximum + 1))
        owners = {}
        for product in self.product_definitions:
            raw = getattr(product, dedicated_attribute)
            if not raw.strip():
                continue
            for machine in self.parse_machine_list(raw, maximum, f"{product.name} dedicated {label}"):
                if machine in owners and owners[machine] != product.name:
                    raise ValueError(f"{label.title()} {machine} is dedicated to more than one product.")
                owners[machine] = product.name
        adjusted = {}
        for product in self.product_definitions:
            dedicated = {machine for machine, owner in owners.items() if owner == product.name}
            allowed = dedicated or (shared_pool - set(owners))
            if not allowed:
                raise ValueError(f"{product.name} has no eligible {label} after dedicated-machine rules are applied.")
            adjusted[product.name] = tuple(sorted(allowed))
        return adjusted

    def validate(self) -> None:
        integer_positive = {
            "workers": self.workers,
            "grinder_count": self.grinder_count,
            "mixer_count": self.mixer_count,
            "shift_minutes": self.shift_minutes,
            "loading_minutes": self.loading_minutes,
            "transfer_minutes": self.transfer_minutes,
            "bagging_minutes": self.bagging_minutes,
            "simulation_replications": self.simulation_replications,
            "solver_time_limit_seconds": self.solver_time_limit_seconds,
            "standard_grinding_limit": self.standard_grinding_limit,
            "standard_mixing_limit": self.standard_mixing_limit,
            "upgraded_grinding_limit": self.upgraded_grinding_limit,
            "upgraded_mixing_limit": self.upgraded_mixing_limit,
            "loading_workers": self.loading_workers,
            "transfer_workers": self.transfer_workers,
            "bagging_workers": self.bagging_workers,
        }
        if not self.product_definitions:
            raise ValueError("Add at least one product before running the model.")
        if self.confidence_level not in (90, 95, 99):
            raise ValueError("Confidence level must be 90, 95 or 99 percent.")
        duration = self.shift_duration_minutes()
        names = [product.name.strip() for product in self.product_definitions]
        if any(not name for name in names) or len({name.casefold() for name in names}) != len(names):
            raise ValueError("Every product needs a unique name.")
        if any("|" in name for name in names):
            raise ValueError("Product names cannot contain the | character.")
        for product in self.product_definitions:
            if product.batches < 0:
                raise ValueError(f"{product.name}: batch quantity cannot be negative.")
            integer_positive[f"{product.name} grinding time"] = product.grind_minutes
            integer_positive[f"{product.name} mixing time"] = product.mix_minutes
            if product.weekday_percentages is not None:
                if len(product.weekday_percentages) != len(DAYS) or any(value < 0 for value in product.weekday_percentages):
                    raise ValueError(f"{product.name}: weekday percentages must be non-negative values for Monday to Friday.")
                if not math.isclose(sum(product.weekday_percentages), 100.0, abs_tol=0.01):
                    raise ValueError(f"{product.name}: weekday percentages must add up to 100%.")
        for name, value in integer_positive.items():
            if value <= 0:
                raise ValueError(f"{name.replace('_', ' ').title()} must be greater than zero.")
        if sum(self.mix().values()) <= 0:
            raise ValueError("At least one product batch is required.")
        if not 0 <= self.disruption_probability <= 1:
            raise ValueError("Disruption probability must be between 0 and 1.")
        if not 0 <= self.material_delay_probability <= 1:
            raise ValueError("Material-delay probability must be between 0 and 1.")
        if not 0 <= self.mix_material_delay_probability <= 1:
            raise ValueError("Mixing-material delay probability must be between 0 and 1.")
        if self.material_delay_min_minutes > self.material_delay_max_minutes:
            raise ValueError("The minimum material delay cannot exceed the maximum.")
        if self.mix_material_delay_min_minutes > self.mix_material_delay_max_minutes:
            raise ValueError("The minimum mixing-material delay cannot exceed the maximum.")
        if self.preparation_minutes < 0 or self.preparation_minutes >= duration:
            raise ValueError("Preparation time must be non-negative and shorter than the shift.")
        if type(self.overtime_limit_minutes) is not int or self.overtime_limit_minutes < 0:
            raise ValueError("The daily overtime allowance must be a non-negative whole number of minutes.")
        if self.shift_end_minutes() + self.overtime_limit_minutes > 1440:
            raise ValueError("The extended shift cannot pass midnight.")
        if self.cleaning_minutes < 0:
            raise ValueError("Cleaning time cannot be negative.")
        if self.material_delay_min_minutes < 0 or self.material_delay_max_minutes < 0:
            raise ValueError("Material-delay times cannot be negative.")
        if self.mix_material_delay_min_minutes < 0 or self.mix_material_delay_max_minutes < 0:
            raise ValueError("Mixing-material delay times cannot be negative.")
        if self.fatigue_start_minutes < 0 or self.fatigue_slowdown_percent < 0:
            raise ValueError("Fatigue settings cannot be negative.")
        if any(value > self.workers for value in (self.loading_workers, self.transfer_workers, self.bagging_workers)):
            raise ValueError("Workers required by an individual operation cannot exceed the workforce available to production.")
        if self.standard_grinding_limit > self.grinder_count or self.upgraded_grinding_limit > self.grinder_count:
            raise ValueError(f"Grinding capacity cannot exceed the {self.grinder_count} available grinders.")
        if self.standard_mixing_limit > self.mixer_count or self.upgraded_mixing_limit > self.mixer_count:
            raise ValueError(f"Mixing capacity cannot exceed the {self.mixer_count} available mixers.")
        if self.failure_input_mode == "one_every_n_operations" and self.affected_operations <= 0:
            raise ValueError("Affected operations must be greater than zero.")
        if self.expected_stoppages < 0:
            raise ValueError("Expected stoppages cannot be negative.")
        if self.failure_input_mode == "expected_stoppages" and self.expected_stoppages > (2 * sum(self.mix().values())):
            raise ValueError("Expected stoppages cannot exceed the number of grinding and mixing opportunities.")
        if self.repair_minutes <= 0:
            raise ValueError("Restoration time must be greater than zero.")
        if any(minutes < 0 for minutes in self.cleanout_rules.values()):
            raise ValueError("Cleanout times cannot be negative.")
        self.grinder_eligibility()
        self.mixer_eligibility()
        for attribute, maximum, label in (("dedicated_grinders", self.grinder_count, "grinders"), ("dedicated_mixers", self.mixer_count, "mixers")):
            claimed = {}
            for product in self.product_definitions:
                raw = getattr(product, attribute)
                if not raw.strip():
                    continue
                dedicated = self.parse_machine_list(raw, maximum, f"{product.name} dedicated {label}")
                for machine in dedicated:
                    if machine in claimed:
                        raise ValueError(f"{label.title()} {machine} is dedicated to both {claimed[machine]} and {product.name}.")
                    claimed[machine] = product.name


@dataclass
class AnalysisResult:
    inputs: DashboardInputs
    solver_status: str
    schedule_status: str
    validation_status: str
    validation_errors: list[str]
    total_batches: int
    planned_overtime_minutes: int
    latest_finish_minutes: int
    daily_makespans: dict[str, int]
    utilization: dict[str, float]
    bottleneck: str
    schedule: list[dict]
    simulation_summary: dict[str, float | int | str] = field(default_factory=dict)
    simulation_replications: list[dict] = field(default_factory=list)
    cache_used: bool = False


def apply_inputs(inputs: DashboardInputs) -> None:
    """Apply validated interface values to the study model's global parameters."""
    inputs.validate()
    model.SHIFT_MINS = inputs.shift_duration_minutes()
    model.SHIFT_START_CLOCK_MINS = inputs.shift_start_minutes()
    model.PREPARATION_MINS = inputs.preparation_minutes
    model.STANDARD_WORK_MINS = inputs.shift_minutes - inputs.preparation_minutes
    model.FRIDAY_CUTOFF_MINUTES = (4 * 24 * 60) + inputs.shift_minutes
    model.WORKERS = inputs.workers
    model.GRINDERS = inputs.grinder_count
    model.MIXERS = inputs.mixer_count
    model.LOADING_MINS = inputs.loading_minutes
    model.TRANSFER_DOSING_MINS = inputs.transfer_minutes
    model.BAGGING_MINS = inputs.bagging_minutes
    model.MIXER_CLEANING_MINS = inputs.cleaning_minutes
    model.LOADING_WORKERS = inputs.loading_workers
    model.TRANSFER_WORKERS = inputs.transfer_workers
    model.BAGGING_WORKERS = inputs.bagging_workers
    model.STD_GEN_GRIND = inputs.standard_grinding_limit
    model.STD_GEN_MIX = inputs.standard_mixing_limit
    model.UPG_GEN_GRIND = inputs.upgraded_grinding_limit
    model.UPG_GEN_MIX = inputs.upgraded_mixing_limit
    model.REPAIR_MINS = inputs.repair_minutes
    model.MATERIAL_DELAY_PROBABILITY = inputs.material_delay_probability
    model.MATERIAL_DELAY_MIN_MINS = inputs.material_delay_min_minutes
    model.MATERIAL_DELAY_MAX_MINS = inputs.material_delay_max_minutes
    model.MIX_MATERIAL_DELAY_PROBABILITY = inputs.mix_material_delay_probability
    model.MIX_MATERIAL_DELAY_MIN_MINS = inputs.mix_material_delay_min_minutes
    model.MIX_MATERIAL_DELAY_MAX_MINS = inputs.mix_material_delay_max_minutes
    model.FATIGUE_START_MINS = inputs.fatigue_start_minutes
    model.FATIGUE_MULTIPLIER = 1 + inputs.fatigue_slowdown_percent / 100
    model.SOLVER_TIME_LIMIT = inputs.solver_time_limit_seconds
    model.PRODUCTS = list(inputs.product_names)
    model.CUSTOM_DAY_PROPORTIONS = inputs.custom_weekday_proportions()
    model.CLEANOUT_TRANSITIONS = inputs.cleanout_transitions()
    model.PROCESS_TIMES = {
        product.name: {"grind": product.grind_minutes, "mix": product.mix_minutes}
        for product in inputs.product_definitions
    }
    model.GRINDER_ELIGIBILITY = inputs.grinder_eligibility()
    model.MIXER_ELIGIBILITY = inputs.mixer_eligibility()


def _clock(active_minutes: float, inputs: DashboardInputs) -> str:
    total = inputs.shift_start_minutes() + inputs.preparation_minutes + int(round(active_minutes))
    hour = (total // 60) % 24
    minute = total % 60
    if inputs.time_format == "24-hour":
        return f"{hour:02d}:{minute:02d}"
    suffix = "a.m." if hour < 12 else "p.m."
    return f"{hour % 12 or 12}:{minute:02d} {suffix}"


def _operating_minutes_at(calendar_minute, inputs, overtime_minutes=0):
    """Elapsed open-window minutes, excluding closed nights and weekends."""
    elapsed = 0.0
    day = 0
    while day * 1440 + inputs.preparation_minutes < calendar_minute:
        if day % 7 < 5:
            opening = day * 1440 + inputs.preparation_minutes
            closing = day * 1440 + inputs.shift_minutes + overtime_minutes
            elapsed += max(0.0, min(calendar_minute, closing) - opening)
        day += 1
    return elapsed


def _calendar_at_operating_minutes(minutes, inputs, overtime_minutes=0):
    """Map an operating-time statistic to a point in an open work window."""
    remaining = max(0.0, minutes)
    day = 0
    while True:
        if day % 7 < 5:
            opening = day * 1440 + inputs.preparation_minutes
            duration = inputs.shift_minutes - inputs.preparation_minutes + overtime_minutes
            if remaining <= duration:
                return opening + remaining
            remaining -= duration
        day += 1


_OPERATIONS = (('loading', 'load_start', 'load_end'), ('grinding', 'grind_start', 'grind_end'),
               ('transfer', 'transfer_start', 'transfer_end'), ('mixing', 'mix_start', 'mix_end'),
               ('bagging', 'bag_start', 'bag_end'))


def _operation_window(row, start, end, inputs):
    """Format a release-day-relative operation, including its actual weekday."""
    offset = row['day_index'] * 1440 + inputs.preparation_minutes
    absolute_start, absolute_end = offset + start, offset + end
    actual_day = int(absolute_start // 1440)
    local_start = absolute_start - actual_day * 1440 - inputs.preparation_minutes
    local_end = absolute_end - actual_day * 1440 - inputs.preparation_minutes
    label = '' if actual_day == row['day_index'] else (DAYS[actual_day] + ' ' if actual_day < len(DAYS) else f'day {actual_day + 1} ')
    return f'{label}{_clock(local_start, inputs)}–{_clock(local_end, inputs)}'


def _day_operation_rows(schedule, day_index, inputs):
    """Return the operations actually occurring on one day for Gantt charts."""
    result = []
    for row in schedule:
        offset = row['day_index'] * 1440 + inputs.preparation_minutes
        fragment = {**row, '_operations': {}}
        for name, start, end in _OPERATIONS:
            absolute_start, absolute_end = offset + row[start], offset + row[end]
            if int(absolute_start // 1440) == day_index:
                fragment['_operations'][name] = (absolute_start - day_index * 1440 - inputs.preparation_minutes,
                                                   absolute_end - day_index * 1440 - inputs.preparation_minutes)
        if fragment['_operations']:
            result.append(fragment)
    return sorted(result, key=lambda row: min(start for start, _ in row['_operations'].values()))


def run_analysis(
    inputs: DashboardInputs,
    progress: Callable[[str], None] | None = None,
) -> AnalysisResult:
    progress = progress or (lambda _message: None)
    apply_inputs(inputs)
    cache_key = _run_cache_identity('schedule_and_simulation', asdict(inputs))
    saved = _read_run_cache().get(cache_key)
    if isinstance(saved, dict):
        try:
            result = AnalysisResult(inputs=inputs, **{**saved, 'cache_used': True})
            progress('Using saved schedule and simulation for unchanged setup.')
            return result
        except (TypeError, ValueError):
            pass
    progress("Generating the weekly CP-SAT schedule...")
    decision = choose_weekly_schedule(
        inputs.mix(), upgraded=inputs.use_upgraded_capacity, workers=inputs.workers,
        overtime_limit_minutes=inputs.overtime_limit_minutes,
        time_limit=inputs.solver_time_limit_seconds,
    )
    if decision.schedule is None:
        if decision.status == 'NORMAL_HOURS_INFEASIBLE_NO_OVERTIME':
            raise RuntimeError(
                'The model proved that this workload cannot finish by the Friday cutoff under normal hours. '
                'No overtime was allowed. You can enter an optional Monday–Friday overtime allowance and try again.'
            )
        if decision.status == 'INFEASIBLE_WITH_LIMIT':
            raise RuntimeError(
                f'The model proved that this workload cannot finish by the Friday cutoff under normal hours '
                f'or with the entered allowance of up to {inputs.overtime_limit_minutes} minutes of overtime '
                'per day on Monday–Friday. This does not determine how much additional overtime would be needed.'
            )
        if decision.status == 'OVERTIME_UNRESOLVED':
            normal = ('Normal-hours infeasibility was proved.' if decision.normal_status == 'INFEASIBLE'
                      else 'Normal-hours feasibility remains unresolved.')
            raise RuntimeError(
                f'{normal} The solver did not find a schedule with up to {inputs.overtime_limit_minutes} '
                'minutes of overtime per day within its search limit. This does not prove infeasibility. '
                'You can try a longer solver time limit.'
            )
        if decision.status == 'NORMAL_HOURS_UNRESOLVED' and decision.normal_status == 'UNKNOWN':
            raise RuntimeError(
                'No schedule was found within normal working hours before the solver time limit. '
                'This does not prove infeasibility. You can try a longer solver time limit or allow daily overtime.'
            )
        raise RuntimeError(
            f"Weekly scheduling did not return a schedule: {decision.status} "
            f"(normal-hours solver status: {decision.normal_status}; "
            f"overtime solver status: {decision.overtime_status or 'not run'}). "
            "An unresolved solver result does not prove infeasibility. Try a longer solver time limit."
        )
    errors = validate_week(decision.schedule, inputs.mix(), workers=inputs.workers,
                           upgraded=inputs.use_upgraded_capacity,
                           overtime_minutes=decision.overtime_limit_minutes)
    if errors:
        raise RuntimeError("Weekly schedule verification failed: " + '; '.join(errors))
    keys = ('load_start', 'load_end', 'grind_start', 'grind_end', 'transfer_start',
            'transfer_end', 'mix_start', 'mix_end', 'bag_start', 'bag_end')
    schedule = []
    daily = {day: 0 for day in DAYS}
    for row in decision.schedule:
        day = row['release_day']
        offset = day * 1440 + inputs.preparation_minutes
        converted = {**row, 'day_index': day, **{k: row[k] - offset for k in keys}}
        schedule.append(converted)
        for _, start, end in _OPERATIONS:
            actual_day = int(row[start] // 1440)
            daily[DAYS[actual_day]] = max(daily[DAYS[actual_day]],
                                          row[end] - actual_day * 1440 - inputs.preparation_minutes)
    solver_status = decision.overtime_status or decision.normal_status
    utilization = model.schedule_utilization(
        schedule,
        daily,
        workers=inputs.workers,
        upgraded=inputs.use_upgraded_capacity,
    )
    overtime = sum(max(0, value - model.STANDARD_WORK_MINS) for value in daily.values())
    bottleneck = max(utilization, key=utilization.get)

    replications = []
    failure_opportunities = max(1, len(schedule) * 2)
    probability = inputs.failure_probability(failure_opportunities)
    progress(f"Running {inputs.simulation_replications} simulation replications...")
    for rep in range(inputs.simulation_replications):
        _, completed, incomplete, _, _ = model.run_simulation(
            schedule,
            daily,
            upgraded=inputs.use_upgraded_capacity,
            workers=inputs.workers,
            disruption_type=inputs.disruptions(),
            fail_prob=probability,
            seed=7000 + rep,
            overtime_minutes=decision.overtime_limit_minutes,
        )
        projected_finish, _, _, _, projected_metrics = model.run_simulation(
            schedule,
            daily,
            upgraded=inputs.use_upgraded_capacity,
            workers=inputs.workers,
            disruption_type=inputs.disruptions(),
            fail_prob=probability,
            seed=7000 + rep,
            allow_friday_overtime=True,
            overtime_minutes=decision.overtime_limit_minutes,
        )
        extra = max(0.0, (projected_finish - model.FRIDAY_CUTOFF_MINUTES) / 60)
        working_after_cutoff = max(0.0, (_operating_minutes_at(projected_finish, inputs, decision.overtime_limit_minutes)
            - _operating_minutes_at(model.FRIDAY_CUTOFF_MINUTES, inputs, decision.overtime_limit_minutes)) / 60)
        daily_projected = {
            day: max(projected_metrics.get("operation_completions_by_planned_day",
                                           projected_metrics.get("completion_times_by_planned_finish_day",
                                                                 projected_metrics["completion_times_by_scheduled_day"])).get(day, []) or [
                (day_index * 24 * 60) + inputs.preparation_minutes + daily[day]
            ])
            for day_index, day in enumerate(DAYS)
        }
        replications.append(
            {
                "replication": rep + 1,
                "completed_by_cutoff": completed,
                "incomplete_at_cutoff": incomplete,
                "projected_finish_minutes": round(projected_finish, 3),
                # This is elapsed calendar time, including closed nights/weekends,
                # not hours worked or overtime.
                "elapsed_calendar_hours_after_friday_cutoff": round(extra, 3),
                "operating_hours_to_finish_after_friday_cutoff": round(working_after_cutoff, 3),
                "realised_stoppages": projected_metrics.get("stoppage_count", 0),
                "grinding_material_delays": projected_metrics.get("grinding_material_delay_count", 0),
                "mixing_material_delays": projected_metrics.get("mixing_material_delay_count", 0),
                **{
                    f"{day.lower()}_projected_finish_minutes": round(value, 3)
                    for day, value in daily_projected.items()
                },
            }
        )
        if (rep + 1) % max(1, inputs.simulation_replications // 10) == 0:
            progress(f"Simulation progress: {rep + 1}/{inputs.simulation_replications}")

    finishes = [row["projected_finish_minutes"] for row in replications]
    completed = [row["completed_by_cutoff"] for row in replications]
    elapsed_after_cutoff = [row["elapsed_calendar_hours_after_friday_cutoff"] for row in replications]
    operating_finishes = [_operating_minutes_at(t, inputs, decision.overtime_limit_minutes) for t in finishes]
    mean_finish_interval = mean_ci(operating_finishes, inputs.confidence_level)
    equivalent_mean = _calendar_at_operating_minutes(statistics.mean(operating_finishes), inputs, decision.overtime_limit_minutes)
    equivalent_p95 = _calendar_at_operating_minutes(model.percentile(operating_finishes, 0.95), inputs, decision.overtime_limit_minutes)
    cutoff_event_count = sum(row['incomplete_at_cutoff'] > 0 for row in replications)
    cutoff_interval = wilson_ci(cutoff_event_count, len(replications), inputs.confidence_level)
    daily_finish_samples = {
        day: [row[f"{day.lower()}_projected_finish_minutes"] for row in replications]
        for day in DAYS
    }
    summary = {
        "disruption": "+".join(inputs.disruptions()) or "none",
        "failure_probability_used": round(probability, 5),
        "failure_probability_basis": inputs.failure_input_mode,
        "failure_opportunities": failure_opportunities,
        "expected_stoppages_per_week": round(probability * failure_opportunities, 3),
        "mean_realised_stoppages": round(statistics.mean(
            row["realised_stoppages"] for row in replications
        ), 3),
        "grinding_material_delay_probability": inputs.material_delay_probability if inputs.use_material_delay else 0,
        "mixing_material_delay_probability": inputs.mix_material_delay_probability if inputs.use_material_delay else 0,
        "mean_grinding_material_delays": round(statistics.mean(row['grinding_material_delays'] for row in replications), 3),
        "mean_mixing_material_delays": round(statistics.mean(row['mixing_material_delays'] for row in replications), 3),
        "replications": inputs.simulation_replications,
        "confidence_level_percent": inputs.confidence_level,
        "mean_completed_by_cutoff": round(statistics.mean(completed), 3),
        "mean_projected_finish_minutes": round(equivalent_mean, 3),
        "mean_projected_finish": model.format_sim_time(equivalent_mean, inputs.time_format),
        "mean_finish_ci_lower_calendar_minutes": round(_calendar_at_operating_minutes(mean_finish_interval[0], inputs, decision.overtime_limit_minutes), 3) if mean_finish_interval else None,
        "mean_finish_ci_upper_calendar_minutes": round(_calendar_at_operating_minutes(mean_finish_interval[1], inputs, decision.overtime_limit_minutes), 3) if mean_finish_interval else None,
        "mean_finish_ci_method": "Student-t interval for mean operating-time completion, mapped to working calendar" if mean_finish_interval else "unavailable: fewer than two replications",
        "cutoff_incomplete_runs": cutoff_event_count,
        "cutoff_incomplete_ci_lower_percent": round(cutoff_interval[0] * 100, 3),
        "cutoff_incomplete_ci_upper_percent": round(cutoff_interval[1] * 100, 3),
        "cutoff_incomplete_ci_method": "two-sided Wilson score interval",
        "p95_projected_finish_minutes": round(equivalent_p95, 3),
        "p95_projected_finish": model.format_sim_time(equivalent_p95, inputs.time_format),
        "mean_operating_hours_to_finish_after_friday_all_runs": round(statistics.mean(row['operating_hours_to_finish_after_friday_cutoff'] for row in replications), 3),
        "mean_operating_hours_to_finish_after_friday_if_unfinished": round(statistics.mean([row['operating_hours_to_finish_after_friday_cutoff'] for row in replications if row['incomplete_at_cutoff'] > 0]), 3) if cutoff_event_count else 0.0,
        "operating_policy": ("Monday-Friday, no overtime; unfinished work resumes next working period"
                             if decision.overtime_limit_minutes == 0 else
                             f"Monday-Friday: up to {decision.overtime_limit_minutes} minutes overtime per day; "
                             "Friday normal closing remains a separate service measure"),
        "overtime_allowance_entered_minutes": inputs.overtime_limit_minutes,
        "overtime_allowance_used_minutes": decision.overtime_limit_minutes,
        "weekly_decision": decision.status,
        "probability_extra_time_percent": round(100 * cutoff_event_count / len(replications), 3),
        "mean_elapsed_calendar_hours_after_cutoff_when_required": round(
            statistics.mean([value for value in elapsed_after_cutoff if value > 0]) if any(value > 0 for value in elapsed_after_cutoff) else 0,
            3,
        ),
        **{
            f"{day.lower()}_mean_projected_finish_minutes": round(_calendar_at_operating_minutes(statistics.mean([
                _operating_minutes_at(row[f"{day.lower()}_projected_finish_minutes"], inputs, decision.overtime_limit_minutes) for row in replications
            ]), inputs, decision.overtime_limit_minutes), 3)
            for day in DAYS
        },
        **{
            f"{day.lower()}_p95_projected_finish_minutes": round(_calendar_at_operating_minutes(model.percentile([
                _operating_minutes_at(row[f"{day.lower()}_projected_finish_minutes"], inputs, decision.overtime_limit_minutes) for row in replications
            ], 0.95), inputs, decision.overtime_limit_minutes), 3)
            for day in DAYS
        },
        **{
            f"{day.lower()}_median_observed_finish_minutes": round(
                sorted(daily_finish_samples[day])[len(daily_finish_samples[day]) // 2],
                3,
            )
            for day in DAYS
        },
        **{
            f"{day.lower()}_spillover_probability_percent": round(
                100 * sum(
                    value > ((day_index * 24 * 60) + inputs.preparation_minutes + model.STANDARD_WORK_MINS)
                    for value in daily_finish_samples[day]
                ) / len(daily_finish_samples[day]),
                3,
            )
            for day_index, day in enumerate(DAYS)
        },
        **{
            f"{day.lower()}_spillover_count": sum(
                value > ((day_index * 24 * 60) + inputs.preparation_minutes + model.STANDARD_WORK_MINS)
                for value in daily_finish_samples[day]
            )
            for day_index, day in enumerate(DAYS)
        },
    }
    progress("Dashboard results are ready.")
    result = AnalysisResult(
        inputs=inputs,
        solver_status=solver_status,
        schedule_status=model.schedule_feasibility_label(daily),
        validation_status="PASS" if not errors else "FAIL",
        validation_errors=errors,
        total_batches=sum(inputs.mix().values()),
        planned_overtime_minutes=overtime,
        latest_finish_minutes=max(daily.values()),
        daily_makespans=daily,
        utilization=utilization,
        bottleneck=bottleneck,
        schedule=schedule,
        simulation_summary=summary,
        simulation_replications=replications,
    )
    if result.validation_status == 'PASS':
        saved = asdict(result)
        saved.pop('inputs', None)
        _write_run_cache(cache_key, saved)
    return result


def _workforce_plan_witness(inputs, result, upgraded, workers):
    """Validate an unchanged main-run schedule for this worker level."""
    if result is None:
        return None
    previous = asdict(result.inputs)
    current = asdict(replace(inputs, use_upgraded_capacity=upgraded))
    # A solver time limit changes the search, not whether a validated plan fits.
    previous.pop('solver_time_limit_seconds', None)
    current.pop('solver_time_limit_seconds', None)
    if previous != current:
        return None
    keys = ('load_start', 'load_end', 'grind_start', 'grind_end', 'transfer_start',
            'transfer_end', 'mix_start', 'mix_end', 'bag_start', 'bag_end')
    absolute = []
    for row in result.schedule:
        day = row['day_index']
        offset = day * 1440 + inputs.preparation_minutes
        absolute.append({**row, 'release_day': day, **{key: row[key] + offset for key in keys}})
    if validate_week(absolute, inputs.mix(), upgraded=upgraded, workers=workers,
                     overtime_minutes=inputs.overtime_limit_minutes):
        return None
    # Materialise one valid cleaning interval within each consecutive mixer gap
    # so that overtime consumed by cleaning is included in the comparison.
    cleaning = []
    for mixer in {row['mixer'] for row in absolute}:
        rows = sorted((row for row in absolute if row['mixer'] == mixer), key=lambda row: row['transfer_start'])
        for before, after in zip(rows, rows[1:]):
            duration = model.CLEANOUT_TRANSITIONS.get((before['type'], after['type']), 0)
            if not duration:
                continue
            options = []
            for day in range(before['mix_end'] // 1440, after['transfer_start'] // 1440 + 1):
                start = max(before['mix_end'], day * 1440 + inputs.preparation_minutes)
                end_limit = min(after['transfer_start'], day * 1440 + inputs.shift_minutes + inputs.overtime_limit_minutes)
                if start + duration <= end_limit:
                    end = start + duration
                    options.append((max(0, end - (day * 1440 + inputs.shift_minutes)), start, end))
            if not options:
                return None
            _extra, start, end = min(options)
            cleaning.append((start, end))
    return WeeklyTrial('FEASIBLE', absolute, tuple(cleaning))


def _workforce_trial_daily_finishes(trial, inputs):
    daily = {day: 0 for day in DAYS}
    for batch in trial.schedule:
        for key in ('grind_end', 'bag_end'):
            end = batch[key]
            day_index = (end - 1) // 1440
            if 0 <= day_index < len(DAYS):
                daily[DAYS[day_index]] = max(daily[DAYS[day_index]],
                                              end - day_index * 1440 - inputs.preparation_minutes)
    for _start, end in trial.cleaning_intervals:
        day_index = (end - 1) // 1440
        if 0 <= day_index < len(DAYS):
            daily[DAYS[day_index]] = max(daily[DAYS[day_index]],
                                          end - day_index * 1440 - inputs.preparation_minutes)
    return daily


def run_workforce_sensitivity(
    inputs: DashboardInputs,
    minimum_workers: int = 4,
    maximum_workers: int = 12,
    test_both_configurations: bool = False,
    stop_at_first_zero_overtime: bool = True,
    progress: Callable[[str], None] | None = None,
    existing_results: dict[str, AnalysisResult] | None = None,
) -> list[dict]:
    """Sweep the interchangeable workers available at the same time.

    With early stopping, stop at zero overtime or two consecutive feasible
    worker levels with equal nonzero overtime.
    With overtime allowed, optimise total overtime for each worker level;
    a merely feasible solution is not proof of the minimum.
    """
    progress = progress or (lambda _message: None)
    apply_inputs(inputs)
    if minimum_workers < 1 or maximum_workers < minimum_workers:
        raise ValueError("The workforce range is invalid.")
    existing_results = existing_results or {}
    witness_signature = {key: {'inputs': asdict(result.inputs), 'schedule': result.schedule}
                         for key, result in existing_results.items() if result is not None}
    cache_key = _run_cache_identity('workforce_sensitivity', {
        'inputs': asdict(inputs), 'minimum_workers': minimum_workers,
        'maximum_workers': maximum_workers, 'both': test_both_configurations,
        'stop_at_first_zero_overtime': stop_at_first_zero_overtime,
        'existing_schedule': witness_signature, 'early_stop_policy': 'equal_consecutive_v1',
    })
    cached = _read_run_cache().get(cache_key)
    if isinstance(cached, list):
        progress('Using saved workforce sensitivity for unchanged setup and worker range.')
        return [{**row, 'cache_used': True} for row in cached]
    configurations = [False, True] if test_both_configurations else [inputs.use_upgraded_capacity]
    rows = []
    total_runs = len(configurations) * (maximum_workers - minimum_workers + 1)
    completed_runs = 0
    for upgraded in configurations:
        configuration = "Upgraded" if upgraded else "Standard"
        existing_result = existing_results.get('proposed' if upgraded else 'current')
        maximum_witness = (_workforce_plan_witness(inputs, existing_result, upgraded, maximum_workers)
                           if inputs.overtime_limit_minutes else None)
        if _capacity_bounds_exceeded(inputs.mix(), upgraded, maximum_workers,
                                     overtime_minutes=inputs.overtime_limit_minutes):
            if maximum_witness is not None:
                raise RuntimeError('A saved valid schedule conflicts with the workforce resource check. Please rerun the schedule and contact support if the conflict persists.')
            allowance = inputs.overtime_limit_minutes
            progress(f"{configuration}: a resource-time bound proves the workload cannot finish within the permitted hours even at {maximum_workers} workers; lower levels are skipped.")
            rows.append({
                'configuration': configuration, 'workers': maximum_workers,
                'solver_status': 'INFEASIBLE', 'overtime_allowance_minutes': allowance,
                'schedule_status': 'RESOURCE BOUND: RANGE INFEASIBLE',
                'total_overtime_minutes': '', 'solve_seconds': 0.0,
                'range_bound_proved': True, 'overtime_optimal': False,
                'optimisation_status': 'INFEASIBLE', 'reused_existing_plan': False,
                **{f'{day.lower()}_finish_minutes': '' for day in DAYS},
            })
            continue
        maximum_decision = None
        maximum_trial = None
        maximum_elapsed = 0.0
        # A proof of infeasibility at the largest tested worker pool also
        # rules out every smaller pool. UNKNOWN does not.
        if inputs.overtime_limit_minutes:
            progress(f"{configuration}: checking permitted overtime at the maximum of {maximum_workers} workers before the sweep...")
            started = time.perf_counter()
            maximum_trial = solve_weekly_with_carryover(
                inputs.mix(), upgraded=upgraded, workers=maximum_workers,
                daily_overtime_minutes=inputs.overtime_limit_minutes,
                time_limit=inputs.solver_time_limit_seconds, minimise_overtime=True)
            maximum_elapsed = time.perf_counter() - started
            maximum_status = maximum_trial.status
            maximum_schedule = maximum_trial.schedule
        else:
            progress(f"{configuration}: checking normal hours at the maximum of {maximum_workers} workers before the sweep...")
            started = time.perf_counter()
            maximum_decision = choose_weekly_schedule(
                inputs.mix(), upgraded=upgraded, workers=maximum_workers,
                overtime_limit_minutes=0, time_limit=inputs.solver_time_limit_seconds,
                witness_time_limit=20.0, optimize_witness=False)
            maximum_elapsed = time.perf_counter() - started
            maximum_status = maximum_decision.normal_status
            maximum_schedule = maximum_decision.schedule
        if maximum_schedule is None and maximum_status == 'INFEASIBLE':
            if maximum_witness is not None:
                raise RuntimeError('Workforce optimisation reported infeasibility despite an independently validated existing schedule. Please rerun the schedule and contact support if the conflict persists.')
            progress(f"{configuration}: permitted hours were proved infeasible even at {maximum_workers} workers; lower levels are skipped.")
            rows.append({
                'configuration': configuration, 'workers': maximum_workers,
                'solver_status': 'INFEASIBLE', 'overtime_allowance_minutes': inputs.overtime_limit_minutes,
                'schedule_status': 'PERMITTED HOURS: RANGE INFEASIBLE',
                'total_overtime_minutes': '', 'solve_seconds': round(maximum_elapsed, 2),
                'range_bound_proved': True, 'overtime_optimal': False,
                'optimisation_status': maximum_status, 'reused_existing_plan': False,
                **{f'{day.lower()}_finish_minutes': '' for day in DAYS},
            })
            continue
        previous_feasible = None
        for workers in range(minimum_workers, maximum_workers + 1):
            progress(f"{configuration}: solving for {workers} workers available at the same time ({completed_runs + 1}/{total_runs})...")
            started = time.perf_counter()
            reused_plan = False
            optimisation_status = ''
            if inputs.overtime_limit_minutes:
                trial = (maximum_trial if workers == maximum_workers else
                    solve_weekly_with_carryover(
                        inputs.mix(), upgraded=upgraded, workers=workers,
                        daily_overtime_minutes=inputs.overtime_limit_minutes,
                        time_limit=inputs.solver_time_limit_seconds, minimise_overtime=True))
                optimisation_status = trial.status
                witness = (maximum_witness if workers == maximum_workers else
                           _workforce_plan_witness(inputs, existing_result, upgraded, workers))
                if witness is not None:
                    witness_daily = _workforce_trial_daily_finishes(witness, inputs)
                    witness_overtime = sum(max(0, value - model.STANDARD_WORK_MINS) for value in witness_daily.values())
                    if trial.status == 'INFEASIBLE':
                        raise RuntimeError('Workforce optimisation reported infeasibility despite an independently validated existing schedule.')
                    if trial.schedule is None and trial.status == 'UNKNOWN':
                        trial, reused_plan = witness, True
                    elif trial.schedule is not None:
                        optimised_daily = _workforce_trial_daily_finishes(trial, inputs)
                        optimised_overtime = sum(max(0, value - model.STANDARD_WORK_MINS) for value in optimised_daily.values())
                        if witness_overtime < optimised_overtime:
                            if trial.status == 'OPTIMAL':
                                raise RuntimeError('The existing schedule uses less overtime than the claimed optimum; the workforce result cannot be displayed safely.')
                            trial, reused_plan = witness, True
                    if reused_plan:
                        progress(f"{configuration}: using the independently validated existing plan for {workers} workers; its overtime is not necessarily minimal.")
                schedule, status = trial.schedule, trial.status
                decision = None
            else:
                decision = (maximum_decision if workers == maximum_workers else
                    choose_weekly_schedule(
                        inputs.mix(), upgraded=upgraded, workers=workers,
                        overtime_limit_minutes=0, time_limit=inputs.solver_time_limit_seconds,
                        witness_time_limit=20.0, optimize_witness=False))
                schedule = decision.schedule
                status = decision.overtime_status or decision.normal_status
            elapsed = time.perf_counter() - started
            if workers == maximum_workers:
                elapsed = maximum_elapsed
            completed_runs += 1
            if schedule is None:
                previous_feasible = None
                no_schedule_label = ('CANNOT FINISH IN TIME' if status == 'INFEASIBLE'
                                     else 'UNRESOLVED')
                rows.append(
                    {
                        "configuration": configuration,
                        "workers": workers,
                        "solver_status": status,
                        "overtime_allowance_minutes": inputs.overtime_limit_minutes,
                        "schedule_status": no_schedule_label,
                        "total_overtime_minutes": "",
                        "solve_seconds": round(elapsed, 2),
                        "overtime_optimal": False,
                        "optimisation_status": optimisation_status,
                        "reused_existing_plan": False,
                        "range_bound_proved": False,
                        **{f"{day.lower()}_finish_minutes": "" for day in DAYS},
                    }
                )
                continue
            daily = _workforce_trial_daily_finishes(trial if inputs.overtime_limit_minutes
                                                     else WeeklyTrial(status, schedule), inputs)
            overtime = sum(max(0, value - model.STANDARD_WORK_MINS) for value in daily.values())
            overtime_optimal = status == 'OPTIMAL' or overtime == 0
            schedule_label = 'Schedule found' if inputs.overtime_limit_minutes else decision.status.replace('_', ' ')
            rows.append(
                {
                    "configuration": configuration,
                    "workers": workers,
                    "solver_status": status,
                    "overtime_allowance_minutes": inputs.overtime_limit_minutes,
                    "schedule_status": schedule_label,
                    "total_overtime_minutes": overtime,
                    "solve_seconds": round(elapsed, 2),
                    "overtime_optimal": overtime_optimal,
                    "optimisation_status": optimisation_status,
                    "reused_existing_plan": reused_plan,
                    "range_bound_proved": False,
                    **{f"{day.lower()}_finish_minutes": daily[day] for day in DAYS},
                }
            )
            if stop_at_first_zero_overtime:
                if overtime == 0:
                    progress(f"{configuration}: first zero-overtime level reached at {workers} workers available at the same time.")
                    break
                if (inputs.overtime_limit_minutes and previous_feasible is not None
                        and previous_feasible == (workers - 1, overtime)):
                    progress(f"{configuration}: stopping after {workers - 1} and {workers} workers both produced {overtime} minutes of overtime; remaining levels are not included in the comparison.")
                    break
            previous_feasible = (workers, overtime)
        # The maximum-worker precheck may already have found a better plan.
        # Do not discard that result merely because the intermediate sweep stopped.
        configuration_rows = [row for row in rows if row['configuration'] == configuration]
        if (inputs.overtime_limit_minutes and maximum_trial is not None
                and maximum_trial.schedule is not None
                and all(row['workers'] != maximum_workers for row in configuration_rows)):
            maximum_daily = _workforce_trial_daily_finishes(maximum_trial, inputs)
            maximum_overtime = sum(max(0, value - model.STANDARD_WORK_MINS) for value in maximum_daily.values())
            found_overtime = [row['total_overtime_minutes'] for row in configuration_rows
                              if isinstance(row['total_overtime_minutes'], (int, float))]
            if not found_overtime or maximum_overtime < min(found_overtime):
                rows.append({
                    'configuration': configuration, 'workers': maximum_workers,
                    'solver_status': maximum_trial.status,
                    'overtime_allowance_minutes': inputs.overtime_limit_minutes,
                    'schedule_status': 'Schedule found', 'total_overtime_minutes': maximum_overtime,
                    'solve_seconds': round(maximum_elapsed, 2),
                    'overtime_optimal': maximum_trial.status == 'OPTIMAL' or maximum_overtime == 0,
                    'optimisation_status': maximum_trial.status, 'reused_existing_plan': False,
                    'range_bound_proved': False,
                    **{f'{day.lower()}_finish_minutes': maximum_daily[day] for day in DAYS},
                })
                progress(f'{configuration}: also showing a better schedule found during the maximum-worker check.')
    progress("Workforce sensitivity analysis is complete.")
    _write_run_cache(cache_key, rows)
    return rows


def _capacity_result_cache_key(inputs: DashboardInputs, upgraded: bool) -> tuple[str, bool]:
    """Use only inputs that can change the deterministic capacity boundary."""
    capacity_inputs = (
        inputs.product_definitions,
        inputs.workers,
        inputs.grinder_count,
        inputs.mixer_count,
        inputs.shift_minutes,
        inputs.shift_start_time,
        inputs.shift_end_time,
        inputs.preparation_minutes,
        inputs.loading_minutes,
        inputs.transfer_minutes,
        inputs.bagging_minutes,
        inputs.cleaning_minutes,
        inputs.loading_workers,
        inputs.transfer_workers,
        inputs.bagging_workers,
        inputs.upgraded_grinding_limit if upgraded else inputs.standard_grinding_limit,
        inputs.upgraded_mixing_limit if upgraded else inputs.standard_mixing_limit,
        inputs.solver_time_limit_seconds,
        tuple(sorted(inputs.cleanout_rules.items())),
    )
    # The same active limits describe the same model whether the user calls
    # the configuration present or proposed.
    return (repr(capacity_inputs), False)


def _capacity_cache_identity(inputs, upgraded):
    """Invalidate cached searches when settings or scheduling code changes."""
    digest = hashlib.sha256()
    digest.update(repr(_capacity_result_cache_key(inputs, upgraded)).encode('utf-8'))
    base = Path(__file__).resolve().parent
    for filename in ('feed_scheduling_dashboard.py', 'feed_scheduling_cp_des_model.py', 'weekly_schedule_model.py',
                     'weekly_schedule_validation.py', 'weekly_overtime_policy.py'):
        digest.update((base / filename).read_bytes())
    import ortools
    digest.update(ortools.__version__.encode('ascii'))
    digest.update(b'weekly-capacity-search-v1')
    return digest.hexdigest()


def _capacity_cache_path():
    return _data_directory() / 'capacity_cache.json'


def _load_capacity_cache():
    try:
        data = json.loads(_capacity_cache_path().read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_capacity_cache(key, result):
    path = _capacity_cache_path()
    cache = _load_capacity_cache()
    cache[key] = result
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='capacity_cache_', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(cache, handle, indent=2)
        temporary.replace(path)
    except OSError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _capacity_bounds_exceeded(mix, upgraded, workers, overtime_minutes=0):
    """Prove infeasibility using necessary resource-time bounds by release day.

    Work released on a given day or later has only that day and the remaining
    workdays available. This cannot rule out a truly feasible schedule.
    """
    targets = model.distribute_mix_to_days(mix)
    grinding_limit = model.UPG_GEN_GRIND if upgraded else model.STD_GEN_GRIND
    mixing_limit = model.UPG_GEN_MIX if upgraded else model.STD_GEN_MIX
    for first_day in range(len(DAYS)):
        quantities = {p: sum(targets[day].get(p, 0) for day in DAYS[first_day:]) for p in mix}
        grinding = sum(n * (model.LOADING_MINS + model.PROCESS_TIMES[p]['grind']) for p, n in quantities.items())
        mixing = sum(n * (model.TRANSFER_DOSING_MINS + model.PROCESS_TIMES[p]['mix']) for p, n in quantities.items())
        workers_required = sum(quantities.values()) * (model.LOADING_MINS * model.LOADING_WORKERS +
            model.TRANSFER_DOSING_MINS * model.TRANSFER_WORKERS + model.BAGGING_MINS * model.BAGGING_WORKERS)
        minutes = (len(DAYS) - first_day) * (model.STANDARD_WORK_MINS + overtime_minutes)
        if grinding > minutes * grinding_limit or mixing > minutes * mixing_limit or workers_required > minutes * workers:
            return True
    return False


def run_capacity_explorer(
    inputs: DashboardInputs,
    upgraded: bool | None = None,
    progress: Callable[[str], None] | None = None,
    start_from: int | None = None,
) -> dict:
    """Find a local feasible workload without overtime using five-batch steps."""
    progress = progress or (lambda _message: None)
    apply_inputs(inputs)
    upgraded = inputs.use_upgraded_capacity if upgraded is None else upgraded
    configuration = "Proposed capacity scenario" if upgraded else "Present capacity"
    start = max(1, start_from if start_from is not None else sum(inputs.mix().values()))
    cache_key = hashlib.sha256(f"{_capacity_cache_identity(inputs, upgraded)}|local-start:{start}".encode('utf-8')).hexdigest()
    cached = _load_capacity_cache().get(cache_key)
    if isinstance(cached, dict):
        result = copy.deepcopy(cached)
        result['configuration'] = configuration
        result['cache_used'] = True
        progress(f"Using saved capacity result for unchanged {configuration.lower()} settings.")
        return result
    best = None
    tested = {}
    def test_workload(batches):
        if batches in tested:
            return tested[batches]
        tested_mix = model.scaled_mix(inputs.mix(), batches)
        progress(f"Capacity analysis ({configuration.lower()}): testing {batches} batches in normal weekly hours; entered workload is {sum(inputs.mix().values())} batches.")
        if _capacity_bounds_exceeded(tested_mix, upgraded, inputs.workers):
            progress(f"{batches} batches cannot fit normal hours under a necessary resource bound; continuing the local search.")
            tested[batches] = (tested_mix, None)
            return tested[batches]
        decision = choose_weekly_schedule(tested_mix, upgraded=upgraded, workers=inputs.workers,
                                          overtime_limit_minutes=0, time_limit=inputs.solver_time_limit_seconds)
        if decision.schedule is None and decision.normal_status != 'INFEASIBLE':
            progress(f"{batches} batches: solver result unresolved; this does not prove infeasibility. Continuing the local search.")
        tested[batches] = (tested_mix, decision)
        return tested[batches]

    def feasible_result(batches, tested_mix, decision):
        daily_finish = {day: 0 for day in DAYS}
        for batch in decision.schedule:
            for key in ('grind_end', 'bag_end'):
                end = batch[key]
                day_index = (end - 1) // 1440
                daily_finish[DAYS[day_index]] = max(daily_finish[DAYS[day_index]],
                                                     end - day_index * 1440 - model.PREPARATION_MINS)
        return batches, tested_mix, daily_finish

    # Test the requested workload (or the present-capacity result) first.
    tested_mix, decision = test_workload(start)
    boundary = None
    if decision is not None and decision.schedule is not None:
        best = feasible_result(start, tested_mix, decision)
        current = start
        # Every batch consumes positive grinding time, while the week's
        # grinding capacity is finite. The resource check will eventually
        # reject an increasing workload, so no manual search bound is needed.
        while True:
            current += 5
            tested_mix, decision = test_workload(current)
            if decision is None or decision.schedule is None:
                boundary = current
                break
            best = feasible_result(current, tested_mix, decision)
    else:
        boundary = start
        current = start
        while current > 1:
            current = max(1, current - 5)
            tested_mix, decision = test_workload(current)
            if decision is not None and decision.schedule is not None:
                best = feasible_result(current, tested_mix, decision)
                break
            boundary = current

    # Refine only the first interval. A failed or UNKNOWN boundary is not
    # evidence about untested larger rounded product mixes.
    if best is not None and boundary is not None:
        for batches in range(boundary - 1, best[0], -1):
            tested_mix, decision = test_workload(batches)
            if decision is not None and decision.schedule is not None:
                best = feasible_result(batches, tested_mix, decision)
                break
    unresolved = sorted((n for n, (_, decision) in tested.items()
                         if decision is not None and decision.schedule is None
                         and decision.normal_status != 'INFEASIBLE'
                         and (best is None or n > best[0])), reverse=True)
    if best is None:
        result = {
            "status": "No feasible workload found by local search; some solver runs unresolved" if unresolved else "No feasible workload found by local search; other workloads were not necessarily tested",
            "maximum_tested_batches": "",
            "tested_mix": {},
            "daily_finish": {},
            "configuration": configuration,
            "workers": inputs.workers,
            "unresolved_larger_workloads": unresolved,
        }
    else:
        batches, tested_mix, daily_finish = best
        progress(f"Capacity search complete: {batches} feasible batches found by local search.")
        result = {
            "status": f"Feasible workload found within solver limits; local search did not check all larger workloads; {len(unresolved)} tested higher workloads unresolved",
            "maximum_tested_batches": batches,
            "tested_mix": tested_mix,
            "daily_finish": daily_finish,
            "first_untested_or_overtime_level": "",
            "unresolved_larger_workloads": unresolved,
            "configuration": configuration,
            "workers": inputs.workers,
        }
    result['cache_used'] = False
    _save_capacity_cache(cache_key, result)
    return result


def run_capacity_comparison(
    inputs: DashboardInputs,
    compare_both: bool = False,
    progress: Callable[[str], None] | None = None,
) -> list[dict]:
    """Run the capacity search for one selected configuration or both configurations."""
    progress = progress or (lambda _message: None)
    configurations = [False, True] if compare_both else [inputs.use_upgraded_capacity]
    results = []
    for upgraded in configurations:
        label = "proposed capacity scenario" if upgraded else "present capacity"
        progress(f"Capacity search: {label}...")
        prior = results[-1].get('maximum_tested_batches') if results else None
        results.append(run_capacity_explorer(inputs, upgraded=upgraded, progress=progress,
                                             start_from=prior if isinstance(prior, int) else None))
    return results


def _write_rows(worksheet, rows: list[dict]) -> None:
    if not rows:
        worksheet.append(["No results"])
        return
    headers = list(rows[0])
    worksheet.append(headers)
    for row in rows:
        worksheet.append([_excel_value(row.get(header, "")) for header in headers])
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions


def _excel_value(value):
    """Return a cell-safe value while keeping structured inputs readable."""
    if isinstance(value, (dict, list, tuple, set)):
        return json.dumps(value, default=str)
    return value


def _product_definition_rows(inputs: DashboardInputs) -> list[dict]:
    """Flatten product records for a readable, filterable export worksheet."""
    rows = []
    for product in inputs.product_definitions:
        weekday_plan = (
            "; ".join(f"{day}: {percentage:g}%" for day, percentage in zip(DAYS, product.weekday_percentages))
            if product.weekday_percentages is not None
            else "Use plant pattern"
        )
        rows.append({
            "product": product.name,
            "weekly_batches": product.batches,
            "grinding_minutes": product.grind_minutes,
            "mixing_minutes": product.mix_minutes,
            "eligible_grinders": product.grinders,
            "eligible_mixers": product.mixers,
            "weekday_plan": weekday_plan,
            "dedicated_grinders": product.dedicated_grinders or "Shared",
            "dedicated_mixers": product.dedicated_mixers or "Shared",
        })
    return rows


def _cleanout_rule_rows(inputs: DashboardInputs) -> list[dict]:
    """Flatten cleanout transition rules for their own export worksheet."""
    rows = []
    for transition, minutes in inputs.cleanout_rules.items():
        source, separator, target = transition.partition("|")
        rows.append({
            "from_product": source.strip() if separator else transition,
            "to_product": target.strip() if separator else "",
            "cleanout_minutes": minutes,
        })
    return rows


def _create_export_dashboard_extended_legacy(workbook, result_map, sensitivity, capacity) -> None:
    """Create a chart-led first worksheet backed by the exported result values."""
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill

    worksheet = workbook.create_sheet("Dashboard")
    worksheet.sheet_view.showGridLines = False
    worksheet.sheet_properties.tabColor = "1F4D3A"
    worksheet.column_dimensions["A"].width = 28
    for column in "BCDE":
        worksheet.column_dimensions[column].width = 24

    dark_green = "1F4D3A"
    mid_green = "3B8C5A"
    blue = "2E6F9E"
    orange = "E67E22"
    red = "C85A54"
    grey = "7F8C8D"
    series_colours = (blue, orange, mid_green, red)

    worksheet["A2"] = "Feed production scheduling results"
    worksheet["A2"].font = Font(name="Arial", size=16, bold=True, color=dark_green)
    worksheet["A3"] = "Key results and charts from the selected scheduling and simulation run"
    worksheet["A3"].font = Font(name="Arial", size=10, italic=True, color="536779")

    entries = list(result_map.items())

    def configuration_label(key, result):
        if key == "current":
            return "Present capacity"
        if key == "proposed":
            return "Proposed capacity"
        return "Proposed capacity" if result.inputs.use_upgraded_capacity else "Present capacity"

    labels = [configuration_label(key, result) for key, result in entries]

    def section_header(row, title):
        worksheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=max(4, len(entries) + 1))
        cell = worksheet.cell(row, 1, title)
        cell.fill = PatternFill("solid", fgColor=dark_green)
        cell.font = Font(name="Arial", size=11, bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center")
        worksheet.row_dimensions[row].height = 21

    def style_table(header_row, last_row, last_column):
        for cell in worksheet[header_row][:last_column]:
            cell.fill = PatternFill("solid", fgColor=mid_green)
            cell.font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for row in worksheet.iter_rows(
            min_row=header_row + 1,
            max_row=last_row,
            min_col=1,
            max_col=last_column,
        ):
            for cell in row:
                cell.font = Font(name="Arial", size=10, color="1F2933")
                cell.alignment = Alignment(vertical="center")

    # Summary table
    section_header(5, "Schedule summary")
    worksheet.cell(6, 1, "Measure")
    for column, label in enumerate(labels, 2):
        worksheet.cell(6, column, label)
    summary_measures = (
        ("Total batches", lambda result: result.total_batches),
        ("Schedule", lambda result: result.schedule_status),
        ("Planned overtime (min)", lambda result: result.planned_overtime_minutes),
        ("Latest daily finish", lambda result: _clock(result.latest_finish_minutes, result.inputs)),
        ("Model bottleneck", lambda result: result.bottleneck),
        ("Schedule verification", lambda result: result.validation_status),
    )
    for row_offset, (measure, getter) in enumerate(summary_measures, 7):
        worksheet.cell(row_offset, 1, measure)
        for column, (_key, result) in enumerate(entries, 2):
            worksheet.cell(row_offset, column, getter(result))
    style_table(6, 6 + len(summary_measures), len(entries) + 1)

    # Daily planned finish chart
    daily_section = 15
    section_header(daily_section, "Daily planned finish")
    header_row = daily_section + 1
    worksheet.cell(header_row, 1, "Day")
    for column, label in enumerate(labels, 2):
        worksheet.cell(header_row, column, label)
    close_column = len(entries) + 2
    worksheet.cell(header_row, close_column, "Close of work")
    for day_index, day in enumerate(DAYS, header_row + 1):
        worksheet.cell(day_index, 1, day)
        for column, (_key, result) in enumerate(entries, 2):
            clock_minutes = (
                result.inputs.shift_start_minutes()
                + result.inputs.preparation_minutes
                + result.daily_makespans[day]
            )
            cell = worksheet.cell(day_index, column, clock_minutes / (24 * 60))
            cell.number_format = "h:mm AM/PM"
        close_cell = worksheet.cell(day_index, close_column, entries[0][1].inputs.shift_end_minutes() / (24 * 60))
        close_cell.number_format = "h:mm AM/PM"
    last_daily_row = header_row + len(DAYS)
    style_table(header_row, last_daily_row, close_column)
    daily_chart = LineChart()
    daily_chart.title = "Daily planned finish and close of work"
    daily_chart.y_axis.title = "Clock time"
    daily_chart.y_axis.numFmt = "h:mm AM/PM"
    daily_chart.x_axis.title = "Production day"
    daily_chart.legend.position = "t"
    daily_chart.height = 7
    daily_chart.width = 14
    daily_data = Reference(worksheet, min_col=2, max_col=close_column, min_row=header_row, max_row=last_daily_row)
    daily_categories = Reference(worksheet, min_col=1, min_row=header_row + 1, max_row=last_daily_row)
    daily_chart.add_data(daily_data, titles_from_data=True)
    daily_chart.set_categories(daily_categories)
    for index, series in enumerate(daily_chart.series):
        colour = grey if index == len(daily_chart.series) - 1 else series_colours[index % len(series_colours)]
        series.graphicalProperties.line.solidFill = colour
        series.graphicalProperties.line.width = 22000
        if index == len(daily_chart.series) - 1:
            series.graphicalProperties.line.prstDash = "dash"
        else:
            series.marker.symbol = "circle"
    worksheet.add_chart(daily_chart, "F15")

    # Resource utilisation chart
    utilization_section = 47
    section_header(utilization_section, "Resource utilisation")
    utilization_header = utilization_section + 1
    worksheet.cell(utilization_header, 1, "Resource")
    for column, label in enumerate(labels, 2):
        worksheet.cell(utilization_header, column, label)
    resources = sorted(
        {resource for _key, result in entries for resource in result.utilization},
        key=lambda resource: max(result.utilization.get(resource, 0) for _key, result in entries),
        reverse=True,
    )[:10]
    for row_index, resource in enumerate(resources, utilization_header + 1):
        worksheet.cell(row_index, 1, resource)
        for column, (_key, result) in enumerate(entries, 2):
            cell = worksheet.cell(row_index, column, result.utilization.get(resource, 0) / 100)
            cell.number_format = "0.0%"
    last_utilization_row = utilization_header + len(resources)
    style_table(utilization_header, last_utilization_row, len(entries) + 1)
    utilization_chart = BarChart()
    utilization_chart.type = "bar"
    utilization_chart.style = 10
    utilization_chart.title = "Utilisation overview"
    utilization_chart.x_axis.title = "Utilisation"
    utilization_chart.x_axis.numFmt = "0%"
    utilization_chart.x_axis.scaling.min = 0
    utilization_chart.x_axis.scaling.max = 1
    utilization_chart.legend.position = "t"
    utilization_chart.height = 7
    utilization_chart.width = 14
    utilization_data = Reference(
        worksheet,
        min_col=2,
        max_col=len(entries) + 1,
        min_row=utilization_header,
        max_row=last_utilization_row,
    )
    utilization_categories = Reference(
        worksheet,
        min_col=1,
        min_row=utilization_header + 1,
        max_row=last_utilization_row,
    )
    utilization_chart.add_data(utilization_data, titles_from_data=True)
    utilization_chart.set_categories(utilization_categories)
    for index, series in enumerate(utilization_chart.series):
        series.graphicalProperties.solidFill = series_colours[index % len(series_colours)]
        series.graphicalProperties.line.solidFill = series_colours[index % len(series_colours)]
    worksheet.add_chart(utilization_chart, "F47")

    # Simulation delay chart
    simulation_section = 79
    section_header(simulation_section, "Disruption simulation")
    simulation_header = simulation_section + 1
    worksheet.cell(simulation_header, 1, "Outcome")
    for column, label in enumerate(labels, 2):
        worksheet.cell(simulation_header, column, label)
    for row, (outcome, summary_key) in enumerate((
        ("Mean disrupted outcome", "mean_projected_finish_minutes"),
        ("95th-percentile outcome", "p95_projected_finish_minutes"),
    ), simulation_header + 1):
        worksheet.cell(row, 1, outcome)
        for column, (_key, result) in enumerate(entries, 2):
            planned_finish = (4 * 24 * 60) + result.inputs.preparation_minutes + result.daily_makespans["Friday"]
            allowance = result.simulation_summary['overtime_allowance_used_minutes']
            delay_hours = (_operating_minutes_at(result.simulation_summary[summary_key], result.inputs, allowance)
                           - _operating_minutes_at(planned_finish, result.inputs, allowance)) / 60
            cell = worksheet.cell(row, column, delay_hours)
            cell.number_format = "0.00"
    last_simulation_row = simulation_header + 2
    style_table(simulation_header, last_simulation_row, len(entries) + 1)
    simulation_chart = BarChart()
    simulation_chart.type = "col"
    simulation_chart.style = 10
    simulation_chart.title = "Completion delay from plan"
    simulation_chart.y_axis.title = "Working hours from planned completion"
    simulation_chart.x_axis.title = "Simulation outcome"
    simulation_chart.legend.position = "t"
    simulation_chart.height = 7
    simulation_chart.width = 14
    simulation_data = Reference(
        worksheet,
        min_col=2,
        max_col=len(entries) + 1,
        min_row=simulation_header,
        max_row=last_simulation_row,
    )
    simulation_categories = Reference(
        worksheet,
        min_col=1,
        min_row=simulation_header + 1,
        max_row=last_simulation_row,
    )
    simulation_chart.add_data(simulation_data, titles_from_data=True)
    simulation_chart.set_categories(simulation_categories)
    for index, series in enumerate(simulation_chart.series):
        series.graphicalProperties.solidFill = series_colours[index % len(series_colours)]
        series.graphicalProperties.line.solidFill = series_colours[index % len(series_colours)]
    worksheet.add_chart(simulation_chart, "F79")

    # Optional capacity comparison
    if capacity:
        capacity_section = 111
        section_header(capacity_section, "Capacity explorer")
        capacity_header = capacity_section + 1
        worksheet.cell(capacity_header, 1, "Configuration")
        worksheet.cell(capacity_header, 2, "Feasible batches found (local search)")
        capacity_results = capacity if isinstance(capacity, list) else [capacity]
        for row_index, one_capacity in enumerate(capacity_results, capacity_header + 1):
            worksheet.cell(row_index, 1, one_capacity.get("configuration", ""))
            worksheet.cell(row_index, 2, one_capacity.get("maximum_tested_batches", ""))
        last_capacity_row = capacity_header + len(capacity_results)
        style_table(capacity_header, last_capacity_row, 2)
        capacity_chart = BarChart()
        capacity_chart.type = "col"
        capacity_chart.style = 10
        capacity_chart.title = "Feasible no-overtime workload found locally"
        capacity_chart.y_axis.title = "Complete batches"
        capacity_chart.height = 7
        capacity_chart.width = 14
        capacity_chart.add_data(
            Reference(worksheet, min_col=2, min_row=capacity_header, max_row=last_capacity_row),
            titles_from_data=True,
        )
        capacity_chart.set_categories(
            Reference(worksheet, min_col=1, min_row=capacity_header + 1, max_row=last_capacity_row)
        )
        if capacity_chart.series:
            capacity_chart.series[0].graphicalProperties.solidFill = blue
            capacity_chart.series[0].graphicalProperties.line.solidFill = blue
        worksheet.add_chart(capacity_chart, "F111")

    # Optional workforce sensitivity comparison
    if sensitivity:
        workforce_section = 143
        section_header(workforce_section, "Workforce sensitivity")
        workforce_header = workforce_section + 1
        configurations = list(dict.fromkeys(row.get("configuration", "") for row in sensitivity))
        workers = sorted({int(row["workers"]) for row in sensitivity if row.get("workers") != ""})
        worksheet.cell(workforce_header, 1, "Workers available at the same time")
        for column, configuration in enumerate(configurations, 2):
            worksheet.cell(workforce_header, column, configuration)
        lookup = {
            (int(row["workers"]), row.get("configuration", "")): row.get("total_overtime_minutes", "")
            for row in sensitivity
            if row.get("workers") != ""
        }
        for row_index, worker_count in enumerate(workers, workforce_header + 1):
            worksheet.cell(row_index, 1, worker_count)
            for column, configuration in enumerate(configurations, 2):
                worksheet.cell(row_index, column, lookup.get((worker_count, configuration), ""))
        last_workforce_row = workforce_header + len(workers)
        style_table(workforce_header, last_workforce_row, len(configurations) + 1)

    worksheet.freeze_panes = "A5"


def _create_export_dashboard(workbook, dashboard_result: AnalysisResult) -> None:
    """Reproduce only the visible Results dashboard on the first worksheet."""
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    worksheet = workbook.create_sheet("Dashboard")
    worksheet.sheet_view.showGridLines = False
    worksheet.sheet_properties.tabColor = "1F4D3A"
    for column in range(1, 15):
        worksheet.column_dimensions[chr(64 + column)].width = 12
    worksheet.column_dimensions["A"].width = 15

    dark_green = "1F4D3A"
    blue = "2E6F9E"
    orange = "E67E22"
    red = "C85A54"
    thin = Side(style="thin", color="9D9A91")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    worksheet.merge_cells("A2:N2")
    worksheet["A2"] = "Schedule performance overview"
    worksheet["A2"].font = Font(name="Arial", size=16, bold=True, color=dark_green)
    worksheet.merge_cells("A3:N3")
    worksheet["A3"] = "Proposed capacity scenario" if dashboard_result.inputs.use_upgraded_capacity else "Present capacity"
    worksheet["A3"].font = Font(name="Arial", size=10, color="536779")

    cards = (
        ("A5:D5", "A6:D7", "BATCHES", dashboard_result.total_batches),
        ("F5:I5", "F6:I7", "SCHEDULE", dashboard_result.schedule_status),
        ("K5:N5", "K6:N7", "PLANNED OVERTIME", f"{dashboard_result.planned_overtime_minutes} min"),
        ("A9:D9", "A10:D11", "LATEST DAILY FINISH", _clock(dashboard_result.latest_finish_minutes, dashboard_result.inputs)),
        ("F9:I9", "F10:I11", "MODEL BOTTLENECK", dashboard_result.bottleneck),
        ("K9:N9", "K10:N11", "SCHEDULE VERIFICATION", dashboard_result.validation_status),
    )
    for heading_range, value_range, heading, value in cards:
        worksheet.merge_cells(heading_range)
        worksheet.merge_cells(value_range)
        heading_cell = worksheet[heading_range.split(":")[0]]
        value_cell = worksheet[value_range.split(":")[0]]
        heading_cell.value = heading
        value_cell.value = value
        heading_cell.font = Font(name="Arial", size=9, bold=True, color="536779")
        value_cell.font = Font(name="Arial", size=14, bold=True, color=dark_green)
        heading_cell.fill = value_cell.fill = PatternFill("solid", fgColor="FFFFFF")
        heading_cell.alignment = value_cell.alignment = Alignment(vertical="center", wrap_text=True)
        for row in worksheet[heading_range] + worksheet[value_range]:
            for cell in row:
                cell.border = border

    # Hidden values support the two charts without adding duplicate tables.
    worksheet["X1"] = "Day"
    worksheet["Y1"] = "Planned finish"
    worksheet["Z1"] = "Close of work"
    for row_index, day in enumerate(DAYS, 2):
        worksheet.cell(row_index, 24, day)
        finish_minutes = dashboard_result.inputs.shift_start_minutes() + dashboard_result.inputs.preparation_minutes + dashboard_result.daily_makespans[day]
        worksheet.cell(row_index, 25, finish_minutes / (24 * 60)).number_format = "h:mm AM/PM"
        worksheet.cell(row_index, 26, dashboard_result.inputs.shift_end_minutes() / (24 * 60)).number_format = "h:mm AM/PM"

    daily_chart = BarChart()
    daily_chart.type = "col"
    daily_chart.style = 10
    daily_chart.title = "Daily planned finish and close-of-work boundary"
    daily_chart.y_axis.title = "Clock time"
    daily_chart.y_axis.numFmt = "h:mm AM/PM"
    daily_chart.legend.position = "t"
    daily_chart.height = 8
    daily_chart.width = 14
    daily_chart.add_data(Reference(worksheet, min_col=25, min_row=1, max_row=6), titles_from_data=True)
    daily_chart.set_categories(Reference(worksheet, min_col=24, min_row=2, max_row=6))
    if daily_chart.series:
        daily_chart.series[0].graphicalProperties.solidFill = blue
        daily_chart.series[0].graphicalProperties.line.solidFill = blue
    close_line = LineChart()
    close_line.add_data(Reference(worksheet, min_col=26, min_row=1, max_row=6), titles_from_data=True)
    close_line.y_axis.axId = 200
    close_line.y_axis.crosses = "max"
    close_line.y_axis.numFmt = "h:mm AM/PM"
    if close_line.series:
        close_line.series[0].graphicalProperties.line.solidFill = red
        close_line.series[0].graphicalProperties.line.prstDash = "dash"
        close_line.series[0].graphicalProperties.line.width = 22000
    daily_chart += close_line
    worksheet.add_chart(daily_chart, "A13")

    utilization_rows = sorted(dashboard_result.utilization.items(), key=lambda item: item[1], reverse=True)[:8]
    worksheet["AB1"] = "Resource"
    worksheet["AC1"] = "Utilisation"
    for row_index, (resource, value) in enumerate(utilization_rows, 2):
        worksheet.cell(row_index, 28, resource)
        worksheet.cell(row_index, 29, value / 100).number_format = "0.0%"
    utilization_chart = BarChart()
    utilization_chart.type = "bar"
    utilization_chart.style = 10
    utilization_chart.title = "Utilisation overview"
    utilization_chart.x_axis.title = "Utilisation"
    utilization_chart.x_axis.numFmt = "0%"
    utilization_chart.x_axis.scaling.min = 0
    utilization_chart.x_axis.scaling.max = 1
    utilization_chart.legend = None
    utilization_chart.height = 8
    utilization_chart.width = 14
    utilization_chart.add_data(Reference(worksheet, min_col=29, min_row=1, max_row=1 + len(utilization_rows)), titles_from_data=True)
    utilization_chart.set_categories(Reference(worksheet, min_col=28, min_row=2, max_row=1 + len(utilization_rows)))
    if utilization_chart.series:
        utilization_chart.series[0].graphicalProperties.solidFill = orange
        utilization_chart.series[0].graphicalProperties.line.solidFill = orange
    worksheet.add_chart(utilization_chart, "H13")

    for column in ("X", "Y", "Z", "AA", "AB", "AC"):
        worksheet.column_dimensions[column].hidden = True
    worksheet.freeze_panes = "A5"


def export_workbook(
    path: Path,
    result: AnalysisResult | dict[str, AnalysisResult],
    sensitivity: list[dict] | None = None,
    capacity: dict | list[dict] | None = None,
) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    workbook.remove(workbook.active)
    result_map = result if isinstance(result, dict) else {"": result}
    multiple = len(result_map) > 1
    sheets = {}
    for result_key, one_result in result_map.items():
        prefix = ("Present " if result_key == "current" else "Proposed ") if multiple else ""
        raw_inputs = asdict(one_result.inputs)
        input_rows = [
            {"parameter": key, "value": value}
            for key, value in raw_inputs.items()
            if key not in {"product_definitions", "cleanout_rules"}
        ]
        summary_rows = [
            {"measure": "Configuration", "value": "Proposed" if one_result.inputs.use_upgraded_capacity else "Present"},
            {"measure": "Solver status", "value": one_result.solver_status},
            {"measure": "Schedule status", "value": one_result.schedule_status},
            {"measure": "Verification", "value": one_result.validation_status},
            {"measure": "Total batches", "value": one_result.total_batches},
            {"measure": "Planned overtime minutes", "value": one_result.planned_overtime_minutes},
            {"measure": "Latest daily finish", "value": _clock(one_result.latest_finish_minutes, one_result.inputs)},
            {"measure": "Bottleneck", "value": one_result.bottleneck},
        ]
        daily_rows = [
            {
                "day": day,
                "baseline_finish_active_minutes": one_result.daily_makespans[day],
                "baseline_finish_clock_time": _clock(one_result.daily_makespans[day], one_result.inputs),
                "baseline_overtime_minutes": max(0, one_result.daily_makespans[day] - model.STANDARD_WORK_MINS),
                "typical_finish_median": model.format_sim_time(one_result.simulation_summary[f"{day.lower()}_median_observed_finish_minutes"], one_result.inputs.time_format),
                "p95_finish": model.format_sim_time(one_result.simulation_summary[f"{day.lower()}_p95_projected_finish_minutes"], one_result.inputs.time_format),
                "day_specific_carryover_probability_percent": one_result.simulation_summary[f"{day.lower()}_spillover_probability_percent"],
            }
            for day in DAYS
        ]
        utilization_rows = [
            {"resource": resource, "utilization_percent": round(value, 3)}
            for resource, value in one_result.utilization.items()
        ]
        schedule_rows = []
        for row in one_result.schedule:
            values = {
                "day": DAYS[row["day_index"]],
                "batch": row["id"],
                "product": row["type"],
                "grinder": row["grinder"],
                "mixer": row["mixer"],
                **{key: row[key] for key in (
                    "load_start", "load_end", "grind_start", "grind_end", "transfer_start",
                    "transfer_end", "mix_start", "mix_end", "bag_start", "bag_end"
                )},
            }
            for operation in ("load", "grind", "transfer", "mix", "bag"):
                values[f"{operation}_clock_window"] = _operation_window(
                    row, row[f'{operation}_start'], row[f'{operation}_end'], one_result.inputs)
            schedule_rows.append(values)
        sheets.update({
            f"{prefix}Inputs": input_rows,
            f"{prefix}Products": _product_definition_rows(one_result.inputs),
            f"{prefix}Cleanout rules": _cleanout_rule_rows(one_result.inputs),
            f"{prefix}Summary": summary_rows,
            f"{prefix}Daily finish": daily_rows,
            f"{prefix}Utilization": utilization_rows,
            f"{prefix}Schedule": schedule_rows,
            f"{prefix}Simulation summary": [one_result.simulation_summary],
            f"{prefix}Simulation runs": one_result.simulation_replications,
        })
    capacity_rows = []
    if capacity:
        capacity_results = capacity if isinstance(capacity, list) else [capacity]
        for result_index, one_result in enumerate(capacity_results):
            if result_index:
                capacity_rows.append({"measure": "", "value": ""})
            capacity_rows.extend([
                {"measure": "Configuration", "value": one_result.get("configuration", "")},
                {"measure": "Status", "value": one_result.get("status", "")},
                {"measure": "Feasible batches found (local search)", "value": one_result.get("maximum_tested_batches", "")},
                {"measure": "Workers available at the same time", "value": one_result.get("workers", "")},
                *[{"measure": f"{product} batches", "value": value} for product, value in one_result.get("tested_mix", {}).items()],
            ])
    sensitivity_export_rows = []
    for row in sensitivity or []:
        sensitivity_export_rows.append({
            "workers_available_at_same_time": row.get("workers", ""),
            **{key: value for key, value in row.items() if key != "workers"},
        })
    sheets["Workforce sensitivity"] = sensitivity_export_rows
    sheets["Capacity explorer"] = capacity_rows
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    for name, rows in sheets.items():
        worksheet = workbook.create_sheet(name[:31])
        _write_rows(worksheet, rows)
        for cell in worksheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for column in range(1, worksheet.max_column + 1):
            values = [str(worksheet.cell(row, column).value or "") for row in range(1, worksheet.max_row + 1)]
            worksheet.column_dimensions[get_column_letter(column)].width = min(max(map(len, values)) + 2, 34)
    workbook.save(path)


class FeedSchedulingDashboard:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.result: AnalysisResult | None = None
        self.sensitivity_rows: list[dict] = []
        self.capacity_result: dict | None = None
        self.capacity_results: list[dict] = []
        self.capacity_scope_var = tk.StringVar(value="current")
        self.auto_capacity_var = tk.BooleanVar(value=False)
        self.auto_workforce_var = tk.BooleanVar(value=False)
        self.results_by_configuration: dict[str, AnalysisResult] = {}
        self.active_result_key: str | None = None
        self.busy_dialog = None
        self.busy_message_var = tk.StringVar(value="Preparing...")
        self.run_counter = 0
        self.active_run_number = 0
        self.variables = {}
        self.entry_widgets = {}
        self.nav_expanded = True
        self.nav_titles = {}
        self.base_tk_scaling = float(root.tk.call("tk", "scaling"))
        self.ui_zoom = 1.0
        root.title("Feed Production Scheduling Decision Support")
        icon_path = Path(__file__).resolve().parent / "assets" / "feed_scheduling.ico"
        if icon_path.is_file():
            try:
                root.iconbitmap(default=str(icon_path))
            except tk.TclError:
                pass  # The default icon remains available on unsupported platforms.
        root.geometry("1320x820")
        root.minsize(1080, 700)
        root.configure(background="#F4F7FB")

        style = ttk.Style()
        self.style = style
        try:
            style.theme_use("clam")
        except self.tk.TclError:
            pass
        style.configure("App.TFrame", background="#F4F7FB")
        style.configure("Header.TFrame", background="#1F4D3A")
        style.configure("HeaderTitle.TLabel", background="#1F4D3A", foreground="white", font=("Segoe UI", 20, "bold"))
        style.configure("HeaderSub.TLabel", background="#1F4D3A", foreground="#E4F2E7", font=("Segoe UI", 10))
        style.configure("Nav.TFrame", background="#173D30")
        style.configure("NavTitle.TLabel", background="#173D30", foreground="white", font=("Segoe UI", 13, "bold"))
        style.configure("NavSub.TLabel", background="#173D30", foreground="#D4E8D9", font=("Segoe UI", 9))
        style.configure("Nav.TButton", background="#173D30", foreground="#F0F8F2", borderwidth=0, anchor="w", padding=(18, 14), font=("Segoe UI", 11))
        style.map("Nav.TButton", background=[("active", "#285C47")], foreground=[("active", "white")])
        style.configure("NavActive.TButton", background="#3B8C5A", foreground="white", borderwidth=0, anchor="w", padding=(18, 14), font=("Segoe UI", 11, "bold"))
        style.map("NavActive.TButton", background=[("active", "#3B8C5A")], foreground=[("active", "white")])
        style.configure("NavToggle.TButton", background="#285C47", foreground="white", borderwidth=0, padding=(7, 5), font=("Segoe UI", 11, "bold"))
        style.map("NavToggle.TButton", background=[("active", "#3B8C5A")])
        style.configure("HeaderAction.TButton", background="#2B6A50", foreground="white", borderwidth=0, padding=(16, 9), font=("Segoe UI", 10, "bold"))
        style.map("HeaderAction.TButton", background=[("active", "#3B8C5A")])
        style.configure("Zoom.TButton", background="#285C47", foreground="white", borderwidth=1, padding=(8, 5), font=("Segoe UI", 12, "bold"))
        style.map("Zoom.TButton", background=[("active", "#3B8C5A")])
        style.configure("Card.TLabelframe", background="white", bordercolor="#D9E3EC", relief="solid", borderwidth=1)
        style.configure("Card.TLabelframe.Label", background="white", foreground="#1F4D3A", font=("Segoe UI", 10, "bold"))
        style.configure("Card.TFrame", background="white")
        style.configure("Card.TLabel", background="white", foreground="#243746", font=("Segoe UI", 10))
        style.configure("Card.TCheckbutton", background="white", foreground="#243746", font=("Segoe UI", 10))
        style.map("Card.TCheckbutton", background=[("active", "white")])
        style.configure("Card.TRadiobutton", background="white", foreground="#243746", font=("Segoe UI", 10))
        style.map("Card.TRadiobutton", background=[("active", "white")])
        style.configure("KPI.TLabel", background="white", font=("Segoe UI", 18, "bold"), foreground="#1F4D3A")
        style.configure("KPIValue.TLabel", background="white", font=("Segoe UI", 18, "bold"), foreground="#1F4D3A", padding=(4, 3))
        style.configure("KPICompact.TLabel", background="white", font=("Segoe UI", 14, "bold"), foreground="#1F4D3A", padding=(4, 3))
        style.configure("KPICaption.TLabel", background="white", font=("Segoe UI", 9, "bold"), foreground="#536779")
        style.configure("SectionTitle.TLabel", background="#F4F7FB", font=("Segoe UI", 13, "bold"), foreground="#1F4D3A")
        style.configure("WelcomeTitle.TLabel", background="white", font=("Segoe UI", 20, "bold"), foreground="#1F4D3A")
        style.configure("Sub.TLabel", background="#F4F7FB", font=("Segoe UI", 9), foreground="#536779")
        style.configure("CardSub.TLabel", background="white", font=("Segoe UI", 9), foreground="#536779")
        style.configure("Summary.TLabel", background="#E7F3EA", foreground="#1F4D3A", font=("Segoe UI", 10, "bold"), padding=(10, 6))
        style.configure("Primary.TButton", background="#3B8C5A", foreground="white", font=("Segoe UI", 10, "bold"), padding=(16, 9), borderwidth=0)
        style.map("Primary.TButton", background=[("active", "#2F744A"), ("disabled", "#AABBC8")])
        style.configure("Secondary.TButton", background="#E8F3EA", foreground="#1F4D3A", font=("Segoe UI", 9, "bold"), padding=(12, 8), borderwidth=0)
        style.map("Secondary.TButton", background=[("active", "#D6E9DB")])
        style.configure("Treeview", rowheight=27, font=("Segoe UI", 10), background="white", fieldbackground="white")
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), background="#E8F3EA", foreground="#1F4D3A")
        style.configure("Setup.TNotebook", background="#F4F7FB", borderwidth=0)
        style.configure("Setup.TNotebook.Tab", background="#E8F3EA", foreground="#1F4D3A", padding=(18, 9), font=("Segoe UI", 10, "bold"))
        style.map("Setup.TNotebook.Tab", background=[("selected", "#3B8C5A"), ("active", "#D6E9DB")], foreground=[("selected", "white"), ("active", "#1F4D3A")])
        style.configure("Error.TEntry", fieldbackground="#FFF1F0", bordercolor="#C0392B", lightcolor="#C0392B", darkcolor="#C0392B")
        style.layout("Hidden.TNotebook.Tab", [])

        self.top_bar = ttk.Frame(root, padding=(28, 16), style="Header.TFrame")
        self.top_bar.pack(fill="x")
        title_box = ttk.Frame(self.top_bar, style="Header.TFrame")
        title_box.pack(side="left")
        ttk.Label(title_box, text="Feed Production Scheduling", style="HeaderTitle.TLabel").pack(anchor="w")
        ttk.Label(title_box, text="Optimise schedules, test operating scenarios and export the full result", style="HeaderSub.TLabel").pack(anchor="w", pady=(2, 0))
        self.status_var = tk.StringVar(value="Ready. Default fictional example values are loaded.")
        ttk.Label(self.top_bar, textvariable=self.status_var, style="HeaderSub.TLabel", wraplength=420, justify="right").pack(side="right")
        self.ttk.Button(self.top_bar, text="Welcome", style="HeaderAction.TButton", command=self._return_to_welcome).pack(side="right", padx=(0, 14))
        self.ttk.Button(self.top_bar, text="User guide", style="HeaderAction.TButton", command=self._show_user_guide).pack(side="right", padx=(0, 14))

        self.shell = ttk.Frame(root, style="App.TFrame")
        self.shell.pack(fill="both", expand=True)
        self.navigation = ttk.Frame(self.shell, width=205, padding=(0, 18), style="Nav.TFrame")
        self.navigation.pack(side="left", fill="y")
        self.navigation.pack_propagate(False)
        self.nav_header = ttk.Frame(self.navigation, style="Nav.TFrame")
        self.nav_header.pack(fill="x", padx=10, pady=(0, 12))
        self.nav_heading_box = ttk.Frame(self.nav_header, style="Nav.TFrame")
        self.nav_heading_box.pack(fill="x")
        self.nav_title_label = ttk.Label(self.nav_heading_box, text="DECISION SUPPORT", style="NavTitle.TLabel")
        self.nav_title_label.pack(anchor="w", padx=4, pady=(0, 3))
        self.nav_subtitle_label = ttk.Label(self.nav_heading_box, text="Example prototype", style="NavSub.TLabel")
        self.nav_subtitle_label.pack(anchor="w", padx=4)
        self.nav_toggle_button = ttk.Button(self.nav_header, text="‹", style="NavToggle.TButton", command=self._toggle_navigation, width=2)
        self.nav_toggle_button.pack(anchor="e", pady=(7, 0))

        content = ttk.Frame(self.shell, padding=(14, 14, 16, 16), style="App.TFrame")
        content.pack(side="left", fill="both", expand=True)
        self.result_switch_bar = ttk.Frame(content, padding=(10, 7), style="Card.TFrame", relief="solid", borderwidth=1)
        self.result_switch_label = ttk.Label(self.result_switch_bar, text="VIEWING RESULTS", style="KPICaption.TLabel")
        self.result_switch_label.pack(side="left", padx=(0, 10))
        self.result_switch_buttons = {}
        for key, label in (("current", "Present capacity"), ("proposed", "Proposed capacity")):
            button = ttk.Button(
                self.result_switch_bar,
                text=label,
                style="Secondary.TButton",
                command=lambda result_key=key: self._activate_result(result_key),
            )
            button.pack(side="left", padx=3)
            self.result_switch_buttons[key] = button
        self.notebook = ttk.Notebook(content, style="Hidden.TNotebook")
        self.notebook.pack(fill="both", expand=True)
        self.input_tab = ttk.Frame(self.notebook, padding=2, style="App.TFrame")
        self.dashboard_tab = ttk.Frame(self.notebook, padding=8, style="App.TFrame")
        self.simulation_tab = ttk.Frame(self.notebook, padding=8, style="App.TFrame")
        self.schedule_tab = ttk.Frame(self.notebook, padding=8, style="App.TFrame")
        self.capacity_tab = ttk.Frame(self.notebook, padding=8, style="App.TFrame")
        self.sensitivity_tab = ttk.Frame(self.notebook, padding=8, style="App.TFrame")
        self.log_tab = ttk.Frame(self.notebook, padding=8, style="App.TFrame")
        views = (
            (self.input_tab, "Input parameters"),
            (self.dashboard_tab, "Results dashboard"),
            (self.simulation_tab, "Simulation comparison"),
            (self.schedule_tab, "Detailed schedule"),
            (self.capacity_tab, "Capacity explorer"),
            (self.sensitivity_tab, "Workforce sensitivity"),
            (self.log_tab, "Run log"),
        )
        self.nav_buttons = {}
        for frame, title in views:
            self.notebook.add(frame, text=title)
            display_title = {
                "Input parameters": "Setup",
                "Results dashboard": "Results",
                "Simulation comparison": "Simulation",
                "Detailed schedule": "Daily schedule",
                "Capacity explorer": "Capacity",
                "Workforce sensitivity": "Workforce",
                "Run log": "Run log",
            }[title]
            button = ttk.Button(self.navigation, text=display_title, style="Nav.TButton", command=lambda page=frame: self._show_view(page))
            button.pack(fill="x", pady=1)
            self.nav_buttons[frame] = button
            self.nav_titles[frame] = display_title
        self.nav_footer = ttk.Label(
            self.navigation,
            text="All schedules use complete integer batches.",
            style="NavSub.TLabel",
            wraplength=165,
            justify="left",
        )
        self.nav_footer.pack(side="bottom", anchor="w", padx=16, pady=8)

        self._build_inputs()
        self._build_dashboard()
        self._build_simulation()
        self._build_schedule()
        self._build_capacity()
        self._build_sensitivity()
        self._build_log()
        self.clear_outputs(silent=True)
        self._show_view(self.input_tab)
        self._build_welcome_screen()
        root.bind_all("<Button-1>", self._clear_focus_on_background, add="+")
        root.bind_all("<MouseWheel>", self._on_setup_mousewheel, add="+")
        root.bind_all("<Control-MouseWheel>", self._on_zoom_gesture, add="+")
        root.protocol("WM_DELETE_WINDOW", self._confirm_exit)
        # Never pre-select an input on launch; the user chooses where to type.
        root.after(60, self._clear_input_focus)

    def _show_view(self, frame):
        self.notebook.select(frame)
        for page, button in self.nav_buttons.items():
            button.configure(style="NavActive.TButton" if page is frame else "Nav.TButton")
        self._update_result_switch_visibility(frame)
        # Notebook selection can hand focus to the first entry on some Windows
        # Tk builds. Clear it shortly after the view has been displayed.
        self.root.after(60, self._clear_input_focus)

    def _clear_input_focus(self):
        """Leave no input caret active until the user clicks a field."""
        def clear_selection(widget):
            # Some Windows Tk builds retain a selection even after focus moves.
            # Clear it explicitly so typing cannot silently replace a value.
            try:
                widget.selection_clear()
            except (AttributeError, TypeError, self.tk.TclError):
                pass
            for child in widget.winfo_children():
                clear_selection(child)

        clear_selection(self.root)
        self.root.focus_set()

    def _on_setup_mousewheel(self, event):
        """Scroll the setup page from any control under the pointer."""
        if event.state & 0x0004 or not hasattr(self, "setup_canvas"):
            return None
        if self.notebook.select() != str(self.input_tab) or not self.setup_canvas.winfo_ismapped():
            return None
        widget = self.root.winfo_containing(event.x_root, event.y_root)
        while widget is not None:
            if widget == self.setup_canvas or widget == self.setup_container:
                units = max(1, abs(int(event.delta / 120))) if event.delta else 1
                self.setup_canvas.yview_scroll(-units if event.delta > 0 else units, "units")
                return "break"
            parent_name = widget.winfo_parent()
            if not parent_name:
                break
            try:
                widget = widget.nametowidget(parent_name)
            except (KeyError, self.tk.TclError):
                break
        return None

    def _on_zoom_gesture(self, event):
        self.ui_zoom = max(0.85, min(1.35, self.ui_zoom + (0.05 if event.delta > 0 else -0.05)))
        scale = self.ui_zoom
        size = lambda value: max(8, round(value * scale))
        self.style.configure("HeaderTitle.TLabel", font=("Segoe UI", size(20), "bold"))
        self.style.configure("HeaderSub.TLabel", font=("Segoe UI", size(10)))
        self.style.configure("Nav.TButton", font=("Segoe UI", size(11)), padding=(18, size(14)))
        self.style.configure("NavActive.TButton", font=("Segoe UI", size(11), "bold"), padding=(18, size(14)))
        self.style.configure("Card.TLabel", font=("Segoe UI", size(10)))
        self.style.configure("CardSub.TLabel", font=("Segoe UI", size(9)))
        self.style.configure("Card.TCheckbutton", font=("Segoe UI", size(10)))
        self.style.configure("Card.TRadiobutton", font=("Segoe UI", size(10)))
        self.style.configure("KPI.TLabel", font=("Segoe UI", size(18), "bold"))
        self.style.configure("KPIValue.TLabel", font=("Segoe UI", size(18), "bold"))
        self.style.configure("KPICompact.TLabel", font=("Segoe UI", size(14), "bold"))
        self.style.configure("KPICaption.TLabel", font=("Segoe UI", size(9), "bold"))
        self.style.configure("SectionTitle.TLabel", font=("Segoe UI", size(13), "bold"))
        self.style.configure("Summary.TLabel", font=("Segoe UI", size(10), "bold"))
        self.style.configure("Primary.TButton", font=("Segoe UI", size(10), "bold"), padding=(16, size(9)))
        self.style.configure("Secondary.TButton", font=("Segoe UI", size(9), "bold"), padding=(12, size(8)))
        self.style.configure("Setup.TNotebook.Tab", font=("Segoe UI", size(10), "bold"), padding=(18, size(9)))
        self.style.configure("Treeview", font=("Segoe UI", size(10)), rowheight=size(27))
        self.style.configure("Treeview.Heading", font=("Segoe UI", size(10), "bold"))
        self.style.configure("TEntry", font=("Segoe UI", size(10)))
        self.style.configure("TCombobox", font=("Segoe UI", size(10)))
        self.status_var.set(f"Planning view size: {self.ui_zoom:.0%}. Hold Ctrl and use two-finger scrolling to adjust.")
        return "break"

    def _confirm_exit(self):
        from tkinter import messagebox
        if messagebox.askyesno(
            "Exit scheduling dashboard?",
            "Any setup changes that have not been saved as a named setup will be lost.\n\nDo you want to exit?",
            parent=self.root,
        ):
            self.root.destroy()

    def _toggle_navigation(self):
        """Collapse navigation deliberately; it never opens unexpectedly on hover."""
        self.nav_expanded = not self.nav_expanded
        if self.nav_expanded:
            self.navigation.configure(width=205)
            self.nav_header.pack_configure(padx=10)
            self.nav_heading_box.pack(fill="x", before=self.nav_toggle_button)
            self.nav_footer.pack(side="bottom", anchor="w", padx=16, pady=8)
            for page, button in self.nav_buttons.items():
                button.configure(text=self.nav_titles[page], padding=(14, 12))
                button.pack(fill="x", pady=1, before=self.nav_footer)
            self.nav_toggle_button.configure(text="‹")
        else:
            self.navigation.configure(width=58)
            self.nav_header.pack_configure(padx=8)
            self.nav_heading_box.pack_forget()
            self.nav_footer.pack_forget()
            for button in self.nav_buttons.values():
                button.pack_forget()
            self.nav_toggle_button.configure(text="☰")

    def _clear_focus_on_background(self, event):
        widget = event.widget
        editable = (self.tk.Entry, self.ttk.Entry, self.ttk.Combobox, self.tk.Text, self.tk.Listbox)
        if isinstance(widget, editable):
            return

        # On Windows, a ttk.Combobox opens its choices in an internal pop-down
        # window. A bind_all click arrives from that window rather than from
        # the Combobox itself. Moving focus to the root at that point cancels
        # the choice before Tk can store it.
        current_path = str(widget)
        while current_path:
            try:
                widget_class = self.root.tk.call("winfo", "class", current_path)
                if widget_class in {"TCombobox", "ComboboxPopdown", "Listbox"}:
                    return
                current_path = self.root.tk.call("winfo", "parent", current_path)
            except self.tk.TclError:
                break
        self.root.focus_set()

    def _page_intro(self, parent, title, detail, *, grid=None, pady=(0, 10)):
        """Create a consistent, high-contrast page introduction card."""
        panel = self.ttk.Frame(parent, padding=(18, 13), style="Card.TFrame", relief="solid", borderwidth=1)
        if grid is None:
            panel.pack(fill="x", pady=pady)
        else:
            panel.grid(**grid)
        self.ttk.Label(panel, text=title, style="SectionTitle.TLabel", background="white").pack(anchor="w")
        self.ttk.Label(panel, text=detail, style="CardSub.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(4, 0))
        return panel

    def _show_user_guide(self):
        from tkinter import messagebox
        path = Path(__file__).resolve().parent / 'USER_GUIDE.txt'
        try:
            content = path.read_text(encoding='utf-8')
        except OSError as exc:
            messagebox.showerror('User guide', f'Could not open the user guide: {exc}')
            return
        window = self.tk.Toplevel(self.root)
        window.title('User guide')
        window.geometry('920x700')
        window.minsize(620, 420)
        window.configure(background='#F4F7FB')
        header = self.tk.Frame(window, background='#1F4D3A', padx=28, pady=18)
        header.pack(fill='x')
        self.tk.Label(header, text='User guide', background='#1F4D3A', foreground='white',
                      font=('Segoe UI', 20, 'bold')).pack(anchor='w')
        self.tk.Label(header, text='A quick guide to planning, testing and reading your results',
                      background='#1F4D3A', foreground='#DDEEE2', font=('Segoe UI', 10)).pack(anchor='w', pady=(3, 0))
        body = self.ttk.Frame(window, padding=16, style='App.TFrame')
        body.pack(fill='both', expand=True)
        text = self.tk.Text(body, wrap='word', padx=28, pady=20, relief='flat',
                            background='white', foreground='#243746', font=('Segoe UI', 11),
                            spacing1=2, spacing3=7, selectbackground='#C8E4D1')
        scroll = self.ttk.Scrollbar(body, orient='vertical', command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        text.pack(side='left', fill='both', expand=True)
        text.tag_configure('section', font=('Segoe UI', 13, 'bold'), foreground='#1F4D3A', spacing1=14, spacing3=8)
        text.tag_configure('step', font=('Segoe UI', 11, 'bold'), foreground='#246543')
        for line in content.splitlines()[1:]:
            if re.fullmatch(r'\d\. [A-Z][A-Z &]+', line):
                text.insert('end', line + '\n', 'section')
            elif re.match(r'^\d\. [A-Za-z].*?:', line):
                label, detail = line.split(':', 1)
                text.insert('end', label + ':', 'step')
                text.insert('end', detail + '\n')
            else:
                text.insert('end', line + '\n')
        text.configure(state='disabled')

    def _build_welcome_screen(self):
        """A concise opening screen that introduces the decision-support tool."""
        self.top_bar.pack_forget()
        self.shell.pack_forget()
        self.welcome_screen = self.tk.Canvas(self.root, highlightthickness=0, background="#1F4D3A")
        self.welcome_screen.pack(fill="both", expand=True)
        image_path = Path(__file__).resolve().parent / "assets" / "feed_mill_welcome_background.png"
        self.welcome_image = None
        if image_path.exists():
            self.welcome_image = self.tk.PhotoImage(file=str(image_path))
            self.welcome_image_item = self.welcome_screen.create_image(0, 0, image=self.welcome_image, anchor="center")
        else:
            self.welcome_image_item = None
        self.welcome_overlay = self.welcome_screen.create_rectangle(0, 0, 1, 1, fill="#1F4D3A", outline="", stipple="gray50")
        def position_welcome(event):
            self.welcome_screen.coords(self.welcome_overlay, 0, 0, event.width, event.height)
            if self.welcome_image_item is not None:
                self.welcome_screen.coords(self.welcome_image_item, event.width / 2, event.height / 2)
            canvas = self.welcome_screen
            canvas.delete("welcome_content")
            fixed = lambda size: max(8, round(size / self.ui_zoom))
            left = max(80, int(event.width * 0.11))
            top = max(135, int(event.height * 0.18))
            content_width = min(1120, event.width - left - 90)
            canvas.create_line(left, top - 20, left + 94, top - 20, fill="#74BF8C", width=4, tags="welcome_content")
            canvas.create_text(left, top, text="FEED PRODUCTION", anchor="nw", fill="#DDEEE2", font=("Segoe UI", fixed(13), "bold"), tags="welcome_content")
            canvas.create_text(left + 2, top + 40, text="Scheduling Decision Support", anchor="nw", fill="#163B2C", font=("Segoe UI", fixed(36), "bold"), tags="welcome_content")
            canvas.create_text(left, top + 38, text="Scheduling Decision Support", anchor="nw", fill="white", font=("Segoe UI", fixed(36), "bold"), tags="welcome_content")
            canvas.create_text(
                left + 1,
                top + 126,
                text="Plan complete feed-production batches, compare capacity choices and test operating disruptions before production begins.",
                anchor="nw",
                fill="#163B2C",
                width=content_width,
                font=("Segoe UI", fixed(14)),
                tags="welcome_content",
            )
            canvas.create_text(
                left,
                top + 125,
                text="Plan complete feed-production batches, compare capacity choices and test operating disruptions before production begins.",
                anchor="nw",
                fill="#F0F8F2",
                width=content_width,
                font=("Segoe UI", fixed(14)),
                tags="welcome_content",
            )

            feature_y = top + 220
            feature_width = min(350, max(210, (content_width - 40) // 3))
            for index, (title, detail) in enumerate((
                ("Optimise", "Create feasible integer-batch schedules"),
                ("Test", "Explore capacity and disruption scenarios"),
                ("Export", "Keep detailed schedules and results"),
            )):
                x1 = left + index * (feature_width + 14)
                x2 = x1 + feature_width
                y2 = feature_y + 126
                tag = f"welcome_feature_{index}"
                rectangle = canvas.create_rectangle(x1, feature_y, x2, y2, fill="#1F4D3A", outline="#B7D7C0", width=1, tags=("welcome_content", tag))
                canvas.create_text(x1 + 20, feature_y + 28, text=title, anchor="w", fill="white", font=("Segoe UI", fixed(15), "bold"), tags=("welcome_content", tag))
                canvas.create_text(x1 + 20, feature_y + 77, text=detail, anchor="w", fill="#DDEEE2", width=feature_width - 36, font=("Segoe UI", fixed(11)), tags=("welcome_content", tag))
                canvas.tag_bind(tag, "<Enter>", lambda _event, item=rectangle: canvas.itemconfigure(item, fill="#3B8C5A"))
                canvas.tag_bind(tag, "<Leave>", lambda _event, item=rectangle: canvas.itemconfigure(item, fill="#1F4D3A"))

            button_y = feature_y + 158
            start_tag = "welcome_start"
            start_rect = canvas.create_rectangle(left, button_y, left + 215, button_y + 56, fill="#59A973", outline="", tags=("welcome_content", start_tag))
            canvas.create_text(left + 107, button_y + 28, text="Start planning", fill="white", font=("Segoe UI", fixed(12), "bold"), tags=("welcome_content", start_tag))
            canvas.tag_bind(start_tag, "<Enter>", lambda _event: canvas.itemconfigure(start_rect, fill="#74BF8C"))
            canvas.tag_bind(start_tag, "<Leave>", lambda _event: canvas.itemconfigure(start_rect, fill="#59A973"))
            canvas.tag_bind(start_tag, "<Button-1>", lambda _event: self._enter_application())
            canvas.create_text(left, button_y + 80, text="Fictional example defaults are ready to use and can be changed or saved as named setups.", anchor="nw", fill="#DDEEE2", font=("Segoe UI", fixed(10)), tags="welcome_content")
            quit_tag = "welcome_quit"
            quit_rect = canvas.create_rectangle(event.width - 155, 34, event.width - 70, 70, fill="#1F4D3A", outline="#B7D7C0", tags=("welcome_content", quit_tag))
            canvas.create_text(event.width - 112, 52, text="Quit", fill="white", font=("Segoe UI", fixed(10), "bold"), tags=("welcome_content", quit_tag))
            canvas.tag_bind(quit_tag, "<Enter>", lambda _event: canvas.itemconfigure(quit_rect, fill="#3B8C5A"))
            canvas.tag_bind(quit_tag, "<Leave>", lambda _event: canvas.itemconfigure(quit_rect, fill="#1F4D3A"))
            canvas.tag_bind(quit_tag, "<Button-1>", lambda _event: self._confirm_exit())

        self.welcome_screen.bind("<Configure>", position_welcome)

    def _enter_application(self):
        self.welcome_screen.pack_forget()
        self.top_bar.pack(fill="x")
        self.shell.pack(fill="both", expand=True)
        self.root.after(60, self._clear_input_focus)

    def _return_to_welcome(self):
        self.top_bar.pack_forget()
        self.shell.pack_forget()
        self.welcome_screen.pack(fill="both", expand=True)
        self.root.after(60, self._clear_input_focus)

    def _update_result_switch_visibility(self, frame):
        relevant_pages = (self.dashboard_tab, self.simulation_tab, self.schedule_tab)
        if self.results_by_configuration and frame in relevant_pages:
            if not self.result_switch_bar.winfo_ismapped():
                self.result_switch_bar.pack(fill="x", pady=(0, 8), before=self.notebook)
        else:
            self.result_switch_bar.pack_forget()

    def _configure_result_switch(self):
        if not self.results_by_configuration:
            self.result_switch_bar.pack_forget()
            return
        for key, button in self.result_switch_buttons.items():
            if key in self.results_by_configuration:
                button.pack(side="left", padx=3)
            else:
                button.pack_forget()
        selected = self.notebook.nametowidget(self.notebook.select())
        self._update_result_switch_visibility(selected)

    def _activate_result(self, key, navigate=False):
        result = self.results_by_configuration.get(key)
        if result is None:
            return
        self.active_result_key = key
        for result_key, button in self.result_switch_buttons.items():
            if result_key in self.results_by_configuration:
                button.configure(style="Primary.TButton" if result_key == key else "Secondary.TButton")
        self._display_result(result, navigate=navigate)

    def _field(self, parent, row, column, label, name, default, width=12):
        ttk = self.ttk
        tk = self.tk
        label_widget = ttk.Label(parent, text=label, style="Card.TLabel")
        label_widget.grid(row=row, column=column * 2, sticky="w", padx=(0, 8), pady=4)
        variable = tk.StringVar(value=str(default))
        entry_widget = ttk.Entry(parent, textvariable=variable, width=width)
        entry_widget.grid(row=row, column=column * 2 + 1, sticky="ew", padx=(0, 14), pady=4)
        self.variables[name] = variable
        self.entry_widgets[name] = entry_widget
        return label_widget, entry_widget, variable

    def _build_inputs(self):
        ttk = self.ttk
        defaults = DashboardInputs()
        actions = ttk.Frame(self.input_tab, padding=(10, 10), style="Card.TFrame")
        actions.pack(side="bottom", fill="x", pady=(10, 0))
        self.run_button = ttk.Button(actions, text="Run schedule and simulation", style="Primary.TButton", command=self.start_run)
        self.run_button.pack(side="left")
        self.reset_button = ttk.Button(actions, text="Reset defaults", style="Secondary.TButton", command=self.reset_defaults)
        self.reset_button.pack(side="left", padx=8)
        self.save_setup_button = ttk.Button(actions, text="Save setup", style="Secondary.TButton", command=self.save_setup)
        self.save_setup_button.pack(side="left")
        self.load_setup_button = ttk.Button(actions, text="Load setup", style="Secondary.TButton", command=self.open_setup_library)
        self.load_setup_button.pack(side="left", padx=8)
        self.clear_button = ttk.Button(actions, text="Clear all outputs", style="Secondary.TButton", command=self.clear_outputs)
        self.clear_button.pack(side="left")
        self.export_button = ttk.Button(actions, text="Export workbook", style="Secondary.TButton", command=self.export_results, state="disabled")
        self.export_button.pack(side="right")

        body = ttk.Frame(self.input_tab, style="App.TFrame")
        body.pack(fill="both", expand=True)
        canvas = self.tk.Canvas(body, highlightthickness=0, background="#F4F7FB")
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        container = ttk.Frame(canvas, padding=(2, 2, 10, 10), style="App.TFrame")
        window = canvas.create_window((0, 0), window=container, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        self.setup_canvas = canvas
        self.setup_container = container
        container.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(window, width=event.width),
        )
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        intro = ttk.Frame(container, padding=(16, 12), style="Card.TFrame")
        intro.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        intro_top = ttk.Frame(intro, style="Card.TFrame")
        intro_top.pack(fill="x")
        ttk.Label(intro_top, text="Set up the production week", background="white", foreground="#1F4D3A", font=("Segoe UI", 13, "bold")).pack(side="left")
        ttk.Label(
            intro,
            text="Change demand, plant resources and optional scenarios. Defaults reproduce the fictional example setup.",
            style="CardSub.TLabel",
            wraplength=950,
        ).pack(anchor="w", pady=(3, 0))
        self.setup_summary_var = self.tk.StringVar(value="")
        ttk.Label(intro, textvariable=self.setup_summary_var, style="Summary.TLabel").pack(anchor="w", pady=(8, 0))

        self.setup_steps = ttk.Notebook(container, style="Setup.TNotebook")
        self.setup_steps.grid(row=1, column=0, columnspan=2, sticky="ew", pady=6)
        products_step = ttk.Frame(self.setup_steps, padding=12, style="App.TFrame")
        plant_step = ttk.Frame(self.setup_steps, padding=12, style="App.TFrame")
        scenarios_step = ttk.Frame(self.setup_steps, padding=12, style="App.TFrame")
        self.setup_steps.add(products_step, text="1  Products")
        self.setup_steps.add(plant_step, text="2  Plant and capacity")
        self.setup_steps.add(scenarios_step, text="3  Scenarios")
        # Changing a setup step must not place a caret into one of its inputs.
        self.setup_steps.bind(
            "<<NotebookTabChanged>>",
            lambda _event: self.root.after(60, self._clear_input_focus),
        )

        self.product_table = ttk.LabelFrame(products_step, text="Products and routing", padding=16, style="Card.TLabelframe")
        self.product_table.pack(fill="x", anchor="n")
        self.product_rows = []
        self.cleanout_rules = dict(defaults.cleanout_rules)
        self.product_grid = ttk.Frame(self.product_table, style="Card.TFrame")
        self.product_grid.pack(fill="x")
        product_actions = ttk.Frame(self.product_table, style="Card.TFrame")
        product_actions.pack(fill="x", pady=(10, 0))
        ttk.Button(product_actions, text="Add product", style="Secondary.TButton", command=self._open_add_product_dialog).pack(side="left")
        ttk.Button(product_actions, text="Cleanout rules", style="Secondary.TButton", command=self._open_cleanout_rules_dialog).pack(side="left", padx=(8, 0))
        ttk.Label(
            product_actions,
            text="Shared machines update automatically.",
            style="CardSub.TLabel",
            wraplength=850,
        ).pack(side="left", padx=10)
        self._set_product_definitions(defaults.product_definitions)

        plant_panel = ttk.LabelFrame(plant_step, text="Configure the production week", padding=16, style="Card.TLabelframe")
        plant_panel.grid(row=0, column=0, columnspan=2, sticky="ew")
        plant_panel.columnconfigure(0, weight=1)
        plant_panel.columnconfigure(1, weight=1)
        operations = ttk.LabelFrame(plant_panel, text="1  Plant availability", padding=20, style="Card.TLabelframe")
        operations.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=0)
        ttk.Label(operations, text="Resources available for this production week", style="CardSub.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(operations, text="Time format", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(0, 7))
        self.time_format_var = self.tk.StringVar(value=defaults.time_format)
        self._previous_time_format = defaults.time_format
        time_format_controls = ttk.Frame(operations, style="Card.TFrame")
        time_format_controls.grid(row=1, column=1, columnspan=3, sticky="w", pady=(0, 7))
        ttk.Radiobutton(
            time_format_controls, text="12-hour", variable=self.time_format_var, value="12-hour",
            command=lambda: self._set_time_format("12-hour"), style="Card.TRadiobutton",
        ).pack(side="left")
        ttk.Radiobutton(
            time_format_controls, text="24-hour", variable=self.time_format_var, value="24-hour",
            command=lambda: self._set_time_format("24-hour"), style="Card.TRadiobutton",
        ).pack(side="left", padx=(14, 0))
        for idx, item in enumerate((
            ("Available workers", "workers", defaults.workers),
            ("Shift start", "shift_start_time", defaults.shift_start_time),
            ("Shift end", "shift_end_time", defaults.shift_end_time),
        ), 1):
            self._field(operations, 2 + (idx - 1) // 2, (idx - 1) % 2, *item)
        ttk.Label(operations, text="Physical machines available", style="CardSub.TLabel").grid(row=4, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self._field(operations, 5, 0, "Grinders", "grinder_count", defaults.grinder_count)
        self._field(operations, 5, 1, "Mixers", "mixer_count", defaults.mixer_count)
        ttk.Label(operations, text="Concurrent operating limits are set under advanced model settings.", style="CardSub.TLabel", wraplength=510).grid(row=6, column=0, columnspan=4, sticky="w")
        operations.columnconfigure(1, weight=1)
        operations.columnconfigure(3, weight=1)
        self.time_entry_help_var = self.tk.StringVar()
        ttk.Label(operations, textvariable=self.time_entry_help_var, style="CardSub.TLabel", wraplength=510).grid(row=7, column=0, columnspan=4, sticky="w", pady=(12, 0))

        capacity = ttk.LabelFrame(plant_panel, text="2  Scheduling capacity", padding=20, style="Card.TLabelframe")
        capacity.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=0)
        ttk.Label(capacity, text="Choose the configuration used across the schedule and analyses", style="CardSub.TLabel").pack(anchor="w", pady=(0, 10))
        self.current_capacity_label = self.tk.StringVar()
        self.proposed_capacity_label = self.tk.StringVar()
        self.both_capacity_label = self.tk.StringVar()
        ttk.Radiobutton(capacity, textvariable=self.current_capacity_label, variable=self.capacity_scope_var, value="current", style="Card.TRadiobutton").pack(anchor="w", pady=3)
        ttk.Radiobutton(capacity, textvariable=self.proposed_capacity_label, variable=self.capacity_scope_var, value="proposed", style="Card.TRadiobutton").pack(anchor="w", pady=3)
        ttk.Radiobutton(capacity, textvariable=self.both_capacity_label, variable=self.capacity_scope_var, value="both", style="Card.TRadiobutton").pack(anchor="w", pady=3)
        ttk.Checkbutton(
            capacity,
            text="Also run capacity analysis",
            variable=self.auto_capacity_var,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=(8, 2))
        ttk.Checkbutton(
            capacity,
            text="Also run workforce sensitivity",
            variable=self.auto_workforce_var,
            style="Card.TCheckbutton",
        ).pack(anchor="w", pady=2)
        ttk.Label(capacity, text="The selected configuration applies to the schedule, simulation and optional analyses.", style="CardSub.TLabel", wraplength=530, justify="left").pack(anchor="w", pady=(12, 0))

        scenarios = ttk.LabelFrame(scenarios_step, text="Select and configure conditions", padding=20, style="Card.TLabelframe")
        scenarios.grid(row=0, column=0, sticky="ew", pady=0)
        scenarios.columnconfigure(0, weight=1)
        scenarios.columnconfigure(1, weight=2)
        disruption_choice = ttk.Frame(scenarios, padding=16, style="Card.TFrame", relief="solid", borderwidth=1)
        disruption_choice.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        ttk.Label(disruption_choice, text="Choose disruptions", style="Card.TLabel", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        ttk.Label(disruption_choice, text="Tick only the conditions to test in this run.", style="CardSub.TLabel", wraplength=285).pack(anchor="w", pady=(4, 12))
        self.disruption_vars = {
            "use_material_delay": self.tk.BooleanVar(value=defaults.use_material_delay),
            "use_worker_fatigue": self.tk.BooleanVar(value=defaults.use_worker_fatigue),
            "use_bearing_failure": self.tk.BooleanVar(value=defaults.use_bearing_failure),
        }
        for row, (name, label) in enumerate((
            ("use_material_delay", "Material delay"),
            ("use_worker_fatigue", "Worker fatigue"),
            ("use_bearing_failure", "Equipment stoppage"),
        ), 1):
            command = self._refresh_failure_controls if name == "use_bearing_failure" else None
            ttk.Checkbutton(disruption_choice, text=label, variable=self.disruption_vars[name], command=command, style="Card.TCheckbutton").pack(anchor="w", pady=5)

        frequency_card = ttk.Frame(scenarios, padding=16, style="Card.TFrame", relief="solid", borderwidth=1)
        frequency_card.grid(row=0, column=1, sticky="nsew")
        frequency_card.columnconfigure(0, weight=1)
        ttk.Label(frequency_card, text="Equipment-stoppage assumptions", style="Card.TLabel", font=("Segoe UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(frequency_card, text="Choose the basis that best matches the information available to the firm.", style="CardSub.TLabel", wraplength=600).grid(row=1, column=0, sticky="w", pady=(4, 12))

        self.failure_modes = {
            "Estimate from expected stoppages": "expected_stoppages",
            "One stoppage every n operations": "one_every_n_operations",
            "Low planning scenario (1%)": "low_scenario",
            "Moderate planning scenario (5%)": "moderate_scenario",
            "Severe planning scenario (15%)": "severe_scenario",
            "Enter a measured probability": "custom_probability",
        }
        default_failure_label = next(label for label, mode in self.failure_modes.items() if mode == defaults.failure_input_mode)
        self.failure_mode_var = self.tk.StringVar(value=default_failure_label)
        ttk.Label(frequency_card, text="Frequency basis", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(0, 3))
        self.failure_combo = ttk.Combobox(frequency_card, textvariable=self.failure_mode_var, values=tuple(self.failure_modes), state="readonly", width=36)
        self.failure_combo.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        # Let the Windows combobox finish committing its selection before the
        # dependent controls are redrawn. The StringVar trace below also
        # covers changes made while loading or resetting a saved setup.
        self.failure_combo.bind(
            "<<ComboboxSelected>>",
            lambda _event: self.root.after_idle(self._refresh_failure_controls),
        )
        self.failure_mode_var.trace_add("write", lambda *_args: self._refresh_failure_controls())

        self.failure_details = ttk.Frame(frequency_card, style="Card.TFrame")
        self.failure_details.grid(row=4, column=0, sticky="ew")
        self.failure_fields = {}
        self.failure_fields["expected_stoppages"] = self._field(self.failure_details, 0, 0, "Expected stoppages", "expected_stoppages", defaults.expected_stoppages, 10)[:2]
        self.failure_fields["affected_operations"] = self._field(self.failure_details, 1, 0, "Operations between stoppages", "affected_operations", defaults.affected_operations, 10)[:2]
        self.failure_fields["disruption_probability"] = self._field(self.failure_details, 2, 0, "Measured probability", "disruption_probability", defaults.disruption_probability, 10)[:2]
        self.repair_widgets = self._field(self.failure_details, 3, 0, "Restoration time (min)", "repair_minutes", defaults.repair_minutes, 10)[:2]
        self.failure_explanation_var = self.tk.StringVar()
        ttk.Label(frequency_card, textvariable=self.failure_explanation_var, style="CardSub.TLabel", wraplength=600, justify="left").grid(row=5, column=0, sticky="w", pady=(10, 0))

        self.advanced_visible = False
        self.advanced_button = ttk.Button(scenarios_step, text="Show advanced model settings", style="Secondary.TButton", command=self._toggle_advanced)
        self.advanced_button.grid(row=1, column=0, sticky="w", pady=(10, 3))
        self.advanced_frame = ttk.LabelFrame(scenarios_step, text="Advanced model settings", padding=14, style="Card.TLabelframe")
        self.advanced_frame.grid(row=2, column=0, sticky="ew", pady=(3, 8))
        advanced_fields = (
            ("Preparation (min)", "preparation_minutes", defaults.preparation_minutes),
            ("Optional daily overtime Mon–Fri (min)", "overtime_limit_minutes", defaults.overtime_limit_minutes),
            ("Loading (min)", "loading_minutes", defaults.loading_minutes),
            ("Transfer/dosing (min)", "transfer_minutes", defaults.transfer_minutes),
            ("Bagging (min)", "bagging_minutes", defaults.bagging_minutes),
            ("Cleaning (min)", "cleaning_minutes", defaults.cleaning_minutes),
            ("Loading workers", "loading_workers", defaults.loading_workers),
            ("Transfer workers", "transfer_workers", defaults.transfer_workers),
            ("Bagging workers", "bagging_workers", defaults.bagging_workers),
            ("Standard grinding limit", "standard_grinding_limit", defaults.standard_grinding_limit),
            ("Standard mixing limit", "standard_mixing_limit", defaults.standard_mixing_limit),
            ("Upgraded grinding limit", "upgraded_grinding_limit", defaults.upgraded_grinding_limit),
            ("Upgraded mixing limit", "upgraded_mixing_limit", defaults.upgraded_mixing_limit),
            ("Grinding-material delay probability", "material_delay_probability", defaults.material_delay_probability),
            ("Grinding-material delay minimum (min)", "material_delay_min_minutes", defaults.material_delay_min_minutes),
            ("Grinding-material delay maximum (min)", "material_delay_max_minutes", defaults.material_delay_max_minutes),
            ("Mixing-material delay probability", "mix_material_delay_probability", defaults.mix_material_delay_probability),
            ("Mixing-material delay minimum (min)", "mix_material_delay_min_minutes", defaults.mix_material_delay_min_minutes),
            ("Mixing-material delay maximum (min)", "mix_material_delay_max_minutes", defaults.mix_material_delay_max_minutes),
            ("Fatigue begins (min)", "fatigue_start_minutes", defaults.fatigue_start_minutes),
            ("Fatigue slowdown (%)", "fatigue_slowdown_percent", defaults.fatigue_slowdown_percent),
            ("Replications", "simulation_replications", defaults.simulation_replications),
            ("Confidence level (%): 90, 95 or 99", "confidence_level", defaults.confidence_level),
            ("Solver time limit per search (s)", "solver_time_limit_seconds", defaults.solver_time_limit_seconds),
        )
        for idx, item in enumerate(advanced_fields):
            self._field(self.advanced_frame, idx // 2, idx % 2, *item, width=11)
        ttk.Button(
            self.advanced_frame,
            text="Hide advanced model settings",
            style="Secondary.TButton",
            command=self._toggle_advanced,
        ).grid(row=(len(advanced_fields) + 1) // 2, column=0, columnspan=4, sticky="w", pady=(12, 0))
        self.advanced_frame.grid_remove()

        for name in (
            "expected_stoppages", "affected_operations", "disruption_probability",
        ):
            self.variables[name].trace_add("write", lambda *_args: self._refresh_failure_controls())
        for name in ("standard_grinding_limit", "standard_mixing_limit", "upgraded_grinding_limit", "upgraded_mixing_limit"):
            self.variables[name].trace_add("write", lambda *_args: self._refresh_capacity_labels())
        for name in ("grinder_count", "mixer_count"):
            self.variables[name].trace_add("write", lambda *_args: (self._render_product_rows(), self._refresh_setup_summary()))
        self.variables["workers"].trace_add("write", lambda *_args: self._refresh_setup_summary())
        self._refresh_capacity_labels()
        self._refresh_time_entry_help()
        self._refresh_failure_controls()
        self._refresh_setup_summary()
        products_step.columnconfigure(0, weight=1)
        plant_step.columnconfigure(0, weight=1)
        plant_step.columnconfigure(1, weight=1)
        scenarios_step.columnconfigure(0, weight=1)
        container.columnconfigure(0, weight=1)

    def _set_product_definitions(self, definitions):
        self.product_rows = []
        for product in definitions:
            row = {
                "name": self.tk.StringVar(value=product.name),
                "batches": self.tk.StringVar(value=str(product.batches)),
                "grind": self.tk.StringVar(value=str(product.grind_minutes)),
                "mix": self.tk.StringVar(value=str(product.mix_minutes)),
                "grinders": self.tk.StringVar(value=product.grinders),
                "mixers": self.tk.StringVar(value=product.mixers),
                "weekday_percentages": product.weekday_percentages,
                "dedicated_grinders": product.dedicated_grinders,
                "dedicated_mixers": product.dedicated_mixers,
            }
            row["batches"].trace_add("write", lambda *_args: (self._refresh_failure_controls(), self._refresh_setup_summary()))
            self.product_rows.append(row)
        self._render_product_rows()
        self._refresh_setup_summary()

    def _refresh_setup_summary(self):
        if not hasattr(self, "setup_summary_var"):
            return
        batches = 0
        for row in getattr(self, "product_rows", []):
            try:
                batches += int(row["batches"].get().strip())
            except (KeyError, ValueError):
                pass
        products = len(getattr(self, "product_rows", []))
        workers = self._machine_count("workers", 14)
        grinders = self._machine_count("grinder_count", 5)
        mixers = self._machine_count("mixer_count", 10)
        self.setup_summary_var.set(
            f"{products} products   •   {batches} weekly batches   •   {workers} workers available   •   {grinders} grinders   •   {mixers} mixers"
        )

    def _centre_dialog(self, dialog):
        """Place a dialogue over the dashboard rather than at a screen edge."""
        def place():
            if not dialog.winfo_exists():
                return
            dialog.update_idletasks()
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_width()) // 2)
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_height()) // 2)
            dialog.geometry(f"+{x}+{y}")
        place()
        dialog.after(100, place)

    def _render_product_rows(self):
        for child in self.product_grid.winfo_children():
            child.destroy()
        headings = ("Product", "Weekly batches", "Grinding min", "Mixing min", "Weekday plan", "Machine setup", "")
        for column, heading in enumerate(headings):
            self.ttk.Label(self.product_grid, text=heading, style="Card.TLabel").grid(
                row=0, column=column, sticky="w", padx=(0, 8), pady=(0, 5)
            )
        for row_index, row in enumerate(self.product_rows, 1):
            specs = (("name", 16), ("batches", 10), ("grind", 10), ("mix", 10))
            for column, (name, width) in enumerate(specs):
                self.ttk.Entry(self.product_grid, textvariable=row[name], width=width).grid(
                    row=row_index, column=column, sticky="ew", padx=(0, 8), pady=3
                )
            pattern_text = "Custom pattern" if row["weekday_percentages"] is not None else "Use plant pattern"
            self.ttk.Button(
                self.product_grid,
                text=pattern_text,
                style="Secondary.TButton",
                command=lambda index=row_index - 1: self._open_weekday_pattern_dialog(index),
            ).grid(row=row_index, column=4, sticky="w", padx=(0, 8), pady=3)
            dedication_text = "Dedicated machines" if row["dedicated_grinders"].strip() or row["dedicated_mixers"].strip() else "Configure machines"
            self.ttk.Button(
                self.product_grid,
                text=dedication_text,
                style="Secondary.TButton",
                command=lambda index=row_index - 1: self._open_machine_rules_dialog(index),
            ).grid(row=row_index, column=5, sticky="w", padx=(0, 8), pady=3)
            self.ttk.Button(
                self.product_grid,
                text="Remove",
                style="Secondary.TButton",
                command=lambda index=row_index - 1: self._remove_product(index),
            ).grid(row=row_index, column=6, sticky="w", pady=3)
        for column in range(7):
            self.product_grid.columnconfigure(column, weight=1 if column == 0 else 0)

    def _machine_count(self, key, fallback):
        try:
            return max(0, int(self.variables[key].get().strip()))
        except (AttributeError, KeyError, ValueError):
            return fallback

    @staticmethod
    def _machine_list_text(prefix, machines):
        return ", ".join(f"{prefix}{machine}" for machine in machines) if machines else "none"

    def _dedication_owners(self, key, maximum):
        owners = {}
        for candidate in self.product_rows:
            name = candidate["name"].get().strip() or "Unnamed product"
            for item in candidate[key].split(","):
                try:
                    machine = int(item.strip())
                except ValueError:
                    continue
                if 1 <= machine <= maximum:
                    owners[machine] = name
        return owners

    def _open_add_product_dialog(self):
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Add feed product")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = self.ttk.Frame(dialog, padding=18, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        fields = (
            ("Product name", "Product"),
            ("Weekly batches", "0"),
            ("Grinding time (min)", "30"),
            ("Mixing time (min)", "40"),
        )
        values = {}
        for index, (label, default) in enumerate(fields):
            self.ttk.Label(body, text=label, style="Card.TLabel").grid(row=index, column=0, sticky="w", padx=(0, 12), pady=4)
            values[label] = self.tk.StringVar(value=default)
            self.ttk.Entry(body, textvariable=values[label], width=25).grid(row=index, column=1, sticky="ew", pady=4)
        self.ttk.Label(
            body,
            text="After adding, the product uses the shared machine pool and the plant weekday pattern by default. You can refine both from its row whenever needed.",
            style="CardSub.TLabel",
            wraplength=410,
        ).grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=(10, 0))

        def add_product():
            try:
                name = values["Product name"].get().strip()
                if not name:
                    raise ValueError("Enter a product name.")
                if any(name.casefold() == item["name"].get().strip().casefold() for item in self.product_rows):
                    raise ValueError("Product names must be unique.")
                row = {
                    "name": self.tk.StringVar(value=name),
                    "batches": self.tk.StringVar(value=str(int(values["Weekly batches"].get()))),
                    "grind": self.tk.StringVar(value=str(int(values["Grinding time (min)"].get()))),
                    "mix": self.tk.StringVar(value=str(int(values["Mixing time (min)"].get()))),
                    "grinders": self.tk.StringVar(value="1"),
                    "mixers": self.tk.StringVar(value="1"),
                    "weekday_percentages": None,
                    "dedicated_grinders": "",
                    "dedicated_mixers": "",
                }
                row["batches"].trace_add("write", lambda *_args: (self._refresh_failure_controls(), self._refresh_setup_summary()))
                ProductDefinition(
                    row["name"].get(), int(row["batches"].get()), int(row["grind"].get()), int(row["mix"].get()),
                    row["grinders"].get(), row["mixers"].get(), row["weekday_percentages"],
                    row["dedicated_grinders"], row["dedicated_mixers"],
                )
            except ValueError as exc:
                from tkinter import messagebox
                messagebox.showerror("Check product details", str(exc), parent=dialog)
                return
            self.product_rows.append(row)
            self._render_product_rows()
            self._refresh_failure_controls()
            self._refresh_setup_summary()
            dialog.destroy()

        controls = self.ttk.Frame(body, style="Card.TFrame")
        controls.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="e", pady=(12, 0))
        self.ttk.Button(controls, text="Cancel", style="Secondary.TButton", command=dialog.destroy).pack(side="right")
        self.ttk.Button(controls, text="Add product", style="Primary.TButton", command=add_product).pack(side="right", padx=(0, 8))
        dialog.grab_set()
        self._centre_dialog(dialog)

    def _remove_product(self, index):
        from tkinter import messagebox
        if len(self.product_rows) == 1:
            messagebox.showinfo("Product required", "At least one product is required for a schedule.")
            return
        name = self.product_rows[index]["name"].get().strip() or "this product"
        if messagebox.askyesno("Remove product", f"Remove {name} from the current production setup?"):
            self.product_rows.pop(index)
            self._render_product_rows()
            self._refresh_failure_controls()
            self._refresh_setup_summary()

    def _open_weekday_pattern_dialog(self, index):
        row = self.product_rows[index]
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Weekday production pattern")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = self.ttk.Frame(dialog, padding=18, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        self.ttk.Label(body, text=f"{row['name'].get().strip() or 'Product'} weekday allocation", style="SectionTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        mode = self.tk.StringVar(value="custom" if row["weekday_percentages"] is not None else "plant")
        self.ttk.Radiobutton(body, text="Use the example weekday pattern", variable=mode, value="plant", style="Card.TRadiobutton").grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 2))
        self.ttk.Radiobutton(body, text="Enter a product-specific weekday pattern", variable=mode, value="custom", style="Card.TRadiobutton").grid(row=2, column=0, columnspan=2, sticky="w", pady=2)
        self.ttk.Label(body, text="The values shown are the current plant pattern or custom pattern. They are used only when the custom option is selected and must total 100%.", style="CardSub.TLabel", wraplength=390).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 6))
        if row["weekday_percentages"] is not None:
            existing = row["weekday_percentages"]
        else:
            product_name = row["name"].get().strip()
            plant_pattern = {
                day: model.OBSERVED_DAY_PROPORTIONS.get(day, {}).get(
                    product_name,
                    model.OVERALL_DAY_PROPORTIONS[day],
                )
                for day in DAYS
            }
            existing = tuple(100 * plant_pattern[day] for day in DAYS)
        values = {}
        percentage_entries = []
        for offset, (day, value) in enumerate(zip(DAYS, existing), 4):
            self.ttk.Label(body, text=f"{day} (%)", style="Card.TLabel").grid(row=offset, column=0, sticky="w", padx=(0, 12), pady=3)
            values[day] = self.tk.StringVar(value=f"{value:g}")
            entry = self.ttk.Entry(body, textvariable=values[day], width=12)
            entry.grid(row=offset, column=1, sticky="w", pady=3)
            percentage_entries.append(entry)

        def update_pattern_editing(*_args):
            state = "normal" if mode.get() == "custom" else "disabled"
            for entry in percentage_entries:
                entry.configure(state=state)

        mode.trace_add("write", update_pattern_editing)
        update_pattern_editing()

        def save_pattern():
            if mode.get() == "plant":
                row["weekday_percentages"] = None
            else:
                try:
                    pattern = tuple(float(values[day].get().strip()) for day in DAYS)
                except ValueError:
                    from tkinter import messagebox
                    messagebox.showerror("Check weekday pattern", "Enter numeric percentages for Monday to Friday.", parent=dialog)
                    return
                if any(value < 0 for value in pattern) or not math.isclose(sum(pattern), 100.0, abs_tol=0.01):
                    from tkinter import messagebox
                    messagebox.showerror("Check weekday pattern", "The weekday percentages must be non-negative and add up to 100%.", parent=dialog)
                    return
                row["weekday_percentages"] = pattern
            self._render_product_rows()
            dialog.destroy()

        controls = self.ttk.Frame(body, style="Card.TFrame")
        controls.grid(row=9, column=0, columnspan=2, sticky="e", pady=(12, 0))
        self.ttk.Button(controls, text="Cancel", style="Secondary.TButton", command=dialog.destroy).pack(side="right")
        self.ttk.Button(controls, text="Save pattern", style="Primary.TButton", command=save_pattern).pack(side="right", padx=(0, 8))
        dialog.grab_set()
        self._centre_dialog(dialog)

    def _open_machine_rules_dialog(self, index):
        row = self.product_rows[index]
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Dedicated-machine selection")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = self.ttk.Frame(dialog, padding=18, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        product_name = row["name"].get().strip() or "Product"
        self.ttk.Label(body, text=f"{product_name}: dedicate machines", style="SectionTitle.TLabel").grid(row=0, column=0, sticky="w")
        self.ttk.Label(
            body,
            text="Leave every box unticked to use the shared pool. Ticked machines are reserved only for this product; the other products automatically use the remaining shared machines.",
            style="CardSub.TLabel",
            wraplength=520,
        ).grid(row=1, column=0, sticky="w", pady=(4, 10))

        grinder_count = self._machine_count("grinder_count", 5)
        mixer_count = self._machine_count("mixer_count", 10)
        sections = (
            ("Grinders", "dedicated_grinders", grinder_count, "G"),
            ("Mixers", "dedicated_mixers", mixer_count, "M"),
        )
        selections = {}
        for section_index, (label, key, maximum, prefix) in enumerate(sections, 2):
            section = self.ttk.LabelFrame(body, text=label, padding=10, style="Card.TLabelframe")
            section.grid(row=section_index, column=0, sticky="ew", pady=(0, 8))
            owners = self._dedication_owners(key, maximum)
            current = set()
            for item in row[key].split(","):
                try:
                    current.add(int(item.strip()))
                except ValueError:
                    pass
            available = [machine for machine in range(1, maximum + 1) if owners.get(machine) in (None, product_name)]
            self.ttk.Label(
                section,
                text=f"Available to this product: {self._machine_list_text(prefix, available)}",
                style="CardSub.TLabel",
                wraplength=490,
            ).grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 5))
            selections[key] = {}
            for offset, machine in enumerate(range(1, maximum + 1), 1):
                owner = owners.get(machine)
                value = self.tk.BooleanVar(value=machine in current)
                selections[key][machine] = value
                text = f"{prefix}{machine}" if owner in (None, product_name) else f"{prefix}{machine} — {owner}"
                button = self.ttk.Checkbutton(section, text=text, variable=value, style="Card.TCheckbutton")
                button.grid(row=1 + (offset - 1) // 5, column=(offset - 1) % 5, sticky="w", padx=(0, 12), pady=2)
                if owner not in (None, product_name):
                    button.configure(state="disabled")

        def save_rules():
            previous_grinders = row["dedicated_grinders"]
            previous_mixers = row["dedicated_mixers"]
            row["dedicated_grinders"] = ",".join(
                str(machine) for machine, value in selections["dedicated_grinders"].items() if value.get()
            )
            row["dedicated_mixers"] = ",".join(
                str(machine) for machine, value in selections["dedicated_mixers"].items() if value.get()
            )
            try:
                # Validate the full rule set now, so a conflicting or unavailable
                # dedicated machine is caught in this dialogue rather than only
                # when the user later starts the analysis.
                definitions = self._read_product_definitions()
                grinders = int(self.variables["grinder_count"].get().strip())
                mixers = int(self.variables["mixer_count"].get().strip())
                candidate = DashboardInputs(
                    product_definitions=definitions,
                    grinder_count=grinders,
                    mixer_count=mixers,
                    cleanout_rules=self.cleanout_rules,
                    standard_grinding_limit=min(2, grinders),
                    upgraded_grinding_limit=min(3, grinders),
                    standard_mixing_limit=min(4, mixers),
                    upgraded_mixing_limit=min(6, mixers),
                )
                candidate.validate()
            except ValueError as exc:
                row["dedicated_grinders"] = previous_grinders
                row["dedicated_mixers"] = previous_mixers
                from tkinter import messagebox
                messagebox.showerror("Check machine rules", str(exc), parent=dialog)
                return
            self._render_product_rows()
            dialog.destroy()

        controls = self.ttk.Frame(body, style="Card.TFrame")
        controls.grid(row=4, column=0, sticky="e", pady=(8, 0))
        self.ttk.Button(controls, text="Cancel", style="Secondary.TButton", command=dialog.destroy).pack(side="right")
        self.ttk.Button(controls, text="Save dedication", style="Primary.TButton", command=save_rules).pack(side="right", padx=(0, 8))
        dialog.grab_set()
        self._centre_dialog(dialog)

    def _open_cleanout_rules_dialog(self):
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Product-transition cleanout rules")
        dialog.transient(self.root)
        dialog.geometry("570x650")
        body = self.ttk.Frame(dialog, padding=18, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        self.ttk.Label(body, text="Mixer cleanout between products", style="SectionTitle.TLabel").pack(anchor="w")
        self.ttk.Label(body, text="Enter the cleanout minutes required when the source product is immediately followed by the target product on the same mixer. Use 0 where no special cleanout is required.", style="CardSub.TLabel", wraplength=510).pack(anchor="w", pady=(4, 10))
        list_area = self.ttk.Frame(body, style="Card.TFrame")
        list_area.pack(fill="both", expand=True)
        canvas = self.tk.Canvas(list_area, background="white", highlightthickness=0)
        scrollbar = self.ttk.Scrollbar(list_area, orient="vertical", command=canvas.yview)
        rule_frame = self.ttk.Frame(canvas, style="Card.TFrame")
        window = canvas.create_window((0, 0), window=rule_frame, anchor="nw")
        rule_frame.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.ttk.Label(rule_frame, text="Transition", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 16), pady=(0, 4))
        self.ttk.Label(rule_frame, text="Cleanout minutes", style="Card.TLabel").grid(row=0, column=1, sticky="w", pady=(0, 4))
        values = {}
        names = [row["name"].get().strip() for row in self.product_rows if row["name"].get().strip()]
        for index, (source, target) in enumerate(
            ((source, target) for source in names for target in names if source != target),
            1,
        ):
            key = f"{source}|{target}"
            self.ttk.Label(rule_frame, text=f"{source} → {target}", style="Card.TLabel").grid(row=index, column=0, sticky="w", padx=(0, 16), pady=3)
            values[key] = self.tk.StringVar(value=str(self.cleanout_rules.get(key, 0)))
            self.ttk.Entry(rule_frame, textvariable=values[key], width=12).grid(row=index, column=1, sticky="w", pady=3)

        def save_rules():
            try:
                updated = {key: int(variable.get().strip()) for key, variable in values.items()}
            except ValueError:
                from tkinter import messagebox
                messagebox.showerror("Check cleanout rules", "Cleanout times must be whole numbers.", parent=dialog)
                return
            if any(value < 0 for value in updated.values()):
                from tkinter import messagebox
                messagebox.showerror("Check cleanout rules", "Cleanout times cannot be negative.", parent=dialog)
                return
            self.cleanout_rules = {key: value for key, value in updated.items() if value > 0}
            dialog.destroy()

        controls = self.ttk.Frame(body, style="Card.TFrame")
        controls.pack(fill="x", pady=(12, 0))
        self.ttk.Button(controls, text="Cancel", style="Secondary.TButton", command=dialog.destroy).pack(side="right")
        self.ttk.Button(controls, text="Save cleanout rules", style="Primary.TButton", command=save_rules).pack(side="right", padx=(0, 8))
        dialog.grab_set()
        self._centre_dialog(dialog)

    def _read_product_definitions(self) -> tuple[ProductDefinition, ...]:
        definitions = []
        for index, row in enumerate(self.product_rows, 1):
            name = row["name"].get().strip()
            try:
                definitions.append(ProductDefinition(
                    name=name,
                    batches=int(row["batches"].get().strip()),
                    grind_minutes=int(row["grind"].get().strip()),
                    mix_minutes=int(row["mix"].get().strip()),
                    grinders=row["grinders"].get().strip(),
                    mixers=row["mixers"].get().strip(),
                    weekday_percentages=row["weekday_percentages"],
                    dedicated_grinders=row["dedicated_grinders"],
                    dedicated_mixers=row["dedicated_mixers"],
                ))
            except ValueError as exc:
                raise ValueError(f"Product row {index}: batches and processing times must be whole numbers.") from exc
        return tuple(definitions)

    def _toggle_advanced(self):
        self.advanced_visible = not self.advanced_visible
        if self.advanced_visible:
            self.advanced_frame.grid()
            # The lower button remains visible after expansion; avoid a duplicate.
            self.advanced_button.grid_remove()
            self.root.after_idle(self._reveal_advanced_settings)
        else:
            self.advanced_frame.grid_remove()
            self.advanced_button.configure(text="Show advanced model settings")
            self.advanced_button.grid()

    def _reveal_advanced_settings(self):
        """Refresh the setup page and bring the newly opened settings into view."""
        if not self.advanced_visible or not hasattr(self, "setup_canvas"):
            return
        self.setup_container.update_idletasks()
        bounds = self.setup_canvas.bbox("all")
        if not bounds:
            return
        self.setup_canvas.configure(scrollregion=bounds)
        content_height = max(1, bounds[3] - bounds[1])
        target_y = max(
            0,
            self.advanced_frame.winfo_rooty() - self.setup_container.winfo_rooty() - 12,
        )
        self.setup_canvas.yview_moveto(min(1.0, target_y / content_height))

    def _refresh_capacity_labels(self):
        """Keep the visible choices aligned with the editable advanced settings."""
        if not hasattr(self, "current_capacity_label"):
            return
        try:
            standard_grinding = int(self.variables["standard_grinding_limit"].get())
            standard_mixing = int(self.variables["standard_mixing_limit"].get())
            proposed_grinding = int(self.variables["upgraded_grinding_limit"].get())
            proposed_mixing = int(self.variables["upgraded_mixing_limit"].get())
        except (KeyError, ValueError):
            self.current_capacity_label.set("Present capacity (enter valid limits below)")
            self.proposed_capacity_label.set("Proposed capacity scenario (enter valid limits below)")
            self.both_capacity_label.set("Both configurations (enter valid limits below)")
            return
        self.current_capacity_label.set(
            f"Present capacity ({standard_grinding} concurrent grinding / {standard_mixing} concurrent mixing)"
        )
        self.proposed_capacity_label.set(
            f"Proposed capacity scenario ({proposed_grinding} concurrent grinding / {proposed_mixing} concurrent mixing)"
        )
        self.both_capacity_label.set(
            f"Both configurations (Present {standard_grinding}/{standard_mixing} and Proposed {proposed_grinding}/{proposed_mixing})"
        )

    def _refresh_time_entry_help(self):
        if not hasattr(self, "time_entry_help_var"):
            return
        if self.time_format_var.get() == "12-hour":
            self.time_entry_help_var.set("Enter times such as 9:00 AM and 5:00 PM. Shift duration is calculated automatically; it excludes planned overtime.")
        else:
            self.time_entry_help_var.set("Enter times such as 09:00 and 17:00. Shift duration is calculated automatically; it excludes planned overtime.")

    def _set_time_format(self, selected_format):
        """Apply a format selected by the visible time-format controls."""
        self.time_format_var.set(selected_format)
        self._on_time_format_changed()

    def _on_time_format_changed(self):
        """Convert existing shift times so changing display format never leaves invalid input behind."""
        new_format = self.time_format_var.get()
        old_format = getattr(self, "_previous_time_format", new_format)
        if new_format != old_format:
            try:
                parser = DashboardInputs(time_format=old_format)
                start = parser._parse_clock_time(self.variables["shift_start_time"].get(), "Shift start time")
                end = parser._parse_clock_time(self.variables["shift_end_time"].get(), "Shift end time")

                def format_time(minutes):
                    hour, minute = divmod(minutes, 60)
                    if new_format == "24-hour":
                        return f"{hour:02d}:{minute:02d}"
                    suffix = "AM" if hour < 12 else "PM"
                    return f"{hour % 12 or 12}:{minute:02d} {suffix}"

                self.variables["shift_start_time"].set(format_time(start))
                self.variables["shift_end_time"].set(format_time(end))
            except ValueError:
                # Preserve an unfinished manual value and let normal validation identify it.
                pass
        self._previous_time_format = new_format
        self._refresh_time_entry_help()

    def _refresh_failure_controls(self):
        if not hasattr(self, "failure_fields"):
            return
        for widgets in self.failure_fields.values():
            for widget in widgets:
                widget.grid_remove()
        equipment_selected = self.disruption_vars["use_bearing_failure"].get()
        self.failure_combo.configure(state="readonly" if equipment_selected else "disabled")
        for widget in self.repair_widgets:
            if equipment_selected:
                widget.grid()
            else:
                widget.grid_remove()
        if not equipment_selected:
            self.failure_explanation_var.set("Equipment-stoppage simulation is off. No stoppage frequency is used.")
            return
        mode = self.failure_modes.get(self.failure_mode_var.get(), "expected_stoppages")
        if mode == "expected_stoppages":
            names = ("expected_stoppages",)
        elif mode == "one_every_n_operations":
            names = ("affected_operations",)
        elif mode == "custom_probability":
            names = ("disruption_probability",)
        else:
            names = ()
        for name in names:
            for widget in self.failure_fields[name]:
                widget.grid()
        try:
            expected = float(self.variables["expected_stoppages"].get())
            affected = int(self.variables["affected_operations"].get())
            custom = float(self.variables["disruption_probability"].get())
            if mode == "expected_stoppages":
                batches = sum(int(row["batches"].get()) for row in self.product_rows)
                opportunities = max(1, batches * 2)
                probability = min(1.0, expected / opportunities)
                explanation = (
                    f"Current workload: {batches} batches and {opportunities} equipment-stage opportunities "
                    f"(grinding and mixing). {expected:g} expected stoppage(s) per production week gives "
                    f"{probability:.2%} per opportunity."
                )
            elif mode == "one_every_n_operations":
                probability = 1.0 / affected
                explanation = f"Calculated scenario probability: {probability:.1%} per affected operation (one stoppage every {affected} operations)."
            elif mode == "custom_probability":
                explanation = f"Measured probability entered: {custom:.1%}. Use this option only when maintenance records support the value."
            else:
                probability = {"low_scenario": 0.01, "moderate_scenario": 0.05, "severe_scenario": 0.15}[mode]
                explanation = f"Analytical planning scenario: {probability:.0%} per affected operation. This is not presented as the firm's observed failure rate."
            self.failure_explanation_var.set(explanation + " The value is used only for simulation testing.")
        except (ValueError, ZeroDivisionError):
            self.failure_explanation_var.set("Enter valid positive values to calculate the simulation frequency.")

    def _build_dashboard(self):
        ttk = self.ttk
        heading = self._page_intro(
            self.dashboard_tab,
            "Schedule performance overview",
            "Start with the planned result, then use the charts to identify the latest finish and the resources driving the schedule.",
            grid={"row": 0, "column": 0, "columnspan": 3, "sticky": "ew", "padx": 5, "pady": (0, 8)},
        )
        self.result_configuration_var = self.tk.StringVar(value="Run the model to generate results")
        ttk.Label(heading, textvariable=self.result_configuration_var, style="CardSub.TLabel").pack(anchor="w", pady=(8, 0))
        self.kpi_vars = {name: self.tk.StringVar(value="-") for name in (
            "batches", "status", "overtime", "finish", "bottleneck", "risk"
        )}
        labels = (
            ("batches", "Batches"), ("status", "Schedule"), ("overtime", "Planned overtime"),
            ("finish", "Latest daily finish"), ("bottleneck", "Model bottleneck"),
            ("risk", "Schedule verification"),
        )
        for index, (name, caption) in enumerate(labels):
            frame = ttk.Frame(self.dashboard_tab, padding=(14, 10), style="Card.TFrame", relief="solid", borderwidth=1)
            frame.grid(row=1 + index // 3, column=index % 3, sticky="nsew", padx=5, pady=5)
            ttk.Label(frame, text=caption.upper(), style="KPICaption.TLabel").pack(anchor="w")
            ttk.Label(frame, textvariable=self.kpi_vars[name], style="KPIValue.TLabel", justify="left").pack(anchor="w", pady=(4, 0))
        self.chart = self.tk.Canvas(self.dashboard_tab, height=300, background="white", highlightthickness=1, highlightbackground="#D9D9D9")
        self.chart.grid(row=3, column=0, columnspan=2, sticky="nsew", padx=5, pady=(12, 5))
        self.resource_chart = self.tk.Canvas(self.dashboard_tab, height=300, background="white", highlightthickness=1, highlightbackground="#D9D9D9")
        self.resource_chart.grid(row=3, column=2, sticky="nsew", padx=5, pady=(12, 5))
        for column in range(3):
            self.dashboard_tab.columnconfigure(column, weight=1)
        self.dashboard_tab.rowconfigure(3, weight=1)

    def _build_simulation(self):
        ttk = self.ttk
        self.simulation_page_canvas = self.tk.Canvas(
            self.simulation_tab,
            background="#F4F7FB",
            highlightthickness=0,
        )
        simulation_scroll = ttk.Scrollbar(
            self.simulation_tab,
            orient="vertical",
            command=self.simulation_page_canvas.yview,
        )
        self.simulation_page_canvas.configure(yscrollcommand=simulation_scroll.set)
        self.simulation_page_canvas.pack(side="left", fill="both", expand=True)
        simulation_scroll.pack(side="right", fill="y")
        simulation_body = ttk.Frame(self.simulation_page_canvas, style="App.TFrame")
        simulation_window = self.simulation_page_canvas.create_window((0, 0), window=simulation_body, anchor="nw")
        simulation_body.bind(
            "<Configure>",
            lambda _event: self.simulation_page_canvas.configure(
                scrollregion=self.simulation_page_canvas.bbox("all")
            ),
        )
        self.simulation_page_canvas.bind(
            "<Configure>",
            lambda event: self.simulation_page_canvas.itemconfigure(simulation_window, width=event.width),
        )

        heading = ttk.Frame(simulation_body, style="App.TFrame")
        heading.pack(fill="x", pady=(0, 10))
        ttk.Label(heading, text="Planned schedule versus disruption simulation", style="SectionTitle.TLabel").pack(anchor="w")
        ttk.Label(
            heading,
            text="The planned schedule is compared with the mean and 95th-percentile completion obtained from the selected disruption replications.",
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(2, 0))
        self.simulation_vars = {name: self.tk.StringVar(value="-") for name in (
            "scenario", "planned", "mean", "p95", "completed", "risk"
        )}
        self.simulation_interval_vars = {name: self.tk.StringVar(value="") for name in ("mean", "risk")}
        captions = (
            ("scenario", "Scenario tested"), ("planned", "Baseline planned completion"),
            ("mean", "Mean finish (working-time equivalent)"), ("p95", "Simulated 95th-percentile finish"),
            ("completed", "Mean batches completed by cutoff"), ("risk", "Runs beyond Friday cutoff"),
        )
        cards = ttk.Frame(simulation_body, style="App.TFrame")
        cards.pack(fill="x")
        for index, (name, caption) in enumerate(captions):
            card = ttk.Frame(cards, padding=(14, 10), style="Card.TFrame", relief="solid", borderwidth=1)
            card.grid(row=index // 3, column=index % 3, sticky="nsew", padx=5, pady=5)
            ttk.Label(card, text=caption.upper(), style="KPICaption.TLabel").pack(anchor="w")
            ttk.Label(
                card,
                textvariable=self.simulation_vars[name],
                style="KPICompact.TLabel" if name == "scenario" else "KPIValue.TLabel",
                wraplength=300,
                justify="left",
            ).pack(anchor="w", pady=(4, 0))
            if name in self.simulation_interval_vars:
                ttk.Label(card, textvariable=self.simulation_interval_vars[name],
                          style="CardSub.TLabel", wraplength=380, justify="left").pack(anchor="w", pady=(8, 0))
        for column in range(3):
            cards.columnconfigure(column, weight=1)
        ttk.Label(
            simulation_body,
            text=("The simulated 95th-percentile finish is a cautious planning time: approximately 95% of "
                  "simulated finishes are at or before it. It is separate from the confidence intervals below."),
            style="Sub.TLabel", wraplength=1100, justify="left",
        ).pack(anchor="w", padx=5, pady=(5, 0))
        self.simulation_comparison_chart = self.tk.Canvas(
            simulation_body,
            height=250,
            background="white",
            highlightthickness=1,
            highlightbackground="#D9D9D9",
        )
        self.simulation_comparison_chart.pack(fill="x", pady=(12, 8))
        insight_box = ttk.LabelFrame(
            simulation_body,
            text="Daily baseline-versus-disrupted comparison and interpretation",
            padding=12,
            style="Card.TLabelframe",
        )
        insight_box.pack(fill="x")
        insight_box.columnconfigure(0, weight=1)
        self.simulation_note_var = self.tk.StringVar(value="Run the model to generate an interpretation.")
        self.simulation_note_label = ttk.Label(
            insight_box,
            textvariable=self.simulation_note_var,
            style="Card.TLabel",
            wraplength=1100,
            justify="left",
        )
        self.simulation_note_label.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(
            insight_box,
            text="Read full interpretation",
            style="Secondary.TButton",
            command=self._show_simulation_interpretation,
        ).grid(row=2, column=0, sticky="e", pady=(8, 0))
        self.simulation_full_interpretation = "Run the model to generate an interpretation."
        insight_box.bind(
            "<Configure>",
            lambda event: self.simulation_note_label.configure(wraplength=max(420, event.width - 30)),
        )
        self.simulation_daily_tree = ttk.Treeview(
            insight_box,
            columns=("day", "baseline", "overtime", "typical", "p95", "spillover"),
            show="headings",
            height=5,
        )
        for column, heading, width in (
            ("day", "Day", 75),
            ("baseline", "Baseline finish", 125),
            ("overtime", "Baseline OT", 85),
            ("typical", "Typical finish (median)", 160),
            ("p95", "95th-percentile finish", 160),
            ("spillover", "Beyond normal close", 135),
        ):
            self.simulation_daily_tree.heading(column, text=heading)
            self.simulation_daily_tree.column(column, width=width, anchor="center")
        self.simulation_daily_tree.grid(row=0, column=0, sticky="ew")

        def scroll_simulation(event):
            units = -1 if event.delta > 0 else 1
            self.simulation_page_canvas.yview_scroll(units, "units")

        def bind_scroll_recursively(widget):
            widget.bind("<MouseWheel>", scroll_simulation, add="+")
            for child in widget.winfo_children():
                bind_scroll_recursively(child)

        bind_scroll_recursively(simulation_body)

    def _build_schedule(self):
        ttk = self.ttk
        self.day_notebook = ttk.Notebook(self.schedule_tab)
        self.day_notebook.pack(fill="both", expand=True)
        self.schedule_trees = {}
        self.gantt_canvases = {}
        self.gantt_preview_vars = {}
        self.schedule_splits = {}
        columns = ("batch", "product", "grinder", "mixer", "loading", "grinding", "transfer", "mixing", "bagging")
        headings = ("Batch", "Product", "Grinder", "Mixer", "Loading", "Grinding", "Transfer", "Mixing", "Bagging")
        widths = (95, 80, 65, 55, 125, 125, 125, 125, 125)
        for day in DAYS:
            page = ttk.Frame(self.day_notebook, padding=8)
            self.day_notebook.add(page, text=day)
            self._page_intro(
                page,
                f"{day} production plan",
                "Use the timeline to see the production sequence. The table below provides the exact batch-by-batch times and assigned resources.",
                pady=(0, 8),
            )
            gantt_controls = ttk.Frame(page)
            gantt_controls.pack(fill="x", pady=(0, 3))
            preview_var = self.tk.StringVar(value="Run the model to view every scheduled batch.")
            ttk.Label(gantt_controls, textvariable=preview_var, style="Sub.TLabel").pack(side="left")
            ttk.Button(gantt_controls, text="Open full-screen Gantt", style="Secondary.TButton", command=lambda day_name=day: self._open_full_gantt(day_name)).pack(side="right")
            ttk.Button(gantt_controls, text="Open full-screen schedule", style="Secondary.TButton", command=lambda day_name=day: self._open_full_schedule(day_name)).pack(side="right", padx=(0, 6))
            self.gantt_preview_vars[day] = preview_var
            ttk.Label(gantt_controls, text="Timeline and detailed schedule are shown equally below.", style="Sub.TLabel").pack(side="right", padx=(0, 12))
            schedule_split = ttk.Panedwindow(page, orient="vertical")
            schedule_split.pack(fill="both", expand=True)
            gantt_frame = ttk.Frame(schedule_split, height=340)
            schedule_split.add(gantt_frame, weight=3)
            canvas = self.tk.Canvas(gantt_frame, height=330, background="white", highlightthickness=1, highlightbackground="#D9D9D9")
            gantt_y_scroll = ttk.Scrollbar(gantt_frame, orient="vertical", command=canvas.yview)
            gantt_x_scroll = ttk.Scrollbar(gantt_frame, orient="horizontal", command=canvas.xview)
            canvas.configure(yscrollcommand=gantt_y_scroll.set, xscrollcommand=gantt_x_scroll.set)
            canvas.bind(
                "<MouseWheel>",
                lambda event, target=canvas: target.yview_scroll(-1 * int(event.delta / 120), "units"),
            )
            canvas.bind(
                "<Shift-MouseWheel>",
                lambda event, target=canvas: target.xview_scroll(-1 * int(event.delta / 120), "units"),
            )
            canvas.grid(row=0, column=0, sticky="nsew")
            gantt_y_scroll.grid(row=0, column=1, sticky="ns")
            gantt_x_scroll.grid(row=1, column=0, sticky="ew")
            gantt_frame.rowconfigure(0, weight=1)
            gantt_frame.columnconfigure(0, weight=1)
            self.gantt_canvases[day] = canvas
            table_frame = ttk.Frame(schedule_split)
            schedule_split.add(table_frame, weight=2)
            tree = ttk.Treeview(table_frame, columns=columns, show="headings")
            for column, heading, width in zip(columns, headings, widths):
                tree.heading(column, text=heading)
                tree.column(column, width=width, anchor="center")
            y_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
            x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=tree.xview)
            tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
            tree.grid(row=0, column=0, sticky="nsew")
            y_scroll.grid(row=0, column=1, sticky="ns")
            x_scroll.grid(row=1, column=0, sticky="ew")
            table_frame.rowconfigure(0, weight=1)
            table_frame.columnconfigure(0, weight=1)
            self.schedule_trees[day] = tree
            self.schedule_splits[day] = schedule_split
            page.after(120, lambda day_name=day: self._resize_schedule_view(day_name, "balanced"))

    def _resize_schedule_view(self, day, preference):
        """Give the Gantt or detailed table an explicit, dependable share of space."""
        split = self.schedule_splits.get(day)
        if split is None:
            return
        split.update_idletasks()
        height = split.winfo_height()
        if height < 100:
            self.root.after(100, lambda: self._resize_schedule_view(day, preference))
            return
        fractions = {"table": 0.30, "balanced": 0.55, "gantt": 0.72}
        position = max(150, min(height - 150, int(height * fractions[preference])))
        split.sashpos(0, position)

    def _build_capacity(self):
        ttk = self.ttk
        self._page_intro(
            self.capacity_tab,
            "Capacity explorer",
            "Find a feasible no-overtime workload using a local search. Larger workloads may not be tested, so the result is not necessarily the maximum. The search uses the configuration scope selected on Setup.",
        )
        controls = ttk.Frame(self.capacity_tab)
        controls.pack(fill="x")
        self.capacity_button = ttk.Button(controls, text="Run capacity search", command=self.start_capacity)
        self.capacity_button.pack(side="left")
        self.capacity_status_var = self.tk.StringVar(value="No capacity search has been run.")
        ttk.Label(controls, textvariable=self.capacity_status_var).pack(side="left", padx=12)
        self.capacity_basis_var = self.tk.StringVar(value="The search uses the quantities, product mix, workforce, machine eligibility and capacity limits entered on Setup.")
        ttk.Label(self.capacity_tab, textvariable=self.capacity_basis_var, wraplength=1050, style="Sub.TLabel").pack(fill="x", pady=(8, 0))
        self.capacity_summary_frame = ttk.Frame(self.capacity_tab, style="App.TFrame")
        self.capacity_summary_frame.pack(fill="x", pady=(10, 0))
        self.capacity_cards = {}
        for configuration in ("Present capacity", "Proposed capacity scenario"):
            card = ttk.Frame(self.capacity_summary_frame, padding=(16, 11), style="Card.TFrame", relief="solid", borderwidth=1)
            title_var = self.tk.StringVar(value=configuration)
            value_var = self.tk.StringVar(value="Not tested")
            ttk.Label(card, textvariable=title_var, style="KPICaption.TLabel").pack(anchor="w")
            ttk.Label(card, textvariable=value_var, style="KPIValue.TLabel").pack(anchor="w", pady=(3, 0))
            self.capacity_cards[configuration] = (card, value_var)
        self.capacity_chart = self.tk.Canvas(self.capacity_tab, height=300, background="white", highlightthickness=1, highlightbackground="#D9D9D9")
        self.capacity_chart.pack(fill="both", expand=True, pady=12)
        self.capacity_text = self.tk.Text(self.capacity_tab, height=7, wrap="word", state="disabled", font=("Segoe UI", 10))
        self.capacity_text.pack(fill="x")

    def _build_sensitivity(self):
        ttk = self.ttk
        self._page_intro(
            self.sensitivity_tab,
            "Workforce sensitivity",
            "Test how many workers are needed at the same time to finish within the selected working hours. When overtime is allowed, the analysis also shows the overtime found.",
        )
        controls = ttk.Frame(self.sensitivity_tab)
        controls.pack(fill="x", pady=(0, 8))
        self.minimum_workers_var = self.tk.StringVar(value="4")
        self.maximum_workers_var = self.tk.StringVar(value="14")
        self.stop_zero_var = self.tk.BooleanVar(value=True)
        ttk.Label(controls, text="Minimum available at once").pack(side="left")
        ttk.Entry(controls, textvariable=self.minimum_workers_var, width=5).pack(side="left", padx=(5, 12))
        ttk.Label(controls, text="Maximum available at once").pack(side="left")
        ttk.Entry(controls, textvariable=self.maximum_workers_var, width=5).pack(side="left", padx=(5, 12))
        ttk.Checkbutton(
            controls,
            text="Stop early when overtime is zero or unchanged",
            variable=self.stop_zero_var,
        ).pack(side="left", padx=8)
        self.sensitivity_button = ttk.Button(controls, text="Run workforce sensitivity", command=self.start_sensitivity)
        self.sensitivity_button.pack(side="right")
        note = (
            "Workers are those available at the same time, not a staffing recommendation. With early stopping, the comparison stops at zero overtime or when two consecutive worker levels have the same overtime. "
            "Results show schedules found within the search limit, not necessarily the least possible overtime. Unresolved means no conclusion was reached within that limit. See the user guide for details."
        )
        ttk.Label(self.sensitivity_tab, text=note, wraplength=1050, style="Sub.TLabel").pack(fill="x", pady=(0, 8))
        self.sensitivity_chart = self.tk.Canvas(self.sensitivity_tab, height=240, background="white", highlightthickness=1, highlightbackground="#D9D9D9")
        self.sensitivity_chart.pack(fill="x", pady=(0, 10))
        columns = ("workers", "solver", "status", "overtime", "seconds")
        self.sensitivity_tables = {}
        self.sensitivity_frames = {}
        tables = ttk.Frame(self.sensitivity_tab)
        tables.pack(fill="both", expand=True)
        for index, configuration in enumerate(("Present capacity", "Proposed capacity scenario")):
            frame = ttk.LabelFrame(tables, text=configuration, padding=6, style="Card.TLabelframe")
            frame.grid(row=0, column=index, sticky="nsew", padx=(0, 14) if index == 0 else (14, 0))
            tree = ttk.Treeview(frame, columns=columns, show="headings", height=8)
            for column, heading, width in (
                ("workers", "Available at once", 120),
            ("solver", "Solver", 90), ("status", "Schedule", 230),
            ("overtime", "Planned OT (min)", 125), ("seconds", "Solve seconds", 100),
            ):
                tree.heading(column, text=heading)
                tree.column(column, width=width, anchor="center")
            tree.pack(fill="both", expand=True)
            key = "Standard" if index == 0 else "Upgraded"
            self.sensitivity_tables[key] = tree
            self.sensitivity_frames[key] = frame
        tables.columnconfigure(0, weight=1)
        tables.columnconfigure(1, weight=1)

    def _build_log(self):
        self._page_intro(
            self.log_tab,
            "Run log",
            "A time-ordered record of scheduling, simulation and optional-analysis messages for the current session.",
        )
        self.log_text = self.tk.Text(self.log_tab, wrap="word", state="disabled", font=("Consolas", 10))
        self.log_text.pack(fill="both", expand=True)

    def log(self, message):
        self.root.after(0, self._append_log, message)

    def _append_log(self, message):
        self.status_var.set(message)
        if self.busy_dialog is not None and self.busy_dialog.winfo_exists():
            self.busy_message_var.set(message)
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _show_busy_dialog(self, title="Solving schedule"):
        if self.busy_dialog is not None and self.busy_dialog.winfo_exists():
            return
        dialog = self.tk.Toplevel(self.root)
        dialog.title(title)
        dialog.geometry("470x215")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.protocol("WM_DELETE_WINDOW", dialog.withdraw)
        body = self.ttk.Frame(dialog, padding=22, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        self.ttk.Label(body, text=title, style="SectionTitle.TLabel").pack(anchor="w")
        self.ttk.Label(body, textvariable=self.busy_message_var, style="CardSub.TLabel", wraplength=420).pack(anchor="w", pady=(8, 14))
        progress = self.ttk.Progressbar(body, mode="indeterminate", length=420)
        progress.pack(fill="x")
        progress.start(12)
        self.ttk.Button(
            body,
            text="Continue viewing the dashboard",
            style="Secondary.TButton",
            command=dialog.withdraw,
        ).pack(anchor="e", pady=(12, 0))
        self.busy_dialog = dialog
        self.busy_progress = progress
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_width()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")

    def _close_busy_dialog(self):
        if self.busy_dialog is not None and self.busy_dialog.winfo_exists():
            self.busy_dialog.destroy()
        self.busy_dialog = None

    def _read_inputs(self) -> DashboardInputs:
        defaults = DashboardInputs()
        values = {}
        for entry in self.entry_widgets.values():
            entry.configure(style="TEntry")
        for name, variable in self.variables.items():
            default = getattr(defaults, name)
            raw = variable.get().strip()
            label = name.replace("_", " ").replace("mins", "minutes").title()
            if raw == "":
                self._mark_input_error(name)
                raise ValueError(f"{label}: enter a value before running the model.")
            try:
                if isinstance(default, float):
                    values[name] = float(raw)
                elif isinstance(default, int):
                    values[name] = int(raw)
                else:
                    values[name] = raw
            except ValueError as exc:
                self._mark_input_error(name)
                expected = "a whole number" if isinstance(default, int) else "a numeric value"
                raise ValueError(f"{label}: '{raw}' is not valid. Enter {expected}.") from exc
        values["use_upgraded_capacity"] = self.capacity_scope_var.get() == "proposed"
        values.update({name: variable.get() for name, variable in self.disruption_vars.items()})
        values["failure_input_mode"] = self.failure_modes.get(
            self.failure_mode_var.get(), self.failure_mode_var.get()
        )
        values["time_format"] = self.time_format_var.get()
        values["product_definitions"] = self._read_product_definitions()
        values["cleanout_rules"] = dict(self.cleanout_rules)
        # The planner enters working hours rather than calculating a duration.
        provisional = DashboardInputs(**values)
        values["shift_minutes"] = provisional.shift_duration_minutes()
        return DashboardInputs(**values)

    def _mark_input_error(self, name):
        entry = self.entry_widgets.get(name)
        if entry is not None:
            entry.configure(style="Error.TEntry")
            entry.focus_set()

    def reset_defaults(self):
        from tkinter import messagebox
        if not messagebox.askyesno(
            "Restore fictional example defaults?",
            "This replaces the current unsaved input values with the fictional example defaults. Saved setups are not deleted.\n\nContinue?",
            parent=self.root,
        ):
            return
        defaults = DashboardInputs()
        for name, variable in self.variables.items():
            variable.set(str(getattr(defaults, name)))
        self.capacity_scope_var.set("proposed" if defaults.use_upgraded_capacity else "current")
        self.auto_capacity_var.set(False)
        self.auto_workforce_var.set(False)
        for name, variable in self.disruption_vars.items():
            variable.set(getattr(defaults, name))
        self.failure_mode_var.set(
            next(label for label, mode in self.failure_modes.items() if mode == defaults.failure_input_mode)
        )
        self.time_format_var.set(defaults.time_format)
        self._previous_time_format = defaults.time_format
        self._set_product_definitions(defaults.product_definitions)
        self.cleanout_rules = dict(defaults.cleanout_rules)
        self._refresh_capacity_labels()
        self._refresh_time_entry_help()
        self._refresh_failure_controls()
        self.status_var.set("Default fictional example values restored.")

    @staticmethod
    def _setup_directory() -> Path:
        directory = _data_directory() / "saved_setups"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @staticmethod
    def _report_setup_payloads() -> list[dict]:
        """Built-in demonstrations; user-saved setups remain separate."""
        base = DashboardInputs()

        def make_case(
            order,
            name,
            mix,
            *,
            workers=12,
            capacity_scope="current",
            material_delay=False,
            worker_fatigue=False,
            equipment_stoppage=False,
            failure_mode="expected_stoppages",
            overtime_minutes=0,
            synthetic_short_shift=False,
        ):
            products = tuple(
                replace(product, batches=mix[product.name])
                for product in base.product_definitions
            )
            inputs = replace(
                base,
                product_definitions=products,
                workers=workers,
                use_upgraded_capacity=capacity_scope == "proposed",
                use_material_delay=material_delay,
                use_worker_fatigue=worker_fatigue,
                use_bearing_failure=equipment_stoppage,
                failure_input_mode=failure_mode,
                overtime_limit_minutes=overtime_minutes,
            )
            if material_delay:
                inputs = replace(inputs, material_delay_probability=0.20,
                                 material_delay_min_minutes=5, material_delay_max_minutes=15,
                                 mix_material_delay_probability=0.20,
                                 mix_material_delay_min_minutes=5, mix_material_delay_max_minutes=15)
            if synthetic_short_shift:
                inputs = replace(
                    inputs,
                    product_definitions=(ProductDefinition('Layer', 2, 30, 40, '1', '1', (0, 0, 0, 100, 0)),),
                    grinder_count=1, mixer_count=1,
                    standard_grinding_limit=1, standard_mixing_limit=1,
                    upgraded_grinding_limit=1, upgraded_mixing_limit=1,
                    shift_end_time='10:45 AM', shift_minutes=105, cleanout_rules={},
                )
            return {
                "name": name,
                "saved_at": "Built-in test case",
                "built_in": True,
                "display_order": order,
                "inputs": asdict(inputs),
                "capacity_scope": capacity_scope,
                "auto_capacity": order == 7,
                "auto_workforce": order == 6,
                "workforce_minimum": "4",
                "workforce_maximum": str(workers),
                "stop_at_zero_overtime": True,
            }

        representative = {"Starter": 5, "Grower": 10, "Layer": 15, "Breeder": 10}
        return [
            make_case(
                1, "01 Baseline: compare present and proposed capacity", representative,
                capacity_scope="both",
            ),
            make_case(
                2, "02 Material delay: grinding and mixing", representative,
                capacity_scope="both", material_delay=True,
            ),
            make_case(
                3, "03 Worker-fatigue simulation", representative, worker_fatigue=True,
            ),
            make_case(
                4, "04 Equipment stoppage: one expected per week", representative,
                equipment_stoppage=True,
            ),
            make_case(
                5, "05 Combined disruption simulation", representative,
                capacity_scope="both", material_delay=True, worker_fatigue=True, equipment_stoppage=True,
            ),
            make_case(
                6, "06 Workforce sensitivity: compare both capacities", representative,
                capacity_scope="both",
            ),
            make_case(
                7, "07 Capacity search: compare both capacities", representative,
                capacity_scope="both",
            ),
            make_case(
                8, "08 Optional overtime: synthetic short-shift test", representative,
                overtime_minutes=60, synthetic_short_shift=True,
            ),
            make_case(
                9, "09 Carryover risk: fictional workload and analytical 5% stoppage", 
                {"Starter": 6, "Grower": 12, "Layer": 18, "Breeder": 12},
                equipment_stoppage=True, failure_mode="moderate_scenario",
            ),
        ]

    @staticmethod
    def _setup_filename(name: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9 _-]", "", name).strip()
        safe = re.sub(r"[ _]+", "_", safe)
        if not safe:
            raise ValueError("Use at least one letter or number in the setup name.")
        return f"{safe}.json"

    def save_setup(self):
        from tkinter import messagebox, simpledialog
        if self.busy_dialog is not None and self.busy_dialog.winfo_exists():
            messagebox.showinfo("Analysis in progress", "Wait for the current analysis to finish before saving a setup.", parent=self.root)
            return
        try:
            inputs = self._read_inputs()
            inputs.validate()
        except ValueError as exc:
            messagebox.showerror("Cannot save setup", f"Correct this before saving:\n\n{exc}")
            return
        name = simpledialog.askstring(
            "Save named setup",
            "Give this setup a clear name (for example, Present capacity – November):",
            parent=self.root,
        )
        if name is None:
            return
        try:
            filename = self._setup_filename(name)
        except ValueError as exc:
            messagebox.showerror("Check setup name", str(exc), parent=self.root)
            return
        destination = self._setup_directory() / filename
        if destination.exists() and not messagebox.askyesno(
            "Replace saved setup?",
            f"A setup named '{name.strip()}' already exists. Replace it?",
            parent=self.root,
        ):
            return
        payload = {
            "name": name.strip(),
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "inputs": asdict(inputs),
            "capacity_scope": self.capacity_scope_var.get(),
            "auto_capacity": self.auto_capacity_var.get(),
            "auto_workforce": self.auto_workforce_var.get(),
            "workforce_minimum": self.minimum_workers_var.get(),
            "workforce_maximum": self.maximum_workers_var.get(),
            "stop_at_zero_overtime": self.stop_zero_var.get(),
        }
        try:
            destination.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Could not save setup", str(exc), parent=self.root)
            return
        self.status_var.set(f"Saved setup: {name.strip()}")
        messagebox.showinfo("Setup saved", f"'{name.strip()}' is now available in Load setup.", parent=self.root)

    def _apply_saved_setup(self, payload: dict):
        raw_inputs = payload.get("inputs")
        if not isinstance(raw_inputs, dict):
            raise ValueError("This file does not contain a valid dashboard setup.")
        raw_products = raw_inputs.get("product_definitions")
        if not isinstance(raw_products, (list, tuple)):
            raise ValueError("This setup does not contain product definitions.")
        products = []
        for item in raw_products:
            if not isinstance(item, dict):
                raise ValueError("One or more saved product definitions are invalid.")
            weekday = item.get("weekday_percentages")
            products.append(ProductDefinition(
                name=str(item.get("name", "")),
                batches=int(item.get("batches", 0)),
                grind_minutes=int(item.get("grind_minutes", 0)),
                mix_minutes=int(item.get("mix_minutes", 0)),
                grinders=str(item.get("grinders", "1")),
                mixers=str(item.get("mixers", "1")),
                weekday_percentages=tuple(weekday) if weekday is not None else None,
                dedicated_grinders=str(item.get("dedicated_grinders", "")),
                dedicated_mixers=str(item.get("dedicated_mixers", "")),
            ))
        raw_inputs = dict(raw_inputs)
        # Older setup files may contain the removed manual capacity bound.
        raw_inputs.pop('capacity_upper_bound', None)
        raw_inputs["product_definitions"] = tuple(products)
        raw_inputs["cleanout_rules"] = {
            str(key): int(value) for key, value in raw_inputs.get("cleanout_rules", {}).items()
        }
        inputs = DashboardInputs(**raw_inputs)
        inputs.validate()
        for name, variable in self.variables.items():
            variable.set(str(getattr(inputs, name)))
        self.capacity_scope_var.set(payload.get("capacity_scope", "proposed" if inputs.use_upgraded_capacity else "current"))
        self.auto_capacity_var.set(bool(payload.get("auto_capacity", False)))
        self.auto_workforce_var.set(bool(payload.get("auto_workforce", False)))
        self.minimum_workers_var.set(str(payload.get("workforce_minimum", "4")))
        self.maximum_workers_var.set(str(payload.get("workforce_maximum", str(inputs.workers))))
        self.stop_zero_var.set(bool(payload.get("stop_at_zero_overtime", True)))
        for name, variable in self.disruption_vars.items():
            variable.set(bool(getattr(inputs, name)))
        self.failure_mode_var.set(next(
            (label for label, mode in self.failure_modes.items() if mode == inputs.failure_input_mode),
            "Estimate from expected stoppages",
        ))
        self.time_format_var.set(inputs.time_format)
        self._previous_time_format = inputs.time_format
        self._set_product_definitions(inputs.product_definitions)
        self.cleanout_rules = dict(inputs.cleanout_rules)
        self._refresh_capacity_labels()
        self._refresh_time_entry_help()
        self._refresh_failure_controls()
        self.clear_outputs(silent=True)

    def open_setup_library(self):
        from tkinter import messagebox, simpledialog
        if self.busy_dialog is not None and self.busy_dialog.winfo_exists():
            messagebox.showinfo("Analysis in progress", "Wait for the current analysis to finish before loading a setup.", parent=self.root)
            return
        directory = self._setup_directory()
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Saved setups")
        dialog.transient(self.root)
        dialog.geometry("700x430")
        body = self.ttk.Frame(dialog, padding=16, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        self.ttk.Label(body, text="Saved setup library", style="SectionTitle.TLabel").pack(anchor="w")
        self.ttk.Label(
            body,
            text=(
                "Loading a setup replaces the current inputs and clears previous outputs. "
                "Built-in test cases are protected; your saved setups can be renamed or deleted. "
                "The overtime case is a fictional analytical example."
            ),
            style="CardSub.TLabel",
            wraplength=650,
        ).pack(anchor="w", pady=(3, 10))
        listing = self.tk.Listbox(body, exportselection=False, height=12, font=("Segoe UI", 10))
        listing.pack(fill="both", expand=True)
        records = []

        def refresh():
            records.clear()
            listing.delete(0, "end")
            available = [
                (None, payload, (0, int(payload.get("display_order", 999))))
                for payload in self._report_setup_payloads()
            ]
            for path in directory.glob("*.json"):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    available.append((path, payload, (1, -path.stat().st_mtime)))
                except (OSError, json.JSONDecodeError):
                    continue
            for path, payload, _sort_key in sorted(available, key=lambda item: item[2]):
                label = str(payload.get("name", path.stem if path else "Report case"))
                if payload.get("built_in"):
                    suffix = "test case"
                else:
                    saved_at = str(payload.get("saved_at", "date unavailable")).replace("T", " ")
                    suffix = f"saved {saved_at}"
                records.append((path, payload))
                listing.insert("end", f"{label}     — {suffix}")
            if not records:
                listing.insert("end", "No saved setups yet. Use Save setup after entering a configuration.")
                listing.configure(state="disabled")
            else:
                listing.configure(state="normal")
                listing.selection_set(0)

        def selected():
            choice = listing.curselection()
            if not choice or not records:
                messagebox.showinfo("Select a setup", "Select a saved setup first.", parent=dialog)
                return None
            return records[choice[0]]

        def load():
            chosen = selected()
            if chosen is None:
                return
            path, payload = chosen
            try:
                self._apply_saved_setup(payload)
            except (ValueError, TypeError) as exc:
                source_name = path.name if path else payload.get("name", "Report case")
                messagebox.showerror("Could not load setup", f"'{source_name}' could not be loaded.\n\n{exc}", parent=dialog)
                return
            dialog.destroy()
            fallback_name = path.stem if path else "Report case"
            self.status_var.set(f"Loaded setup: {payload.get('name', fallback_name)}. Previous outputs were cleared.")

        def rename():
            chosen = selected()
            if chosen is None:
                return
            path, payload = chosen
            if payload.get("built_in"):
                messagebox.showinfo(
                    "Report case",
                    "Built-in report cases keep their standard names. Save a separate setup if you need a custom name.",
                    parent=dialog,
                )
                return
            current_name = str(payload.get("name", path.stem))
            new_name = simpledialog.askstring(
                "Rename saved setup",
                "Enter the new setup name:",
                initialvalue=current_name,
                parent=dialog,
            )
            if new_name is None:
                return
            new_name = new_name.strip()
            if not new_name:
                messagebox.showerror("Check setup name", "Enter at least one letter or number.", parent=dialog)
                return
            if any(
                other_payload is not payload
                and str(other_payload.get("name", "")).strip().casefold() == new_name.casefold()
                for _other_path, other_payload in records
            ):
                messagebox.showerror("Name already used", "Choose a different name for this setup.", parent=dialog)
                return
            updated_payload = dict(payload)
            updated_payload["name"] = new_name
            updated_payload["saved_at"] = datetime.now().isoformat(timespec="seconds")
            try:
                path.write_text(json.dumps(updated_payload, indent=2), encoding="utf-8")
            except OSError as exc:
                messagebox.showerror("Could not rename setup", str(exc), parent=dialog)
                return
            self.status_var.set(f"Renamed setup: {current_name} to {new_name}")
            refresh()

        def delete():
            chosen = selected()
            if chosen is None:
                return
            path, payload = chosen
            if payload.get("built_in"):
                messagebox.showinfo(
                    "Report case",
                    "Built-in report cases are protected so they remain available for presentation.",
                    parent=dialog,
                )
                return
            if not messagebox.askyesno("Delete saved setup?", f"Delete '{payload.get('name', path.stem)}'? This cannot be undone.", parent=dialog):
                return
            try:
                path.unlink()
            except OSError as exc:
                messagebox.showerror("Could not delete setup", str(exc), parent=dialog)
                return
            refresh()

        controls = self.ttk.Frame(body, style="Card.TFrame")
        controls.pack(fill="x", pady=(12, 0))
        self.ttk.Button(controls, text="Load selected", style="Primary.TButton", command=load).pack(side="left")
        self.ttk.Button(controls, text="Rename selected", style="Secondary.TButton", command=rename).pack(side="left", padx=(8, 0))
        self.ttk.Button(controls, text="Delete selected", style="Secondary.TButton", command=delete).pack(side="left", padx=8)
        self.ttk.Button(controls, text="Close", style="Secondary.TButton", command=dialog.destroy).pack(side="right")
        refresh()
        self._centre_dialog(dialog)

    def clear_outputs(self, silent=False):
        """Clear every result so outputs from different runs cannot be mixed."""
        self.result = None
        self.results_by_configuration = {}
        self.active_result_key = None
        self.result_switch_bar.pack_forget()
        self.capacity_result = None
        self.capacity_results = []
        self.sensitivity_rows = []
        for variable in self.kpi_vars.values():
            variable.set("-")
        self.result_configuration_var.set("No active result")
        for canvas, message in (
            (self.chart, "Run the model to display daily planned finishes."),
            (self.resource_chart, "Run the model to display utilisation."),
            (self.simulation_comparison_chart, "Run the model to compare the planned and disrupted outcomes."),
            (self.capacity_chart, "Run the capacity analysis to display results."),
            (self.sensitivity_chart, "Run workforce sensitivity to display results."),
        ):
            canvas.delete("all")
            canvas.create_text(20, 20, text=message, anchor="nw", fill="#536779", font=("Segoe UI", 9))
        for variable in self.simulation_vars.values():
            variable.set("-")
        for variable in self.simulation_interval_vars.values():
            variable.set("")
        self.simulation_page_canvas.yview_moveto(0)
        self.simulation_note_var.set(
            "No simulation result is active. Daily planned overtime and disruption effects will appear after a successful run."
        )
        for item in self.simulation_daily_tree.get_children():
            self.simulation_daily_tree.delete(item)
        for tree in self.schedule_trees.values():
            for item in tree.get_children():
                tree.delete(item)
        for day, canvas in self.gantt_canvases.items():
            canvas.delete("all")
            canvas.configure(scrollregion=(0, 0, 0, 0))
            canvas.create_text(20, 20, text="Schedule pending", anchor="nw", fill="#536779", font=("Segoe UI", 9))
            self.gantt_preview_vars[day].set("No active schedule. Run the model to display every batch.")
        self.capacity_status_var.set("No capacity result is active.")
        self.capacity_basis_var.set("Run the capacity search independently or select the automatic comparison on Setup.")
        for card, value_var in self.capacity_cards.values():
            card.pack_forget()
            value_var.set("Not tested")
        self.capacity_text.configure(state="normal")
        self.capacity_text.delete("1.0", "end")
        self.capacity_text.insert("end", "No capacity result is active.")
        self.capacity_text.configure(state="disabled")
        for tree in self.sensitivity_tables.values():
            for item in tree.get_children():
                tree.delete(item)
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.export_button.configure(state="disabled")
        if not silent:
            self.status_var.set("All previous outputs have been cleared. Input values were retained.")

    def _clear_capacity_output(self):
        self.capacity_result = None
        self.capacity_results = []
        self.capacity_status_var.set("Capacity analysis is running; the previous capacity result was cleared.")
        self.capacity_chart.delete("all")
        self.capacity_chart.create_text(20, 20, text="Capacity analysis in progress...", anchor="nw", fill="#536779")
        for card, value_var in self.capacity_cards.values():
            card.pack_forget()
            value_var.set("Not tested")
        self.capacity_text.configure(state="normal")
        self.capacity_text.delete("1.0", "end")
        self.capacity_text.insert("end", "A new capacity analysis is in progress.")
        self.capacity_text.configure(state="disabled")

    def _clear_sensitivity_output(self):
        self.sensitivity_rows = []
        self.sensitivity_chart.delete("all")
        self.sensitivity_chart.create_text(20, 20, text="Workforce sensitivity analysis in progress...", anchor="nw", fill="#536779")
        for tree in self.sensitivity_tables.values():
            for item in tree.get_children():
                tree.delete(item)

    def start_run(self):
        from tkinter import messagebox
        try:
            inputs = self._read_inputs()
            inputs.validate()
            sensitivity_minimum = int(self.minimum_workers_var.get())
            sensitivity_maximum = int(self.maximum_workers_var.get())
            if self.auto_workforce_var.get() and (sensitivity_minimum < 1 or sensitivity_maximum < sensitivity_minimum):
                raise ValueError("Workforce sensitivity range: enter a valid minimum and maximum number of workers.")
        except Exception as exc:
            messagebox.showerror("Check input values", str(exc))
            return
        if self.auto_capacity_var.get() and not messagebox.askyesno(
                "Capacity search", "Capacity analysis tests multiple workloads and can take a long time. Continue?"):
            return
        self.run_counter += 1
        self.active_run_number = self.run_counter
        self.clear_outputs(silent=True)
        self.status_var.set(f"Run {self.active_run_number} is starting. Previous outputs were cleared.")
        self.run_button.configure(state="disabled")
        self.sensitivity_button.configure(state="disabled")
        self.capacity_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        self.clear_button.configure(state="disabled")
        self.reset_button.configure(state="disabled")
        self.busy_message_var.set("Checking inputs and preparing the optimisation model...")
        self._show_busy_dialog("Running selected analyses" if self.auto_capacity_var.get() or self.auto_workforce_var.get() else "Solving schedule and running simulation")
        self.log("Starting schedule and simulation run...")
        threading.Thread(
            target=self._run_worker,
            args=(
                inputs,
                self.capacity_scope_var.get(),
                self.auto_capacity_var.get(),
                self.auto_workforce_var.get(),
                sensitivity_minimum,
                sensitivity_maximum,
                self.stop_zero_var.get(),
            ),
            daemon=True,
        ).start()

    def _run_worker(self, inputs, scope, auto_capacity, auto_workforce, sensitivity_minimum, sensitivity_maximum, stop_at_zero):
        try:
            configurations = (
                [("current", False), ("proposed", True)]
                if scope == "both"
                else [(scope, scope == "proposed")]
            )
            results = {}
            for key, upgraded in configurations:
                label = "present capacity" if key == "current" else "proposed capacity"
                self.log(f"Running schedule and simulation for {label}...")
                results[key] = run_analysis(replace(inputs, use_upgraded_capacity=upgraded), self.log)
            capacity_results = None
            if auto_capacity:
                self.log("Running the optional capacity-boundary analysis...")
                capacity_results = run_capacity_comparison(inputs, compare_both=scope == "both", progress=self.log)
            sensitivity_rows = None
            if auto_workforce:
                self.log("Running the optional workforce sensitivity analysis...")
                sensitivity_rows = run_workforce_sensitivity(
                    inputs,
                    sensitivity_minimum,
                    sensitivity_maximum,
                    test_both_configurations=scope == "both",
                    stop_at_first_zero_overtime=stop_at_zero,
                    progress=self.log,
                    existing_results=results,
                )
            self.root.after(0, self._complete_run, results, capacity_results, sensitivity_rows)
        except Exception as exc:
            self.root.after(0, self._run_failed, str(exc))

    def _complete_run(self, results, capacity_results, sensitivity_rows):
        self._close_busy_dialog()
        try:
            self.results_by_configuration = results
            self._configure_result_switch()
            first_key = "current" if "current" in results else next(iter(results))
            self._activate_result(first_key, navigate=True)
            if capacity_results:
                self._display_capacity(capacity_results, results[first_key].inputs, navigate=False)
            if sensitivity_rows:
                self._display_sensitivity(sensitivity_rows, navigate=False)
        except Exception as exc:
            self._presentation_failed(str(exc))

    def _presentation_failed(self, message):
        from tkinter import messagebox
        self.run_button.configure(state="normal")
        self.sensitivity_button.configure(state="normal")
        self.capacity_button.configure(state="normal")
        self.clear_button.configure(state="normal")
        self.reset_button.configure(state="normal")
        messagebox.showerror(
            "Results presentation error",
            "The calculation finished, but part of the interface could not display the result. "
            f"The program remains open.\n\nDetails: {message}",
        )

    def _run_failed(self, message):
        from tkinter import messagebox
        self._close_busy_dialog()
        messagebox.showerror(
            "The analysis could not be completed",
            f"The program stopped safely. Previous outputs were cleared when this run began, and no partial result was retained.\n\nDetails: {message}",
        )
        self.run_button.configure(state="normal")
        self.sensitivity_button.configure(state="normal")
        self.capacity_button.configure(state="normal")
        self.clear_button.configure(state="normal")
        self.reset_button.configure(state="normal")

    def _display_result(self, result: AnalysisResult, navigate=True):
        self.result = result
        bottleneck_names = {
            "grinding_generator": "Shared grinding capacity",
            "mixing_generator": "Shared mixing capacity",
            "mixers": "All mixers (combined)",
        }
        self.kpi_vars["batches"].set(str(result.total_batches))
        self.kpi_vars["status"].set(result.schedule_status.replace("FEASIBLE - ", ""))
        self.kpi_vars["overtime"].set(f"{result.planned_overtime_minutes} min")
        self.kpi_vars["finish"].set(_clock(result.latest_finish_minutes, result.inputs))
        bottleneck_label = bottleneck_names.get(result.bottleneck, result.bottleneck.replace("_", " ").title())
        capacity_name = "Proposed capacity scenario" if result.inputs.use_upgraded_capacity else "Present capacity"
        grinding_limit = result.inputs.upgraded_grinding_limit if result.inputs.use_upgraded_capacity else result.inputs.standard_grinding_limit
        mixing_limit = result.inputs.upgraded_mixing_limit if result.inputs.use_upgraded_capacity else result.inputs.standard_mixing_limit
        self.result_configuration_var.set(
            f"Run {self.active_run_number}  |  {capacity_name}  |  {grinding_limit} concurrent grinding · {mixing_limit} concurrent mixing"
            + ("  |  Saved result" if result.cache_used else "")
        )
        self.kpi_vars["bottleneck"].set(f"{bottleneck_label}\n{result.utilization[result.bottleneck]:.1f}%")
        self.kpi_vars["risk"].set(result.validation_status)
        self._draw_chart(result)
        self._draw_resource_chart(result)
        for tree in self.schedule_trees.values():
            for item in tree.get_children():
                tree.delete(item)
        for row in sorted(result.schedule, key=lambda value: (value["day_index"], value["load_start"])):
            format_window = lambda start, end: _operation_window(row, start, end, result.inputs)
            day = DAYS[row["day_index"]]
            self.schedule_trees[day].insert("", "end", values=(
                row["id"], row["type"], f"G{row['grinder']}", f"M{row['mixer']}",
                format_window(row["load_start"], row["load_end"]),
                format_window(row["grind_start"], row["grind_end"]),
                format_window(row["transfer_start"], row["transfer_end"]),
                format_window(row["mix_start"], row["mix_end"]),
                format_window(row["bag_start"], row["bag_end"]),
            ))
        self._draw_gantt_charts(result)
        try:
            self._display_simulation(result)
        except Exception as exc:
            self.simulation_note_var.set(
                f"The schedule was completed successfully, but the simulation visual could not be drawn. Details: {exc}"
            )
            self.log(f"Simulation display warning: {exc}")
        self.run_button.configure(state="normal")
        self.sensitivity_button.configure(state="normal")
        self.capacity_button.configure(state="normal")
        self.export_button.configure(state="normal")
        self.clear_button.configure(state="normal")
        self.reset_button.configure(state="normal")
        if navigate:
            self._show_view(self.dashboard_tab)

    def _display_simulation(self, result):
        summary = result.simulation_summary
        disruption_labels = {
            "bearing_failure": "equipment stoppage",
            "material_delay": "material delay",
            "worker_fatigue": "worker fatigue",
            "none": "no disruption",
        }
        disruption = " + ".join(
            disruption_labels.get(item, item.replace("_", " "))
            for item in summary["disruption"].split("+")
        )
        planned_finish = (4 * 24 * 60) + result.inputs.preparation_minutes + result.daily_makespans["Friday"]
        planned_label = model.format_sim_time(planned_finish, result.inputs.time_format)
        self.simulation_vars["scenario"].set(
            (
                f"{disruption.title()}\n{summary['replications']} replications\n"
                f"{summary['failure_probability_used']:.2%} per equipment stage\n"
                f"{summary['expected_stoppages_per_week']:.2f} expected/week"
                if result.inputs.use_bearing_failure
                else f"{disruption.title()}\n{summary['replications']} replications"
            )
        )
        self.simulation_vars["planned"].set(planned_label)
        self.simulation_vars["mean"].set(summary["mean_projected_finish"])
        self.simulation_vars["p95"].set(summary["p95_projected_finish"])
        self.simulation_vars["completed"].set(f"{summary['mean_completed_by_cutoff']:.1f} of {result.total_batches}")
        self.simulation_vars["risk"].set(f"{summary['probability_extra_time_percent']:.1f}%")
        overtime_allowance = summary['overtime_allowance_used_minutes']
        planned_work = _operating_minutes_at(planned_finish, result.inputs, overtime_allowance)
        delay_minutes = _operating_minutes_at(summary["mean_projected_finish_minutes"], result.inputs, overtime_allowance) - planned_work
        p95_delay_minutes = _operating_minutes_at(summary["p95_projected_finish_minutes"], result.inputs, overtime_allowance) - planned_work
        planned_overtime = {
            day: max(0, result.daily_makespans[day] - model.STANDARD_WORK_MINS)
            for day in DAYS
        }
        overtime_days = [day for day, minutes in planned_overtime.items() if minutes > 0]
        overtime_explanation = (
            "The planned schedule uses permitted overtime on "
            + ", ".join(f"{day} ({planned_overtime[day]} min)" for day in overtime_days)
            + "."
            if overtime_days
            else "The deterministic schedule finishes within normal hours on Monday to Friday."
        )
        if summary.get('weekly_decision') == 'OVERTIME_SCHEDULE_FOUND_NORMAL_UNRESOLVED':
            overtime_explanation += ' A normal-hours schedule was not found within the solver limit; normal-hours feasibility remains unresolved.'
        mean_ci_lower = summary.get('mean_finish_ci_lower_calendar_minutes')
        mean_ci_upper = summary.get('mean_finish_ci_upper_calendar_minutes')
        level = result.inputs.confidence_level
        self.simulation_interval_vars['mean'].set(
            f"{level}% confidence interval for the mean:\n"
            f"{model.format_sim_time(mean_ci_lower, result.inputs.time_format)} to "
            f"{model.format_sim_time(mean_ci_upper, result.inputs.time_format)}"
            if mean_ci_lower is not None and mean_ci_upper is not None
            else f"{level}% confidence interval: unavailable (requires at least two runs)"
        )
        self.simulation_interval_vars['risk'].set(
            f"{level}% confidence interval for cutoff risk:\n"
            f"{summary['cutoff_incomplete_ci_lower_percent']:.1f}% to "
            f"{summary['cutoff_incomplete_ci_upper_percent']:.1f}%"
        )
        mean_ci_explanation = (
            f"An approximate two-sided {result.inputs.confidence_level}% interval for the mean operating-time finish is "
            f"{model.format_sim_time(mean_ci_lower, result.inputs.time_format)} to "
            f"{model.format_sim_time(mean_ci_upper, result.inputs.time_format)} "
            "(Student-t; conservative critical value). This is not a confidence interval for the 95th percentile. "
            if mean_ci_lower is not None and mean_ci_upper is not None
            else "A confidence interval for the mean requires at least two replications. "
        )
        cutoff_ci_explanation = (
            f"The two-sided {result.inputs.confidence_level}% Wilson interval for the proportion of runs with unfinished work at the cutoff is "
            f"{summary['cutoff_incomplete_ci_lower_percent']:.1f}% to "
            f"{summary['cutoff_incomplete_ci_upper_percent']:.1f}%. "
        )
        daily_spillovers = {
            day: summary[f"{day.lower()}_spillover_probability_percent"]
            for day in DAYS
        }
        daily_spillover_counts = {
            day: summary[f"{day.lower()}_spillover_count"]
            for day in DAYS
        }
        affected_days = [day for day, probability in daily_spillovers.items() if probability > 0]
        spillover_explanation = (
            "The reported daily probability measures whether work assigned to that day finishes after normal closing; it can finish during allowed overtime or on a later operating day. The observed chances were "
            + ", ".join(
                f"{day} ({daily_spillovers[day]:.1f}%; {daily_spillover_counts[day]} of {summary['replications']} runs)"
                for day in affected_days
            )
            + ". Each percentage belongs to that day only; the values are not added together across the week."
            if affected_days
            else f"No daily finish after normal closing occurred in the {summary['replications']} simulated runs. This does not mean it can never occur."
        )
        material_assumption = (
            f"Material availability is tested separately before loading/grinding and before transfer/mixing. "
            f"The grinding-material delay probability is {result.inputs.material_delay_probability:.1%} per batch "
            f"with a {result.inputs.material_delay_min_minutes}–{result.inputs.material_delay_max_minutes} minute delay; "
            f"the mixing-material probability is {result.inputs.mix_material_delay_probability:.1%} per batch "
            f"with a {result.inputs.mix_material_delay_min_minutes}–{result.inputs.mix_material_delay_max_minutes} minute delay. "
            f"The replications averaged {summary['mean_grinding_material_delays']:.2f} grinding-material delays "
            f"and {summary['mean_mixing_material_delays']:.2f} mixing-material delays. "
            if result.inputs.use_material_delay else ""
        )
        interpretation = (
            f"The deterministic schedule is planned to finish at {planned_label}. Under the selected {disruption} scenario, "
            f"mean completion shifts by {delay_minutes / 60:.2f} working hours to the calendar-equivalent time {summary['mean_projected_finish']}, while the "
            f"95th-percentile outcome is {p95_delay_minutes / 60:.2f} working hours later than plan at {summary['p95_projected_finish']}. "
            f"On average, {summary['mean_completed_by_cutoff']:.1f} of {result.total_batches} complete batches finish by the Friday cutoff, "
            f"and {summary['probability_extra_time_percent']:.1f}% of replications have unfinished work at the cutoff. {overtime_explanation} "
            + mean_ci_explanation + cutoff_ci_explanation
            + material_assumption + (
                f"The simulation used {summary['failure_probability_used']:.2%} per grinding or mixing opportunity, "
                f"equivalent to {summary['expected_stoppages_per_week']:.2f} expected stoppage(s) per week; "
                f"the replications realised {summary['mean_realised_stoppages']:.2f} stoppage(s) on average. "
                if result.inputs.use_bearing_failure else ""
            )
            + (
            f"{spillover_explanation} "
            "Closed nights and weekends are excluded from working-time differences; work remaining after permitted Friday overtime resumes on Monday. "
            "Mean and confidence interval times are operating-time statistics mapped onto the working calendar; they are not necessarily observed finishes. "
            "The 95th-percentile completion is a cautious planning value: about 95% of replications finish by that time, while roughly 5% finish later. "
            "When an operation cannot fit within a day's available operating window, the model defers the unfinished batch as identified work-in-process and releases the machine; "
            "it resumes in a later operating window after the equipment is available. "
            "The table uses an actually observed median replication as the typical disrupted finish and reports the probability of finishing after normal daily closing. "
            "A next-day completion reflects deferred work and the closed overnight period; it is not labelled as simulated overtime."
            )
        )
        self.simulation_full_interpretation = interpretation
        self.simulation_interpretation_sections = (
            (
                "Completion outlook",
                f"The planned schedule finishes at {planned_label}. With the selected {disruption} scenario, "
                f"the working-time equivalent mean finish is {summary['mean_projected_finish']}, about {round(delay_minutes)} operating minutes later. "
                f"In about 95% of the simulated runs, production finishes by {summary['p95_projected_finish']}. "
                + mean_ci_explanation,
            ),
            (
                "Friday service measure",
                f"By the Friday closing time, an average of {summary['mean_completed_by_cutoff']:.1f} of {result.total_batches} batches are complete. "
                f"In {summary['probability_extra_time_percent']:.1f}% of the simulated runs, some work continues beyond that closing time. {overtime_explanation} "
                f"Among those unfinished runs, the average additional operating-window time until completion is {summary['mean_operating_hours_to_finish_after_friday_if_unfinished']:.2f} hours; this is elapsed open time, not total labour or machine-hours. "
                + cutoff_ci_explanation,
            ),
            (
                "Disruption assumption",
                material_assumption + (
                    f"Each grinding or mixing operation has a {summary['failure_probability_used']:.2%} chance of a stoppage. "
                    f"For this workload, that is about {summary['expected_stoppages_per_week']:.2f} stoppage(s) in a week. "
                    f"Across the simulated runs, the model produced {summary['mean_realised_stoppages']:.2f} stoppage(s) on average."
                    if result.inputs.use_bearing_failure
                    else "No equipment-stoppage scenario was selected for this run."
                ),
            ),
            ("Work beyond normal closing", spillover_explanation),
            (
                "How to interpret this result",
                "The 95th-percentile time is a cautious planning time, not a guaranteed finish. About 95% of the simulated runs finish by that time, while about 5% finish later. "
                "Work after normal closing may be completed in permitted overtime; work remaining after the permitted window resumes in the next operating period. The firm is modelled as closed overnight and on weekends. The mean and interval use operating time and are mapped onto the working calendar; they need not correspond to an actual run. Operating-window time to finish is not the sum of remaining machine or worker hours.",
            ),
        )
        self.simulation_note_var.set(
            f"{result.inputs.confidence_level}% confidence intervals: " + mean_ci_explanation + cutoff_ci_explanation
            + (f"For runs unfinished on Friday, average additional time until completion: "
               f"{summary['mean_operating_hours_to_finish_after_friday_if_unfinished']:.2f} operating hours. "
               "This is elapsed open-window time, not total labour or machine-hours. "
               if summary['cutoff_incomplete_runs'] else "No runs were unfinished at Friday cutoff. ")
            + "Open the full interpretation for context and assumptions."
        )
        for item in self.simulation_daily_tree.get_children():
            self.simulation_daily_tree.delete(item)
        for day_index, day in enumerate(DAYS):
            minutes = planned_overtime[day]
            disrupted_absolute = summary[f"{day.lower()}_median_observed_finish_minutes"]
            p95_absolute = summary[f"{day.lower()}_p95_projected_finish_minutes"]
            spillover = summary[f"{day.lower()}_spillover_probability_percent"]
            self.simulation_daily_tree.insert(
                "",
                "end",
                values=(
                    day,
                    _clock(result.daily_makespans[day], result.inputs),
                    f"{minutes} min",
                    model.format_sim_time(disrupted_absolute, result.inputs.time_format),
                    model.format_sim_time(p95_absolute, result.inputs.time_format),
                    f"{spillover:.1f}%",
                ),
                tags=("overtime",) if minutes else ("normal",),
            )
        self.simulation_daily_tree.tag_configure("overtime", foreground="#A93226")
        self.simulation_daily_tree.tag_configure("normal", foreground="#263238")
        self._draw_simulation_comparison(result, planned_finish)

    def _show_simulation_interpretation(self):
        """Present the simulation explanation as a readable report rather than a squeezed footer."""
        dialog = self.tk.Toplevel(self.root)
        dialog.title("Simulation interpretation")
        dialog.geometry("850x620")
        dialog.minsize(680, 460)
        dialog.transient(self.root)
        outer = self.ttk.Frame(dialog, padding=22, style="App.TFrame")
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        header = self.ttk.Frame(outer, padding=(18, 14), style="Card.TFrame", relief="solid", borderwidth=1)
        header.grid(row=0, column=0, sticky="ew")
        self.ttk.Label(header, text="Simulation interpretation", style="SectionTitle.TLabel", background="white").pack(anchor="w")
        self.ttk.Label(
            header,
            text="What the selected disruption scenario means for the planned production week.",
            style="CardSub.TLabel",
        ).pack(anchor="w", pady=(4, 0))
        body = self.tk.Text(
            outer, wrap="word", relief="solid", borderwidth=1, background="white", foreground="#243746",
            font=("Segoe UI", 11), padx=18, pady=16,
        )
        body.grid(row=1, column=0, sticky="nsew", pady=(12, 0))
        body.tag_configure("section", foreground="#1F4D3A", font=("Segoe UI", 12, "bold"), spacing1=7, spacing3=3, justify="left")
        body.tag_configure("body", foreground="#243746", font=("Segoe UI", 11), spacing1=1, spacing3=7, lmargin1=4, lmargin2=4, justify="left")
        sections = getattr(self, "simulation_interpretation_sections", (("Interpretation", self.simulation_full_interpretation),))
        for heading, paragraph in sections:
            body.insert("end", heading + "\n", "section")
            body.insert("end", paragraph + "\n\n", "body")
        body.configure(state="disabled")
        controls = self.ttk.Frame(outer, style="App.TFrame")
        controls.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        self.ttk.Button(controls, text="Back to results", style="Primary.TButton", command=dialog.destroy).pack(side="right")
        self._centre_dialog(dialog)

    def _draw_simulation_comparison(self, result, planned_finish):
        canvas = self.simulation_comparison_chart
        canvas.delete("all")
        canvas.update_idletasks()
        width = max(canvas.winfo_width(), 850)
        height = max(canvas.winfo_height(), 240)
        summary = result.simulation_summary
        rows = (
            ("Planned schedule", planned_finish, "#2E6F9E"),
            ("Mean disrupted outcome", summary["mean_projected_finish_minutes"], "#E67E22"),
            ("95th-percentile outcome", summary["p95_projected_finish_minutes"], "#C85A54"),
        )
        overtime_allowance = summary['overtime_allowance_used_minutes']
        to_work = lambda value: _operating_minutes_at(value, result.inputs, overtime_allowance)
        minimum = int(to_work(4 * 1440 + result.inputs.preparation_minutes))
        maximum_value = max([to_work(model.FRIDAY_CUTOFF_MINUTES)] + [to_work(value) for _label, value, _colour in rows]) + 60
        maximum = int(math.ceil(maximum_value / 120.0) * 120)
        left = 215
        plot_right = max(left + 300, width - 430)
        value_column = plot_right + 38
        change_column = width - 24
        top, bottom = 82, height - 48
        scale = (plot_right - left) / max(1, maximum - minimum)
        canvas.create_text(width / 2, 18, text="Completion-time comparison", font=("Segoe UI", 12, "bold"))
        canvas.create_text(width / 2, 39, text="Planned completion is compared with the mean and a conservative 95th-percentile disruption outcome.", font=("Segoe UI", 8), fill="#536779")
        canvas.create_rectangle(plot_right + 18, 54, width - 10, bottom + 4, fill="#F8FAFC", outline="#E1E8ED")
        canvas.create_text(value_column, 68, text="COMPLETION TIME", anchor="w", font=("Segoe UI", 8, "bold"), fill="#536779")
        canvas.create_text(change_column, 68, text="CHANGE FROM PLAN", anchor="e", font=("Segoe UI", 8, "bold"), fill="#536779")
        cutoff_x = left + (to_work(model.FRIDAY_CUTOFF_MINUTES) - minimum) * scale
        canvas.create_line(cutoff_x, top - 2, cutoff_x, bottom, fill="#7F8C8D", dash=(5, 3), width=2)
        canvas.create_text(
            cutoff_x,
            64,
            text=f"Weekly Friday cutoff: {_clock(model.STANDARD_WORK_MINS, result.inputs)}",
            anchor="center",
            font=("Segoe UI", 8, "bold"),
            fill="#536779",
        )
        row_gap = (bottom - top) / len(rows)
        for index, (label, value, colour) in enumerate(rows):
            y = top + index * row_gap + 14
            x = left + (to_work(value) - minimum) * scale
            canvas.create_text(left - 14, y + 9, text=label, anchor="e", font=("Segoe UI", 9, "bold"))
            canvas.create_rectangle(left, y, max(left + 2, x), y + 18, fill=colour, outline="")
            canvas.create_oval(x - 5, y + 4, x + 5, y + 14, fill=colour, outline="white", width=2)
            canvas.create_text(value_column, y + 9, text=model.format_sim_time(value, result.inputs.time_format), anchor="w", font=("Segoe UI", 9, "bold"), fill=colour)
            difference = to_work(value) - to_work(planned_finish)
            difference_text = "baseline" if index == 0 else f"{difference / 60:+.2f} working h"
            canvas.create_text(change_column, y + 9, text=difference_text, anchor="e", font=("Segoe UI", 8), fill="#536779")
        tick_step = max(120, int(math.ceil((maximum - minimum) / (6 * 120))) * 120)
        for tick in range(minimum, maximum + 1, tick_step):
            x = left + (tick - minimum) * scale
            canvas.create_line(x, bottom, x, bottom + 5, fill="#7F8C8D")
            calendar_tick = _calendar_at_operating_minutes(tick, result.inputs, overtime_allowance)
            canvas.create_text(x, bottom + 18, text=model.format_sim_time(calendar_tick, result.inputs.time_format), font=("Segoe UI", 7))
        canvas.create_line(left, bottom, plot_right, bottom, fill="#7F8C8D")

    def _draw_chart(self, result):
        canvas = self.chart
        canvas.delete("all")
        canvas.update_idletasks()
        width = max(canvas.winfo_width(), 700)
        height = max(canvas.winfo_height(), 260)
        margin_left, margin_bottom, margin_top = 65, 57, 30
        chart_height = height - margin_bottom - margin_top
        maximum = max(max(result.daily_makespans.values()), model.STANDARD_WORK_MINS) * 1.12
        bar_width = (width - margin_left - 35) / len(DAYS) * 0.55
        canvas.create_text(width / 2, 14, text="Daily planned finish and close-of-work boundary", font=("Segoe UI", 11, "bold"))
        threshold_y = margin_top + chart_height * (1 - model.STANDARD_WORK_MINS / maximum)
        canvas.create_line(margin_left, threshold_y, width - 25, threshold_y, fill="#C0392B", dash=(5, 3), width=2)
        close_time = _clock(model.STANDARD_WORK_MINS, result.inputs)
        canvas.create_text(width - 28, threshold_y - 9, text=f"Close of work ({close_time})", anchor="e", fill="#C0392B")
        for index, day in enumerate(DAYS):
            value = result.daily_makespans[day]
            x = margin_left + (index + 0.5) * (width - margin_left - 35) / len(DAYS)
            top = margin_top + chart_height * (1 - value / maximum)
            color = "#C85A54" if value > model.STANDARD_WORK_MINS else "#2E6F9E"
            canvas.create_rectangle(x - bar_width / 2, top, x + bar_width / 2, margin_top + chart_height, fill=color, outline="")
            canvas.create_text(x, top - 10, text=_clock(value, result.inputs), font=("Segoe UI", 9, "bold"))
            overtime = max(0, value - model.STANDARD_WORK_MINS)
            canvas.create_text(x, height - 21, text=f"{day[:3]}\nOT: {overtime} min", justify="center", font=("Segoe UI", 8))
        canvas.create_line(margin_left, margin_top, margin_left, margin_top + chart_height, fill="#7F8C8D")
        canvas.create_line(margin_left, margin_top + chart_height, width - 25, margin_top + chart_height, fill="#7F8C8D")

    def _draw_resource_chart(self, result):
        canvas = self.resource_chart
        canvas.delete("all")
        canvas.update_idletasks()
        width = max(canvas.winfo_width(), 320)
        height = max(canvas.winfo_height(), 300)
        display_names = {
            "grinding_generator": "Shared grinding capacity",
            "mixing_generator": "Shared mixing capacity",
            "mixers": "All mixers (combined)",
            "workers": "Workers available",
        }
        shared_keys = ("grinding_generator", "mixing_generator")
        shared_rows = [(key, result.utilization[key]) for key in shared_keys]
        physical_rows = sorted(
            [(key, value) for key, value in result.utilization.items() if key not in shared_keys],
            key=lambda item: item[1],
            reverse=True,
        )
        canvas.create_text(width / 2, 16, text="Utilisation overview", font=("Segoe UI", 11, "bold"))
        left, right = min(172, width * 0.42), width - 22
        row_height = max(21, min(28, (height - 78) / max(1, len(shared_rows) + len(physical_rows))))

        def draw_row(resource, value, y, colour):
            label = display_names.get(resource, resource.replace("_", " ").title())
            canvas.create_text(left - 8, y + 8, text=label, anchor="e", font=("Segoe UI", 8))
            canvas.create_rectangle(left, y, right, y + 16, fill="#EEF2F5", outline="")
            fill_right = left + (right - left) * min(value, 100) / 100
            canvas.create_rectangle(left, y, fill_right, y + 16, fill=colour, outline="")
            canvas.create_text(right, y + 8, text=f"{value:.1f}%", anchor="e", fill="#1C2833", font=("Segoe UI", 8, "bold"))

        y = 44
        canvas.create_text(12, y, text="SHARED CONCURRENT CAPACITY", anchor="w", font=("Segoe UI", 8, "bold"), fill="#536779")
        y += 10
        for resource, value in shared_rows:
            draw_row(resource, value, y, "#E67E22" if value < 85 else "#C85A54")
            y += row_height
        y += 6
        canvas.create_line(12, y, width - 12, y, fill="#D9E3EC")
        y += 12
        canvas.create_text(12, y, text="PHYSICAL RESOURCES", anchor="w", font=("Segoe UI", 8, "bold"), fill="#536779")
        y += 10
        for resource, value in physical_rows:
            draw_row(resource, value, y, "#2E6F9E" if value < 85 else "#C85A54")
            y += row_height

    def _draw_gantt_charts(self, result):
        colours = {"loading": "#5DADE2", "grinding": "#2874A6", "transfer": "#F5B041", "mixing": "#58D68D", "bagging": "#AF7AC5"}
        operations = (("loading", "load_start", "load_end"), ("grinding", "grind_start", "grind_end"), ("transfer", "transfer_start", "transfer_end"), ("mixing", "mix_start", "mix_end"), ("bagging", "bag_start", "bag_end"))
        for day_index, day in enumerate(DAYS):
            canvas = self.gantt_canvases[day]
            canvas.delete("all")
            canvas.update_idletasks()
            width = max(canvas.winfo_width(), 850)
            rows = _day_operation_rows(result.schedule, day_index, result.inputs)
            self.gantt_preview_vars[day].set(
                f"Complete Gantt chart: all {len(rows)} scheduled batches. Scroll vertically or horizontally when required."
            )
            maximum = max([model.STANDARD_WORK_MINS] + [end for row in rows for _, end in row['_operations'].values()])
            chart_width = max(width, 1120)
            left, right, top = 165, chart_width - 25, 54
            scale = (right - left) / max(1, maximum)
            canvas.create_text(chart_width / 2, 14, text=f"{day} operation schedule — {len(rows)} batches", font=("Segoe UI", 11, "bold"))
            legend_x = left
            colours = {"loading": "#5DADE2", "grinding": "#2874A6", "transfer": "#F5B041", "mixing": "#58D68D", "bagging": "#AF7AC5"}
            for name in ("loading", "grinding", "transfer", "mixing", "bagging"):
                canvas.create_rectangle(legend_x, 28, legend_x + 12, 40, fill=colours[name], outline="")
                canvas.create_text(legend_x + 17, 34, text=name.title(), anchor="w", font=("Segoe UI", 7))
                legend_x += 98
            row_height = 23
            chart_bottom = top + max(1, len(rows)) * row_height + 15
            for index in range(len(rows)):
                if index % 2:
                    stripe_y = top + 8 + index * row_height
                    canvas.create_rectangle(0, stripe_y - 3, chart_width, stripe_y + 18, fill="#F8FAFC", outline="")
            for tick in range(0, maximum + 1, 60):
                x = left + tick * scale
                canvas.create_line(x, top - 8, x, chart_bottom, fill="#E5E7E9")
                canvas.create_text(x, top - 8, text=_clock(tick, result.inputs), font=("Segoe UI", 7))
            for index, row in enumerate(rows):
                y = top + 8 + index * row_height
                canvas.create_text(left - 8, y + 6, text=f"{row['id']}  |  G{row['grinder']}  |  M{row['mixer']}", anchor="e", font=("Segoe UI", 8))
                for name, start_key, end_key in operations:
                    if name not in row['_operations']:
                        continue
                    start, end = row['_operations'][name]
                    x1 = left + start * scale
                    x2 = left + end * scale
                    canvas.create_rectangle(x1, y, max(x1 + 1, x2), y + 13, fill=colours[name], outline="")
            canvas.configure(scrollregion=(0, 0, chart_width, chart_bottom + 15))

    def _open_full_gantt(self, day):
        """Show every batch for one day without shrinking the main schedule page."""
        from tkinter import messagebox
        if self.result is None:
            messagebox.showinfo("No schedule yet", "Run the schedule before opening the full Gantt view.")
            return
        rows = _day_operation_rows(self.result.schedule, DAYS.index(day), self.result.inputs)
        window = self.tk.Toplevel(self.root)
        window.title(f"{day} full operation schedule")
        window.geometry("1240x780")
        window.minsize(900, 540)
        outer = self.ttk.Frame(window, padding=10)
        outer.pack(fill="both", expand=True)
        self.ttk.Label(
            outer,
            text=f"{day}: all {len(rows)} scheduled batches. Colours: loading, grinding, transfer, mixing and bagging.",
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        holder = self.ttk.Frame(outer)
        holder.pack(fill="both", expand=True)
        canvas = self.tk.Canvas(holder, background="white", highlightthickness=1, highlightbackground="#D9D9D9")
        y_scroll = self.ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        x_scroll = self.ttk.Scrollbar(holder, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        canvas.bind(
            "<MouseWheel>",
            lambda event: canvas.yview_scroll(-1 * int(event.delta / 120), "units"),
        )
        canvas.bind(
            "<Shift-MouseWheel>",
            lambda event: canvas.xview_scroll(-1 * int(event.delta / 120), "units"),
        )
        canvas.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        self.ttk.Button(outer, text="Back to schedule", style="Secondary.TButton", command=window.destroy).pack(anchor="e", pady=(10, 0))
        colours = {"loading": "#5DADE2", "grinding": "#2874A6", "transfer": "#F5B041", "mixing": "#58D68D", "bagging": "#AF7AC5"}
        operations = (("loading", "load_start", "load_end"), ("grinding", "grind_start", "grind_end"), ("transfer", "transfer_start", "transfer_end"), ("mixing", "mix_start", "mix_end"), ("bagging", "bag_start", "bag_end"))
        maximum = max([model.STANDARD_WORK_MINS] + [end for row in rows for _, end in row['_operations'].values()])
        left, right, top, row_height = 180, 1180, 90, 27
        scale = (right - left) / max(1, maximum)
        canvas.create_text((left + right) / 2, 25, text=f"{day} full operation schedule", font=("Segoe UI", 13, "bold"))
        for tick in range(0, maximum + 1, 60):
            x = left + tick * scale
            canvas.create_line(x, top - 10, x, top + len(rows) * row_height + 10, fill="#E5E7E9")
            canvas.create_text(x, top - 24, text=_clock(tick, self.result.inputs), font=("Segoe UI", 8))
        for index, row in enumerate(rows):
            y = top + index * row_height
            canvas.create_text(left - 10, y + 8, text=f"{row['id']}  |  G{row['grinder']}  |  M{row['mixer']}", anchor="e", font=("Segoe UI", 8))
            for name, start_key, end_key in operations:
                if name not in row['_operations']:
                    continue
                start, end = row['_operations'][name]
                x1 = left + start * scale
                x2 = left + end * scale
                canvas.create_rectangle(x1, y, max(x1 + 1, x2), y + 16, fill=colours[name], outline="")
        canvas.configure(scrollregion=(0, 0, right + 20, top + len(rows) * row_height + 35))
        self._centre_dialog(window)

    def _open_full_schedule(self, day):
        """Show the detailed batch table in a separate, resizable window."""
        from tkinter import messagebox
        if self.result is None:
            messagebox.showinfo("No schedule yet", "Run the schedule before opening the full schedule view.", parent=self.root)
            return
        window = self.tk.Toplevel(self.root)
        window.title(f"{day} detailed production schedule")
        window.geometry("1280x720")
        window.minsize(900, 480)
        outer = self.ttk.Frame(window, padding=14, style="App.TFrame")
        outer.pack(fill="both", expand=True)
        self.ttk.Label(outer, text=f"{day} detailed production schedule", style="SectionTitle.TLabel").pack(anchor="w")
        self.ttk.Label(
            outer,
            text="Every scheduled batch, assigned grinder and mixer, and operation time window.",
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(3, 10))
        holder = self.ttk.Frame(outer)
        holder.pack(fill="both", expand=True)
        columns = ("batch", "product", "grinder", "mixer", "loading", "grinding", "transfer", "mixing", "bagging")
        headings = ("Batch", "Product", "Grinder", "Mixer", "Loading", "Grinding", "Transfer", "Mixing", "Bagging")
        widths = (120, 100, 85, 75, 160, 160, 160, 160, 160)
        tree = self.ttk.Treeview(holder, columns=columns, show="headings")
        for column, heading, width in zip(columns, headings, widths):
            tree.heading(column, text=heading)
            tree.column(column, width=width, anchor="center")
        y_scroll = self.ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        x_scroll = self.ttk.Scrollbar(holder, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        rows = sorted(
            (row for row in self.result.schedule if DAYS[row["day_index"]] == day),
            key=lambda row: row["load_start"],
        )
        for row in rows:
            format_window = lambda start, end: _operation_window(row, start, end, self.result.inputs)
            tree.insert("", "end", values=(
                row["id"], row["type"], f"G{row['grinder']}", f"M{row['mixer']}",
                format_window(row["load_start"], row["load_end"]),
                format_window(row["grind_start"], row["grind_end"]),
                format_window(row["transfer_start"], row["transfer_end"]),
                format_window(row["mix_start"], row["mix_end"]),
                format_window(row["bag_start"], row["bag_end"]),
            ))
        self.ttk.Button(outer, text="Back to schedule", style="Secondary.TButton", command=window.destroy).pack(anchor="e", pady=(10, 0))
        self._centre_dialog(window)

    def start_capacity(self):
        from tkinter import messagebox
        try:
            inputs = self._read_inputs()
            inputs.validate()
        except Exception as exc:
            messagebox.showerror("Check input values", str(exc))
            return
        if not messagebox.askyesno("Capacity search", "Capacity analysis tests multiple workloads and can take a long time. Continue?"):
            return
        self._clear_capacity_output()
        self.capacity_button.configure(state="disabled")
        self.run_button.configure(state="disabled")
        self.sensitivity_button.configure(state="disabled")
        self.clear_button.configure(state="disabled")
        self.reset_button.configure(state="disabled")
        self.capacity_status_var.set("Capacity search is running...")
        self.busy_message_var.set("Preparing the capacity search...")
        self._show_busy_dialog("Running capacity analysis")
        threading.Thread(
            target=self._capacity_worker,
            args=(inputs, self.capacity_scope_var.get() == "both"),
            daemon=True,
        ).start()

    def _capacity_worker(self, inputs, compare_both):
        from tkinter import messagebox
        try:
            results = run_capacity_comparison(inputs, compare_both, self.log)
            self.root.after(0, self._display_capacity, results, inputs)
        except Exception as exc:
            self.root.after(0, self._secondary_analysis_failed, "Capacity search failed", str(exc), self.capacity_button)

    def _display_capacity(self, results, inputs, navigate=True):
        self._close_busy_dialog()
        self.capacity_results = results
        self.capacity_result = results[-1] if results else None
        maxima = [f"{result.get('configuration', 'Selected')}: {result.get('maximum_tested_batches') or 'not found'} batches"
                  + (" (saved result)" if result.get('cache_used') else "") for result in results]
        self.capacity_status_var.set("  |  ".join(maxima))
        selected_mix = ", ".join(f"{product} {quantity}" for product, quantity in inputs.mix().items())
        self.capacity_basis_var.set(
            f"Basis of comparison: {sum(inputs.mix().values())} requested batches ({selected_mix}); {inputs.workers} workers available to production; "
            f"identical processing times and machine eligibility. Only the concurrent capacity limits differ."
        )
        for card, _value_var in self.capacity_cards.values():
            card.pack_forget()
        for result in results:
            configuration = result.get("configuration", "Present capacity")
            card, value_var = self.capacity_cards[configuration]
            if configuration == "Present capacity":
                limits = f"{inputs.standard_grinding_limit} grinding / {inputs.standard_mixing_limit} mixing"
            else:
                limits = f"{inputs.upgraded_grinding_limit} grinding / {inputs.upgraded_mixing_limit} mixing"
            maximum = result.get("maximum_tested_batches") or "Not found"
            value_var.set(f"{maximum} batches  ·  {limits}")
            card.pack(side="left", fill="x", expand=True, padx=(0, 8) if configuration == "Present capacity" else (8, 0))
        self.capacity_text.configure(state="normal")
        self.capacity_text.delete("1.0", "end")
        successful = [result for result in results if result.get("maximum_tested_batches", "") != ""]
        if successful:
            for index, result in enumerate(successful):
                maximum = result["maximum_tested_batches"]
                mix_text = ", ".join(f"{product} {quantity}" for product, quantity in result["tested_mix"].items())
                finish_text = "; ".join(f"{day} {_clock(value, inputs)}" for day, value in result["daily_finish"].items())
                prefix = "\n\n" if index else ""
                self.capacity_text.insert(
                    "end",
                    f"{prefix}{result['configuration']}: a schedule for {maximum} complete integer batches was found within normal time "
                    f"under the selected operating conditions. {result['status']}. Tested mix: {mix_text}. "
                    f"Daily finishes: {finish_text}. This is conditional on the tested inputs, not an unconditional plant rating.",
                )
            for result in results:
                if result not in successful:
                    self.capacity_text.insert("end", f"\n\n{result.get('configuration', 'Selected')}: {result.get('status', 'No feasible workload found by local search')}.")
            if len(successful) == 2:
                current, proposed = successful
                increase = proposed["maximum_tested_batches"] - current["maximum_tested_batches"]
                percent = 100 * increase / current["maximum_tested_batches"] if current["maximum_tested_batches"] else 0
                self.capacity_text.insert("end", f"\n\nDifference between feasible workloads found: proposed minus present is {increase:+d} batches ({percent:+.1f}% of the present result). Both are local estimates; larger workloads may be untested or unresolved.")
            self._draw_capacity_chart(successful, inputs)
        else:
            self.capacity_text.insert("end", "\n".join(f"{result.get('configuration', 'Selected')}: {result.get('status', 'No feasible workload found by local search')}" for result in results))
        self.capacity_text.configure(state="disabled")
        self.capacity_button.configure(state="normal")
        self.run_button.configure(state="normal")
        self.sensitivity_button.configure(state="normal")
        self.clear_button.configure(state="normal")
        self.reset_button.configure(state="normal")
        if navigate:
            self._show_view(self.capacity_tab)

    def _draw_capacity_chart(self, results, inputs):
        canvas = self.capacity_chart
        canvas.delete("all")
        canvas.update_idletasks()
        width = max(canvas.winfo_width(), 800)
        height = max(canvas.winfo_height(), 280)
        maximum = max(value for result in results for value in result["tested_mix"].values()) * 1.2 or 1
        title = "Feasible no-overtime workload found locally by product"
        canvas.create_text(width / 2, 18, text=title, font=("Segoe UI", 12, "bold"))
        baseline = height - 45
        plot_height = height - 85
        products = list(inputs.mix())
        slot = (width - 100) / len(products)
        colours = ("#2E6F9E", "#E67E22")
        labels = ("Present capacity", "Proposed capacity")
        for index, product in enumerate(products):
            x = 70 + index * slot + slot / 2
            bar_width = 54 if len(results) == 1 else 28
            for result_index, result in enumerate(results):
                value = result["tested_mix"][product]
                offset = 0 if len(results) == 1 else (-18 if result_index == 0 else 18)
                top = baseline - plot_height * value / maximum
                canvas.create_rectangle(x + offset - bar_width / 2, top, x + offset + bar_width / 2, baseline, fill=colours[result_index], outline="")
                canvas.create_text(x + offset, top - 12, text=str(value), font=("Segoe UI", 9, "bold"))
            canvas.create_text(x, baseline + 18, text=product, font=("Segoe UI", 9))
        for index, result in enumerate(results):
            label = result.get("configuration", labels[index])
            canvas.create_rectangle(22 + index * 220, 35, 34 + index * 220, 47, fill=colours[index], outline="")
            canvas.create_text(40 + index * 220, 41, text=f"{label}: {result['maximum_tested_batches']} batches", anchor="w", font=("Segoe UI", 8))

    def start_sensitivity(self):
        from tkinter import messagebox
        try:
            inputs = self._read_inputs()
            minimum = int(self.minimum_workers_var.get())
            maximum = int(self.maximum_workers_var.get())
        except Exception as exc:
            messagebox.showerror("Check input values", str(exc))
            return
        self._clear_sensitivity_output()
        self.sensitivity_button.configure(state="disabled")
        self.run_button.configure(state="disabled")
        self.capacity_button.configure(state="disabled")
        self.clear_button.configure(state="disabled")
        self.reset_button.configure(state="disabled")
        self.busy_message_var.set("Preparing the workforce sensitivity analysis...")
        self._show_busy_dialog("Running workforce sensitivity")
        self.log("Starting the separate workforce-sensitivity run...")
        threading.Thread(
            target=self._sensitivity_worker,
            args=(inputs, minimum, maximum, self.capacity_scope_var.get() == "both", self.stop_zero_var.get(), dict(self.results_by_configuration)),
            daemon=True,
        ).start()

    def _sensitivity_worker(self, inputs, minimum, maximum, both_configurations, stop_at_zero, existing_results):
        from tkinter import messagebox
        try:
            rows = run_workforce_sensitivity(
                inputs,
                minimum,
                maximum,
                both_configurations,
                stop_at_zero,
                self.log,
                existing_results,
            )
            self.root.after(0, self._display_sensitivity, rows)
        except Exception as exc:
            self.root.after(0, self._secondary_analysis_failed, "Sensitivity run failed", str(exc), self.sensitivity_button)

    def _display_sensitivity(self, rows, navigate=True):
        self._close_busy_dialog()
        self.sensitivity_rows = rows
        present = {row["configuration"] for row in rows}
        for tree in self.sensitivity_tables.values():
            for item in tree.get_children():
                tree.delete(item)
        for key, frame in self.sensitivity_frames.items():
            if key not in present:
                frame.grid_remove()
            elif len(present) == 1:
                frame.grid(row=0, column=0, columnspan=2, sticky="nsew", padx=0)
            else:
                index = 0 if key == "Standard" else 1
                frame.grid(row=0, column=index, columnspan=1, sticky="nsew", padx=(0, 6) if index == 0 else (6, 0))
        for row in rows:
            tree = self.sensitivity_tables[row["configuration"]]
            tree.insert("", "end", values=(
                row["workers"], row["solver_status"],
                row["schedule_status"], row["total_overtime_minutes"], row["solve_seconds"],
            ))
        self._draw_sensitivity_chart(rows)
        self.sensitivity_button.configure(state="normal")
        self.run_button.configure(state="normal")
        self.capacity_button.configure(state="normal")
        self.clear_button.configure(state="normal")
        self.reset_button.configure(state="normal")
        if navigate:
            self._show_view(self.sensitivity_tab)

    def _secondary_analysis_failed(self, title, message, button):
        from tkinter import messagebox
        self._close_busy_dialog()
        messagebox.showerror(title, f"The analysis stopped safely.\n\nDetails: {message}")
        button.configure(state="normal")
        self.run_button.configure(state="normal")
        self.capacity_button.configure(state="normal")
        self.sensitivity_button.configure(state="normal")
        self.clear_button.configure(state="normal")
        self.reset_button.configure(state="normal")

    def _draw_sensitivity_chart(self, rows):
        canvas = self.sensitivity_chart
        canvas.delete("all")
        canvas.update_idletasks()
        width = max(canvas.winfo_width(), 850)
        height = max(canvas.winfo_height(), 240)
        if rows:
            has_overtime = rows[0].get('overtime_allowance_minutes', 0) > 0
            canvas.create_text(width / 2, 22, text="Least overtime found among tested worker levels" if has_overtime else "Concurrent workforce for normal-hours completion", font=("Segoe UI", 11, "bold"), fill="#1F4D3A")
            colours = {"Standard": "#C85A54", "Upgraded": "#2E6F9E"}
            configurations = [name for name in ("Standard", "Upgraded") if any(row['configuration'] == name for row in rows)]
            gap, margin = 20, 28
            card_width = (width - 2 * margin - gap * (len(configurations) - 1)) / len(configurations)
            for index, configuration in enumerate(configurations):
                tested = sorted((row for row in rows if row['configuration'] == configuration), key=lambda row: row['workers'])
                usable = [row for row in tested if isinstance(row['total_overtime_minutes'], (int, float)) and (has_overtime or row['total_overtime_minutes'] == 0)]
                found = min(usable, key=lambda row: (row['total_overtime_minutes'], row['workers'])) if usable else None
                label = 'Present capacity' if configuration == 'Standard' else 'Proposed capacity'
                x = margin + index * (card_width + gap)
                canvas.create_rectangle(x, 48, x + card_width, height - 24, fill='#F8FAFC', outline='#DCE6E8', width=1)
                canvas.create_rectangle(x, 48, x + 5, height - 24, fill=colours[configuration], outline='')
                canvas.create_text(x + 22, 68, text=label.upper(), anchor='w', fill=colours[configuration], font=('Segoe UI', 9, 'bold'))
                if found is None:
                    headline = 'Not found'
                    proved = next((row for row in tested if row.get('range_bound_proved')), None)
                    caption = (f"Proved infeasible at or below {proved['workers']} workers within permitted hours." if proved else
                               'No feasible schedule found in the tested range.' if has_overtime else 'No normal-hours schedule found in the tested range.')
                else:
                    lower = [row for row in tested if row['workers'] < found['workers']]
                    headline = str(found['workers']) + (' worker' if found['workers'] == 1 else ' workers')
                    if has_overtime:
                        caption = f"{found['total_overtime_minutes']} min overtime; lowest found among tested levels."
                    elif lower and all(row['solver_status'] == 'INFEASIBLE' for row in lower):
                        caption = 'Lowest feasible level in the tested range.'
                    else:
                        if any(row['solver_status'] != 'INFEASIBLE' for row in lower):
                            caption = 'First feasible level found; some lower levels are unresolved.'
                        else:
                            caption = 'First feasible level found; lower levels were not tested.'
                canvas.create_text(x + 22, 106, text=headline, anchor='w', fill='#1F4D3A', font=('Segoe UI', 19, 'bold'))
                canvas.create_text(x + 22, 137, text='AVAILABLE AT THE SAME TIME', anchor='w', fill='#536779', font=('Segoe UI', 8, 'bold'))
                canvas.create_text(x + 22, 166, text=caption, anchor='nw', width=max(180, card_width - 45), fill='#34495E', font=('Segoe UI', 9))
            canvas.create_text(width / 2, height - 8, text='Solver details for each tested level are shown below.', fill='#647687', font=('Segoe UI', 8))
            return
        usable = [row for row in rows if isinstance(row["total_overtime_minutes"], (int, float))]
        canvas.create_text(width / 2, 15, text="Workers and planned overtime (? unresolved; × infeasible)", font=("Segoe UI", 11, "bold"))
        if not usable:
            canvas.create_text(width / 2, height / 2, text="No schedule found within the solver limit; check the table for each worker level.", fill="#536779")
            return
        min_workers = min(row["workers"] for row in rows)
        max_workers = max(row["workers"] for row in rows)
        actual_max_overtime = max([0] + [row["total_overtime_minutes"] for row in usable])
        max_overtime = max(1, actual_max_overtime)
        left, right, top, bottom = 72, width - 30, 78, height - 38
        colours = {"Standard": "#C85A54", "Upgraded": "#2E6F9E"}
        configurations = sorted({row["configuration"] for row in usable})
        legend_x = left
        for configuration in configurations:
            canvas.create_rectangle(legend_x, 42, legend_x + 13, 55, fill=colours[configuration], outline="")
            label = "Present capacity" if configuration == "Standard" else "Proposed capacity"
            canvas.create_text(legend_x + 20, 48, text=label, anchor="w", font=("Segoe UI", 8))
            legend_x += 190
        canvas.create_line(left, bottom, right, bottom, fill="#7F8C8D")
        canvas.create_line(left, top, left, bottom, fill="#7F8C8D")
        for configuration in configurations:
            points = []
            for row in sorted([item for item in rows if item["configuration"] == configuration], key=lambda item: item["workers"]):
                x = left + (right - left) * (row["workers"] - min_workers) / max(1, max_workers - min_workers)
                if not isinstance(row['total_overtime_minutes'], (int, float)):
                    if len(points) >= 4:
                        canvas.create_line(*points, fill=colours[configuration], width=2)
                    points = []
                    symbol = '×' if row['solver_status'] == 'INFEASIBLE' else '?'
                    canvas.create_text(x, bottom - (12 if configuration == 'Standard' else 26), text=symbol, fill=colours[configuration], font=('Segoe UI', 10, 'bold'))
                    continue
                y = bottom - (bottom - top) * row["total_overtime_minutes"] / max_overtime
                points.extend((x, y))
                canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=colours[configuration], outline="")
            if len(points) >= 4:
                canvas.create_line(*points, fill=colours[configuration], width=2)
        for worker in range(min_workers, max_workers + 1):
            x = left + (right - left) * (worker - min_workers) / max(1, max_workers - min_workers)
            canvas.create_text(x, bottom + 14, text=str(worker), font=("Segoe UI", 8))
        canvas.create_text(left - 6, top if actual_max_overtime else bottom, text=f"{actual_max_overtime} min", anchor="e", font=("Segoe UI", 8, "bold"), fill="#536779")
        canvas.create_text((left + right) / 2, height - 5, text="Workers available at the same time", font=("Segoe UI", 8), fill="#536779")

    def export_results(self):
        from tkinter import filedialog, messagebox
        if self.result is None:
            messagebox.showinfo("Nothing to export", "Run the model before exporting results.")
            return
        filename = filedialog.asksaveasfilename(
            title="Export scheduling results",
            defaultextension=".xlsx",
            filetypes=[("Excel workbook", "*.xlsx")],
            initialfile="feed_scheduling_dashboard_results.xlsx",
        )
        if not filename:
            return
        try:
            export_source = self.results_by_configuration or self.result
            export_workbook(
                Path(filename), export_source, self.sensitivity_rows,
                self.capacity_results or self.capacity_result,
            )
            messagebox.showinfo("Export complete", f"Results were exported to:\n{filename}")
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc))


def headless_demo_export(output_path: Path) -> None:
    inputs = DashboardInputs(simulation_replications=3, solver_time_limit_seconds=2.0)
    result = run_analysis(inputs, print)
    export_workbook(output_path, result)
    summary_path = output_path.with_suffix(".json")
    summary_path.write_text(
        json.dumps(
            {
                "solver_status": result.solver_status,
                "validation_status": result.validation_status,
                "total_batches": result.total_batches,
                "planned_overtime_minutes": result.planned_overtime_minutes,
                "daily_makespans": result.daily_makespans,
                "simulation_summary": result.simulation_summary,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Demo workbook: {output_path}")
    print(f"Demo summary: {summary_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Feed scheduling dashboard")
    parser.add_argument("--demo-export", type=Path, help="Run a short headless test and export a workbook.")
    args = parser.parse_args()
    if args.demo_export:
        headless_demo_export(args.demo_export.resolve())
        return
    import tkinter as tk
    root = tk.Tk()
    FeedSchedulingDashboard(root)
    root.mainloop()


if __name__ == "__main__":
    main()
