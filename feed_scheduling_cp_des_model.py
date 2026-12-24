import random
import statistics
import math
import csv
from pathlib import Path
import simpy
from ortools.sat.python import cp_model

# ============================================================
# 1. FICTIONAL EXAMPLE DATA AND MODELLING ASSUMPTIONS
# ============================================================

SHIFT_MINS = 480                 # default daily shift duration
SHIFT_START_CLOCK_MINS = 9 * 60  # default clock start: 09:00
PREPARATION_MINS = 30            # 9:00 AM to 9:30 AM
STANDARD_WORK_MINS = SHIFT_MINS - PREPARATION_MINS  # 450 active minutes

WORKERS = 12
GRINDERS = 6
MIXERS = 11

# Generator limits
STD_GEN_GRIND = 2
STD_GEN_MIX = 4
UPG_GEN_GRIND = 3
UPG_GEN_MIX = 6

LOADING_MINS = 12
TRANSFER_DOSING_MINS = 8
BAGGING_MINS = 20
LOADING_WORKERS = 2
TRANSFER_WORKERS = 2
BAGGING_WORKERS = 3

REPLICATIONS = 50  
SOLVER_TIME_LIMIT = 5.0  
CAPACITY_SOLVER_TIME_LIMIT = 30.0
SOLVER_RANDOM_SEED = 42
SOLVER_SEARCH_WORKERS = 1
EXPORT_CSV_FILES = False
PRINT_DETAILED_SCHEDULES = True
FRIDAY_CUTOFF_MINUTES = (4 * 24 * 60) + SHIFT_MINS
MIXER_CLEANING_MINS = 8
REPAIR_MINS = 90
MATERIAL_DELAY_PROBABILITY = 0.20
MATERIAL_DELAY_MIN_MINS = 5
MATERIAL_DELAY_MAX_MINS = 15
MIX_MATERIAL_DELAY_PROBABILITY = 0.20
MIX_MATERIAL_DELAY_MIN_MINS = 5
MIX_MATERIAL_DELAY_MAX_MINS = 15
FATIGUE_START_MINS = 300
FATIGUE_MULTIPLIER = 1.15

PRODUCTS = ["Starter", "Grower", "Layer", "Breeder"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
GRINDER_ELIGIBILITY = {
    "Starter": (1,),
    "Grower": (2, 3, 4, 5, 6),
    "Layer": (2, 3, 4, 5, 6),
    "Breeder": (2, 3, 4, 5, 6),
}
MIXER_ELIGIBILITY = {
    "Starter": (1, 2),
    "Grower": tuple(range(3, 12)),
    "Layer": tuple(range(3, 12)),
    "Breeder": tuple(range(3, 12)),
}
CLEANOUT_TRANSITIONS = {
    ("Layer", "Breeder"): MIXER_CLEANING_MINS,
    ("Grower", "Breeder"): MIXER_CLEANING_MINS,
}
PROCESS_TIMES = {
    "Starter": {"grind": 32, "mix": 38},
    "Grower":  {"grind": 28, "mix": 33},
    "Layer":   {"grind": 28, "mix": 38},
    "Breeder": {"grind": 28, "mix": 38},
}

# ============================================================
# 2. FICTIONAL EXAMPLE SCENARIOS AND PRODUCTION RECORDS
# All values below are synthetic demonstration inputs, not observations.
SCENARIOS = [
    ("1. Example workload", {"Starter": 5, "Grower": 10, "Layer": 15, "Breeder": 10}, False, 12, 0.0),
    ("2. Larger example workload", {"Starter": 6, "Grower": 12, "Layer": 18, "Breeder": 12}, False, 12, 0.0),
    ("3. Example stretch workload", {"Starter": 7, "Grower": 14, "Layer": 21, "Breeder": 14}, False, 12, 0.0),
    ("4. Example reduced workforce", {"Starter": 5, "Grower": 10, "Layer": 15, "Breeder": 10}, False, 8, 0.0),
    ("5. Example stoppage", {"Starter": 5, "Grower": 10, "Layer": 15, "Breeder": 10}, False, 12, 0.05),
    ("6. Example proposed capacity", {"Starter": 7, "Grower": 14, "Layer": 21, "Breeder": 14}, True, 12, 0.0),
]
NOMINAL_SCENARIO_INDICES = [0, 1, 2, 5]
MODEL_SCENARIO_INDICES = [0, 1, 2, 3, 4, 5]
PHASE_1_DETAIL_INDICES = [0, 1, 2, 5]
STRESS_SCENARIO_INDICES = [0, 1, 2, 3, 4, 5]
OBSERVED_DAILY_PRODUCTION = [
    {"week": week, "day": day, "Starter": 1, "Grower": 2, "Layer": 3, "Breeder": 2}
    for week in range(1, 5) for day in DAY_NAMES
]
OBSERVED_WEEKLY_PRODUCTION = [
    {"week": week, "Starter": 5, "Grower": 10, "Layer": 15, "Breeder": 10}
    for week in range(1, 5)
]

# ============================================================
# 3. HELPER FUNCTIONS
# ============================================================

def observed_day_proportions(observations):
    totals = {day: {product: 0 for product in PRODUCTS} for day in DAY_NAMES}
    for row in observations:
        totals[row["day"]].update(
            {
                product: totals[row["day"]][product] + row.get(product, 0)
                for product in PRODUCTS
            }
        )

    proportions = {day: {} for day in DAY_NAMES}
    for product in PRODUCTS:
        product_total = sum(totals[day][product] for day in DAY_NAMES)
        for day in DAY_NAMES:
            proportions[day][product] = (
                totals[day][product] / product_total if product_total else 0
            )
    return proportions


OBSERVED_DAY_PROPORTIONS = observed_day_proportions(OBSERVED_DAILY_PRODUCTION)

# A newly configured product has no product-specific historical weekday pattern.
# Until a firm supplies one, allocate it using the overall observed production
# pattern across all products rather than failing or silently using equal days.
_observed_day_totals = {
    day: sum(row.get(product, 0) for row in OBSERVED_DAILY_PRODUCTION if row["day"] == day for product in PRODUCTS)
    for day in DAY_NAMES
}
_observed_total_batches = sum(_observed_day_totals.values())
OVERALL_DAY_PROPORTIONS = {
    day: _observed_day_totals[day] / _observed_total_batches
    for day in DAY_NAMES
}
CUSTOM_DAY_PROPORTIONS = {}


def distribute_mix_to_days(mix, proportions=OBSERVED_DAY_PROPORTIONS):
    daily_targets = {day: {p: 0 for p in PRODUCTS} for day in DAY_NAMES}
    for product in PRODUCTS:
        total = mix.get(product, 0)
        allocations = {
            day: total * CUSTOM_DAY_PROPORTIONS.get(product, {}).get(
                day,
                proportions[day].get(product, OVERALL_DAY_PROPORTIONS[day]),
            )
            for day in DAY_NAMES
        }
        assigned = {day: int(allocations[day]) for day in DAY_NAMES}
        remainder = total - sum(assigned.values())
        ranked_days = sorted(
            DAY_NAMES,
            key=lambda day: allocations[day] - assigned[day],
            reverse=True,
        )
        for day in ranked_days[:remainder]:
            assigned[day] += 1
        for day in DAY_NAMES:
            daily_targets[day][product] = assigned[day]
    return daily_targets


def aggregate_observed_mix(observations):
    return {
        product: sum(week.get(product, 0) for week in observations)
        for product in PRODUCTS
    }


def observed_mix_summary(observations):
    pooled_mix = aggregate_observed_mix(observations)
    total_batches = sum(pooled_mix.values())
    return {
        "total_batches": total_batches,
        "weekly_totals": [
            sum(week.get(product, 0) for product in PRODUCTS)
            for week in observations
        ],
        "mean_weekly_batches": total_batches / len(observations),
        "pooled_mix": pooled_mix,
        "pooled_percentages": {
            product: 100 * quantity / total_batches
            for product, quantity in pooled_mix.items()
        },
    }


def validate_observed_daily_totals(weekly_observations, daily_observations):
    errors = []
    for week in weekly_observations:
        rows = [row for row in daily_observations if row["week"] == week["week"]]
        for product in PRODUCTS:
            daily_total = sum(row.get(product, 0) for row in rows)
            if daily_total != week.get(product, 0):
                errors.append(
                    f"Week {week['week']} {product}: "
                    f"weekly={week.get(product, 0)}, daily={daily_total}"
                )
    return errors

def format_clock_time(active_mins):
    total_mins = SHIFT_START_CLOCK_MINS + PREPARATION_MINS + int(round(active_mins))
    hour = (total_mins // 60) % 24
    minute = total_mins % 60
    suffix = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute:02d} {suffix}"


def schedule_feasibility_label(daily_makespans):
    return (
        "FEASIBLE - NO OT"
        if all(makespan <= STANDARD_WORK_MINS for makespan in daily_makespans.values())
        else "FEASIBLE - OT"
    )


def format_sim_time(env_now, time_format="12-hour"):
    # Simulation minute zero corresponds to the configured shift start on Monday. Add that
    # clock offset before deriving the day so times crossing midnight receive
    # the correct day label.
    absolute_clock_mins = SHIFT_START_CLOCK_MINS + env_now
    day_idx = int(absolute_clock_mins // (24 * 60))
    clock_mins = absolute_clock_mins % (24 * 60)
    hr = int(clock_mins // 60)
    mn = int(clock_mins % 60)
    weekday = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")[day_idx % 7]
    weeks_ahead = day_idx // 7
    day_str = (weekday if weeks_ahead == 0 else
               f"{weekday} (next week)" if weeks_ahead == 1 else
               f"{weekday} (in {weeks_ahead} weeks)")
    if time_format == "24-hour":
        return f"{day_str}, {hr:02d}:{mn:02d}"
    sfx = "AM" if hr < 12 else "PM"
    disp_hr = hr % 12 or 12
    return f"{day_str}, {disp_hr}:{mn:02d} {sfx}"


def percentile(values, probability):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def confidence_interval(values, confidence=0.95):
    if len(values) < 2:
        return statistics.mean(values), 0.0
    mean = statistics.mean(values)
    standard_error = statistics.stdev(values) / math.sqrt(len(values))
    if confidence == 0.95 and len(values) == 50:
        critical_value = 2.009
    else:
        critical_value = 1.96
    return mean, critical_value * standard_error


def normalize_disruptions(disruption_type):
    """Return a validated set so simulations can apply one or several disruptions."""
    if disruption_type is None:
        return set()
    if isinstance(disruption_type, str):
        values = {value.strip() for value in disruption_type.split("+") if value.strip()}
    else:
        values = {str(value).strip() for value in disruption_type if str(value).strip()}
    values.discard("none")
    allowed = {"material_delay", "worker_fatigue", "bearing_failure"}
    unknown = values - allowed
    if unknown:
        raise ValueError(f"Unknown disruption type(s): {', '.join(sorted(unknown))}")
    return values


def validate_schedule(schedule, daily_makespans, expected_mix=None, workers=WORKERS, upgraded=False):
    errors = []
    expected_ids = set()
    for row in schedule:
        batch_key = (row["day_index"], row["id"])
        if batch_key in expected_ids:
            errors.append(f"Duplicate batch ID: {row['day_index']}:{row['id']}")
        expected_ids.add(batch_key)

        if not (
            row["load_start"] <= row["load_end"] <= row["grind_end"]
            and row["grind_start"] == row["load_end"]
            and row["grind_end"] == row["grind_start"] + PROCESS_TIMES[row["type"]]["grind"]
            and row["transfer_start"] >= row["grind_end"]
            and row["transfer_end"] == row["transfer_start"] + TRANSFER_DOSING_MINS
            and row["mix_start"] == row["transfer_end"]
            and row["mix_end"] == row["mix_start"] + PROCESS_TIMES[row["type"]]["mix"]
            and row["bag_start"] == row["mix_end"]
            and row["bag_end"] == row["bag_start"] + BAGGING_MINS
        ):
            errors.append(f"Invalid process timing: {row['day_index']}:{row['id']}")

        valid_grinders = GRINDER_ELIGIBILITY[row["type"]]
        if row.get("grinder") not in valid_grinders:
            errors.append(f"Invalid grinder assignment: {row['day_index']}:{row['id']}")
        valid_mixers = MIXER_ELIGIBILITY[row["type"]]
        if row["mixer"] not in valid_mixers:
            errors.append(f"Invalid mixer assignment: {row['day_index']}:{row['id']}")

    if expected_mix is not None:
        for product, expected_count in expected_mix.items():
            actual_count = sum(row["type"] == product for row in schedule)
            if actual_count != expected_count:
                errors.append(
                    f"Product count mismatch for {product}: "
                    f"expected {expected_count}, got {actual_count}"
                )

    for day_name in DAY_NAMES:
        day_rows = [row for row in schedule if row["day_index"] == DAY_NAMES.index(day_name)]
        if day_rows:
            actual_makespan = max(row["bag_end"] for row in day_rows)
            if actual_makespan > daily_makespans[day_name]:
                errors.append(f"Makespan is too short for {day_name}")

        def check_capacity(intervals, capacity, label):
            events = []
            for start, end, demand in intervals:
                events.append((start, demand))
                events.append((end, -demand))
            active = 0
            for _, change in sorted(events, key=lambda event: (event[0], event[1])):
                active += change
                if active > capacity:
                    errors.append(f"{label} capacity exceeded on {day_name}")
                    break

        worker_intervals = []
        grinding_intervals = []
        grinder_intervals = {machine: [] for machine in range(1, GRINDERS + 1)}
        mixing_intervals = []
        for row in day_rows:
            grind_end = row["grind_end"]
            grind_interval = (row["load_start"], grind_end, 1)
            grinding_intervals.append(grind_interval)
            grinder_intervals[row["grinder"]].append(grind_interval)
            mixing_intervals.append((row["transfer_start"], row["mix_end"], 1))
            worker_intervals.extend(
                [
                    (row["load_start"], row["load_end"], LOADING_WORKERS),
                    (row["transfer_start"], row["transfer_end"], TRANSFER_WORKERS),
                    (row["bag_start"], row["bag_end"], BAGGING_WORKERS),
                ]
            )

        check_capacity(worker_intervals, workers, "Worker")
        for machine, intervals in grinder_intervals.items():
            check_capacity(intervals, 1, f"Grinder {machine}")
        check_capacity(
            grinding_intervals,
            UPG_GEN_GRIND if upgraded else STD_GEN_GRIND,
            "Shared grinding capacity",
        )
        check_capacity(
            mixing_intervals,
            UPG_GEN_MIX if upgraded else STD_GEN_MIX,
            "Shared mixing capacity",
        )

    for day_index in range(5):
        day_rows = [row for row in schedule if row["day_index"] == day_index]
        for mixer in range(1, MIXERS + 1):
            mixer_rows = sorted(
                [row for row in day_rows if row["mixer"] == mixer],
                key=lambda row: row["transfer_start"],
            )
            for previous, current in zip(mixer_rows, mixer_rows[1:]):
                required_gap = CLEANOUT_TRANSITIONS.get((previous["type"], current["type"]), 0)
                if current["transfer_start"] < previous["mix_end"] + required_gap:
                    errors.append(f"Mixer overlap or missing cleaning: M{mixer}")

    return errors


def schedule_utilization(schedule, daily_makespans, workers=WORKERS, upgraded=False):
    resource_totals = {
        "workers": 0.0,
        "grinding_generator": 0.0,
        "mixing_generator": 0.0,
        "mixers": 0.0,
        **{f"grinder_{machine}": 0.0 for machine in range(1, GRINDERS + 1)},
    }
    capacity_totals = {
        "workers": 0.0,
        "grinding_generator": 0.0,
        "mixing_generator": 0.0,
        "mixers": 0.0,
        **{f"grinder_{machine}": 0.0 for machine in range(1, GRINDERS + 1)},
    }
    for day_index, day_name in enumerate(DAY_NAMES):
        rows = [row for row in schedule if row["day_index"] == day_index]
        window = max(STANDARD_WORK_MINS, daily_makespans[day_name])
        capacity_totals["workers"] += workers * window
        capacity_totals["grinding_generator"] += (UPG_GEN_GRIND if upgraded else STD_GEN_GRIND) * window
        capacity_totals["mixing_generator"] += (UPG_GEN_MIX if upgraded else STD_GEN_MIX) * window
        capacity_totals["mixers"] += MIXERS * window
        for machine in range(1, GRINDERS + 1):
            capacity_totals[f"grinder_{machine}"] += window

        for row in rows:
            load_grind = LOADING_MINS + PROCESS_TIMES[row["type"]]["grind"]
            transfer_mix = TRANSFER_DOSING_MINS + PROCESS_TIMES[row["type"]]["mix"]
            resource_totals["workers"] += (
                LOADING_MINS * LOADING_WORKERS
                + TRANSFER_DOSING_MINS * TRANSFER_WORKERS
                + BAGGING_MINS * BAGGING_WORKERS
            )
            resource_totals["grinding_generator"] += load_grind
            resource_totals["mixing_generator"] += transfer_mix
            resource_totals["mixers"] += transfer_mix
            resource_totals[f"grinder_{row['grinder']}"] += load_grind

    return {
        resource: 100 * resource_totals[resource] / capacity_totals[resource]
        for resource in resource_totals
        if capacity_totals[resource] > 0
    }

# ============================================================
# 4. DISCRETE DAILY CP-SAT MODEL
# ============================================================

def solve_daily_schedule(
    day_name,
    daily_mix,
    upgraded=False,
    workers=WORKERS,
    makespan_limit=None,
    time_limit=None,
    optimize_with_limit=False,
):
    batches = []
    for p in PRODUCTS:
        for i in range(daily_mix.get(p, 0)):
            batches.append({"id": f"{p}_{i+1}", "type": p, "grind": PROCESS_TIMES[p]["grind"], "mix": PROCESS_TIMES[p]["mix"]})
            
    if not batches:
        return {"status": "OPTIMAL", "makespan": 0, "schedule": []}

    model = cp_model.CpModel()
    horizon = 900  
    
    variables = {}
    operator_intervals, operator_demands = [], []
    generator_grind_intervals, generator_mix_intervals = [], []
    grinder_intervals = {g: [] for g in range(GRINDERS)}
    grinder_assignment = {}
    machine_intervals = {m: [] for m in range(MIXERS)}
    mixer_assignment = {}

    for b in batches:
        bid = b["id"]
        v = {}
        variables[bid] = v

        v["load_start"] = model.NewIntVar(0, horizon, f"ls_{bid}")
        v["load_end"] = model.NewIntVar(0, horizon, f"le_{bid}")
        v["grind_start"] = model.NewIntVar(0, horizon, f"gs_{bid}")
        v["grind_end"] = model.NewIntVar(0, horizon, f"ge_{bid}")
        v["transfer_start"] = model.NewIntVar(0, horizon, f"ts_{bid}")
        v["transfer_end"] = model.NewIntVar(0, horizon, f"te_{bid}")
        v["mix_start"] = model.NewIntVar(0, horizon, f"ms_{bid}")
        v["mix_end"] = model.NewIntVar(0, horizon, f"me_{bid}")
        v["bag_start"] = model.NewIntVar(0, horizon, f"bs_{bid}")
        v["bag_end"] = model.NewIntVar(0, horizon, f"be_{bid}")

        operator_intervals.append(model.NewIntervalVar(v["load_start"], LOADING_MINS, v["load_end"], f"l_{bid}"))
        operator_demands.append(LOADING_WORKERS)
        
        model.Add(v["grind_start"] == v["load_end"])
        grind_int = model.NewIntervalVar(v["load_start"], LOADING_MINS + b["grind"], v["grind_end"], f"g_{bid}")
        generator_grind_intervals.append(grind_int)
        grinder_assignment[bid] = [model.NewBoolVar(f"{bid}_g_{g + 1}") for g in range(GRINDERS)]
        eligible_grinders = set(GRINDER_ELIGIBILITY[b["type"]])
        model.AddExactlyOne([grinder_assignment[bid][g - 1] for g in eligible_grinders])
        for g in range(1, GRINDERS + 1):
            if g not in eligible_grinders:
                model.Add(grinder_assignment[bid][g - 1] == 0)
            grinder_intervals[g - 1].append(
                model.NewOptionalIntervalVar(
                    v["load_start"],
                    LOADING_MINS + b["grind"],
                    v["grind_end"],
                    grinder_assignment[bid][g - 1],
                    f"gopt_{bid}_{g}",
                )
            )
        
        model.Add(v["transfer_start"] >= v["grind_end"])
        model.Add(v["transfer_end"] == v["transfer_start"] + TRANSFER_DOSING_MINS)
        operator_intervals.append(model.NewIntervalVar(v["transfer_start"], TRANSFER_DOSING_MINS, v["transfer_end"], f"t_{bid}"))
        operator_demands.append(TRANSFER_WORKERS)

        model.Add(v["mix_start"] == v["transfer_end"])
        model.Add(v["mix_end"] == v["mix_start"] + b["mix"])
        generator_mix_intervals.append(model.NewIntervalVar(v["transfer_start"], TRANSFER_DOSING_MINS + b["mix"], v["mix_end"], f"mx_{bid}"))
        
        model.Add(v["bag_start"] == v["mix_end"])
        operator_intervals.append(model.NewIntervalVar(v["bag_start"], BAGGING_MINS, v["bag_end"], f"b_{bid}"))
        operator_demands.append(BAGGING_WORKERS)

        mixer_assignment[bid] = [model.NewBoolVar(f"{bid}_m_{m}") for m in range(MIXERS)]
        eligible_mixers = set(MIXER_ELIGIBILITY[b["type"]])
        model.AddExactlyOne([mixer_assignment[bid][m - 1] for m in eligible_mixers])
        for m in range(1, MIXERS + 1):
            if m not in eligible_mixers:
                model.Add(mixer_assignment[bid][m - 1] == 0)

        for m in range(MIXERS):
            assigned = mixer_assignment[bid][m]
            mix_dur = TRANSFER_DOSING_MINS + b["mix"]
            no_overlap_end = model.NewIntVar(0, horizon + 50, f"noe_{bid}_{m}")
            model.Add(no_overlap_end == v["transfer_start"] + mix_dur)
            machine_intervals[m].append(model.NewOptionalIntervalVar(v["transfer_start"], mix_dur, no_overlap_end, assigned, f"opt_{bid}_{m}"))

    for i, first in enumerate(batches):
        for second in batches[i + 1:]:
            first_to_second_cleanout = CLEANOUT_TRANSITIONS.get((first["type"], second["type"]), 0)
            second_to_first_cleanout = CLEANOUT_TRANSITIONS.get((second["type"], first["type"]), 0)
            if not first_to_second_cleanout and not second_to_first_cleanout:
                continue

            for m in range(MIXERS):
                first_before_second = model.NewBoolVar(f"before_{first['id']}_{second['id']}_{m}")
                second_before_first = model.NewBoolVar(f"before_{second['id']}_{first['id']}_{m}")
                first_assigned = mixer_assignment[first["id"]][m]
                second_assigned = mixer_assignment[second["id"]][m]
                model.AddBoolOr([
                    first_before_second,
                    second_before_first,
                    first_assigned.Not(),
                    second_assigned.Not(),
                ])
                model.AddImplication(first_before_second, first_assigned)
                model.AddImplication(first_before_second, second_assigned)
                model.AddImplication(second_before_first, first_assigned)
                model.AddImplication(second_before_first, second_assigned)

                model.Add(
                    variables[second["id"]]["transfer_start"]
                    >= variables[first["id"]]["mix_end"] + first_to_second_cleanout
                ).OnlyEnforceIf(first_before_second)
                model.Add(
                    variables[first["id"]]["transfer_start"]
                    >= variables[second["id"]]["mix_end"] + second_to_first_cleanout
                ).OnlyEnforceIf(second_before_first)

    for p in PRODUCTS:
        b_list = [b["id"] for b in batches if b["type"] == p]
        for i in range(len(b_list) - 1):
            model.Add(variables[b_list[i]]["load_start"] <= variables[b_list[i+1]]["load_start"])

    model.AddCumulative(operator_intervals, operator_demands, workers)
    for intervals in grinder_intervals.values():
        model.AddNoOverlap(intervals)
    model.AddCumulative(generator_grind_intervals, [1] * len(generator_grind_intervals), UPG_GEN_GRIND if upgraded else STD_GEN_GRIND)  
    model.AddCumulative(generator_mix_intervals, [1] * len(generator_mix_intervals), UPG_GEN_MIX if upgraded else STD_GEN_MIX)      
    for m in range(MIXERS): model.AddNoOverlap(machine_intervals[m])

    makespan = model.NewIntVar(0, horizon, "makespan")
    for b in batches: model.Add(makespan >= variables[b["id"]]["bag_end"])
    if makespan_limit is not None:
        model.Add(makespan <= makespan_limit)
    if makespan_limit is None or optimize_with_limit:
        # Capacity search only needs a feasible schedule inside the workday.
        # Removing the optimisation objective makes those repeated checks much faster.
        model.Minimize(makespan)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = (
        SOLVER_TIME_LIMIT if time_limit is None else time_limit
    )
    solver.parameters.random_seed = SOLVER_RANDOM_SEED
    solver.parameters.num_search_workers = SOLVER_SEARCH_WORKERS
    status = solver.Solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {"status": solver.StatusName(status), "makespan": None, "schedule": []}

    schedule = []
    for b in batches:
        v = variables[b["id"]]
        row = {"id": b["id"], "type": b["type"]}
        for key in ("load_start", "load_end", "grind_start", "grind_end", "transfer_start", "transfer_end", "mix_start", "mix_end", "bag_start", "bag_end"):
            row[key] = solver.Value(v[key])
        row["mixer"] = next(m for m in range(MIXERS) if solver.Value(mixer_assignment[b["id"]][m])) + 1
        row["grinder"] = next(g for g in range(GRINDERS) if solver.Value(grinder_assignment[b["id"]][g])) + 1
        schedule.append(row)

    schedule.sort(key=lambda x: x["load_start"])
    actual_makespan = max(row["bag_end"] for row in schedule)
    return {"status": solver.StatusName(status), "makespan": actual_makespan, "schedule": schedule}

def solve_weekly_discrete(
    mix,
    upgraded=False,
    workers=WORKERS,
    include_status=False,
    makespan_limit=None,
    time_limit=None,
    optimize_with_limit=False,
):
    daily_targets = distribute_mix_to_days(mix)
    weekly_schedule = []
    daily_makespans = {}
    statuses = []
    
    for day_index, day_name in enumerate(DAY_NAMES):
        target = daily_targets[day_name]
        result = solve_daily_schedule(
            day_name,
            target,
            upgraded,
            workers,
            makespan_limit=makespan_limit,
            time_limit=time_limit,
            optimize_with_limit=optimize_with_limit,
        )
        statuses.append(result["status"])
        
        if result["makespan"] is None:
            if include_status:
                return None, None, result["status"]
            return None, None
            
        daily_makespans[day_name] = result["makespan"]
        for row in result["schedule"]:
            row["day_index"] = day_index
            weekly_schedule.append(row)
            
    if include_status:
        weekly_status = (
            "OPTIMAL"
            if all(status == "OPTIMAL" for status in statuses)
            else "FEASIBLE"
        )
        return weekly_schedule, daily_makespans, weekly_status
    return weekly_schedule, daily_makespans


def scaled_mix(base_mix, total_batches):
    base_total = sum(base_mix.values())
    scaled = {}
    fractions = []
    for product, quantity in base_mix.items():
        exact = quantity * total_batches / base_total
        whole = int(exact)
        scaled[product] = whole
        fractions.append((exact - whole, product))

    for _, product in sorted(fractions, reverse=True)[:total_batches - sum(scaled.values())]:
        scaled[product] += 1
    return scaled


def _capacity_mix_exceeds_simple_bounds(daily_mix, upgraded, workers):
    """Reject workloads that cannot fit even before sequencing is considered."""
    grinding_limit = UPG_GEN_GRIND if upgraded else STD_GEN_GRIND
    mixing_limit = UPG_GEN_MIX if upgraded else STD_GEN_MIX
    grinding_work = sum(
        quantity * (LOADING_MINS + PROCESS_TIMES[product]["grind"])
        for product, quantity in daily_mix.items()
    )
    mixing_work = sum(
        quantity * (TRANSFER_DOSING_MINS + PROCESS_TIMES[product]["mix"])
        for product, quantity in daily_mix.items()
    )
    operator_work = sum(daily_mix.values()) * (
        LOADING_MINS * LOADING_WORKERS
        + TRANSFER_DOSING_MINS * TRANSFER_WORKERS
        + BAGGING_MINS * BAGGING_WORKERS
    )
    if grinding_work > grinding_limit * STANDARD_WORK_MINS:
        return True
    if mixing_work > mixing_limit * STANDARD_WORK_MINS:
        return True
    if operator_work > workers * STANDARD_WORK_MINS:
        return True
    if grinding_work > GRINDERS * STANDARD_WORK_MINS:
        return True
    if mixing_work > MIXERS * STANDARD_WORK_MINS:
        return True

    for product, quantity in daily_mix.items():
        grind_work = quantity * (LOADING_MINS + PROCESS_TIMES[product]["grind"])
        mix_work = quantity * (TRANSFER_DOSING_MINS + PROCESS_TIMES[product]["mix"])
        if grind_work > len(GRINDER_ELIGIBILITY[product]) * STANDARD_WORK_MINS:
            return True
        if mix_work > len(MIXER_ELIGIBILITY[product]) * STANDARD_WORK_MINS:
            return True
    return False


def find_max_no_ot_capacity(base_mix, upgraded, workers=WORKERS, upper_bound=150):
    # Search the full feasible range.  Starting at the requested workload meant
    # that an over-capacity saved case could return no result even though a
    # smaller no-overtime boundary existed.
    lower = 1
    best = None
    while lower <= upper_bound:
        candidate = (lower + upper_bound) // 2
        candidate_mix = scaled_mix(base_mix, candidate)
        daily_targets = distribute_mix_to_days(candidate_mix)
        if any(
            _capacity_mix_exceeds_simple_bounds(daily_mix, upgraded, workers)
            for daily_mix in daily_targets.values()
        ):
            no_ot = False
            daily_makespans = None
        else:
            schedule, daily_makespans = solve_weekly_discrete(
                candidate_mix,
                upgraded,
                workers,
                makespan_limit=STANDARD_WORK_MINS,
                time_limit=CAPACITY_SOLVER_TIME_LIMIT,
            )
            no_ot = schedule is not None and all(
                makespan <= STANDARD_WORK_MINS for makespan in daily_makespans.values()
            )
        if no_ot:
            best = (candidate, candidate_mix, daily_makespans)
            lower = candidate + 1
        else:
            upper_bound = candidate - 1

    if best is not None:
        batches, candidate_mix, feasibility_finishes = best
        # Produce ordinary optimised finish times once, after the boundary is known.
        schedule, optimised_finishes = solve_weekly_discrete(
            candidate_mix,
            upgraded,
            workers,
            time_limit=SOLVER_TIME_LIMIT,
        )
        if schedule is not None and all(
            finish <= STANDARD_WORK_MINS for finish in optimised_finishes.values()
        ):
            best = (batches, candidate_mix, optimised_finishes)
        else:
            best = (batches, candidate_mix, feasibility_finishes)
    return best

def print_detailed_schedule(desc, schedule, daily_makespans):
    print(f"\nDETAILED SCHEDULE: {desc}", flush=True)
    for day_index, day_name in enumerate(DAY_NAMES):
        rows = [r for r in schedule if r["day_index"] == day_index]
        if not rows: continue
        
        makespan = daily_makespans[day_name]
        ot_mins = max(0, makespan - STANDARD_WORK_MINS)
        shift_end = format_clock_time(makespan)
        ot_text = f"(Includes {ot_mins} mins OT)" if ot_mins > 0 else "(Standard Shift)"
        
        print(f"\n--- {day_name} | Shift Ends: {shift_end} {ot_text} ---", flush=True)
        print(f"{'Batch':<11} {'Product':<10} {'Mixer':<6} | {'Loading':<17} | {'Grinding':<17} | {'Transfer':<17} | {'Mixing':<17} | {'Bagging':<17}", flush=True)
        print("-" * 135, flush=True)
        
        for r in rows:
            ls = format_clock_time(r['load_start'])
            le = format_clock_time(r['load_end'])
            gs = format_clock_time(r['grind_start'])
            ge = format_clock_time(r['grind_end'])
            ts = format_clock_time(r['transfer_start'])
            te = format_clock_time(r['transfer_end'])
            ms = format_clock_time(r['mix_start'])
            me = format_clock_time(r['mix_end'])
            bs = format_clock_time(r['bag_start'])
            be = format_clock_time(r['bag_end'])
            print(f"{r['id']:<11} {r['type']:<10} M{r['mixer']:<5} | {ls}-{le:<8} | {gs}-{ge:<8} | {ts}-{te:<8} | {ms}-{me:<8} | {bs}-{be}", flush=True)


def write_csv(path, rows):
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def export_excel(
    path,
    observed_rows,
    nominal_rows,
    simulation_summary_rows,
    simulation_replication_rows,
    capacity_rows,
    sensitivity_rows,
    utilization_rows,
    validation_rows,
    summary_rows,
    worker_requirement_rows,
    representative_schedule,
):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.table import Table, TableStyleInfo
    except ImportError:
        print(
            "Excel workbook skipped because openpyxl is not installed; "
            "CSV files remain available.",
            flush=True,
        )
        return

    sheets = {
        "Example weekly": observed_rows,
        "Example daily": [
            {
                "week": row["week"],
                "day": row["day"],
                "total_batches": sum(row.get(product, 0) for product in PRODUCTS),
                **{product: row.get(product, 0) for product in PRODUCTS},
            }
            for row in OBSERVED_DAILY_PRODUCTION
        ],
        "Results summary": summary_rows,
        "Nominal scenarios": nominal_rows,
        "Capacity": capacity_rows,
        "Worker sensitivity": sensitivity_rows,
        "Minimum workers": worker_requirement_rows,
        "Utilization": utilization_rows,
        "Simulation summary": simulation_summary_rows,
        "Simulation replications": simulation_replication_rows,
        "Validation": validation_rows,
        "Representative schedule": representative_schedule or [],
    }

    workbook = Workbook()
    workbook.remove(workbook.active)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    table_number = 1

    for sheet_name, rows in sheets.items():
        worksheet = workbook.create_sheet(sheet_name[:31])
        if not rows:
            worksheet.append(["No results"])
            continue
        headers = list(rows[0])
        worksheet.append(headers)
        for cell in worksheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for row in rows:
            worksheet.append([row.get(header, "") for header in headers])
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        for index, header in enumerate(headers, start=1):
            values = [str(worksheet.cell(row, index).value or "") for row in range(1, worksheet.max_row + 1)]
            worksheet.column_dimensions[get_column_letter(index)].width = min(
                max(len(value) for value in values) + 2,
                42,
            )
        if worksheet.max_row > 1:
            table = Table(
                displayName=f"Table{table_number}",
                ref=worksheet.dimensions,
            )
            table.tableStyleInfo = TableStyleInfo(
                name="TableStyleMedium2",
                showFirstColumn=False,
                showLastColumn=False,
                showRowStripes=True,
                showColumnStripes=False,
            )
            worksheet.add_table(table)
            table_number += 1

    workbook.save(path)


def export_results(
    output_dir,
    nominal_rows,
    simulation_summary_rows,
    simulation_replication_rows,
    capacity_rows,
    sensitivity_rows,
    utilization_rows,
    validation_rows,
    worker_requirement_rows,
    representative_schedule,
):
    output_dir.mkdir(parents=True, exist_ok=True)
    if not EXPORT_CSV_FILES:
        for filename in (
            "observed_weekly_production.csv",
            "nominal_scenarios.csv",
            "simulation_summary.csv",
            "simulation_replications.csv",
            "capacity_comparison.csv",
            "worker_sensitivity.csv",
            "minimum_workers.csv",
            "resource_utilization.csv",
            "validation_and_assumptions.csv",
            "results_summary.csv",
        ):
            csv_path = output_dir / filename
            if csv_path.exists():
                csv_path.unlink()
    for figure_path in output_dir.glob("*.png"):
        figure_path.unlink()
    observed_rows = []
    for week in OBSERVED_WEEKLY_PRODUCTION:
        observed_rows.append(
            {
                "week": week["week"],
                "total_batches": sum(week.get(product, 0) for product in PRODUCTS),
                **{product: week.get(product, 0) for product in PRODUCTS},
            }
        )

    if EXPORT_CSV_FILES:
        write_csv(output_dir / "observed_weekly_production.csv", observed_rows)
        write_csv(output_dir / "nominal_scenarios.csv", nominal_rows)
        write_csv(output_dir / "simulation_summary.csv", simulation_summary_rows)
        write_csv(output_dir / "simulation_replications.csv", simulation_replication_rows)
        write_csv(output_dir / "capacity_comparison.csv", capacity_rows)
        write_csv(output_dir / "worker_sensitivity.csv", sensitivity_rows)
        write_csv(output_dir / "resource_utilization.csv", utilization_rows)
        write_csv(output_dir / "validation_and_assumptions.csv", validation_rows)
    if EXPORT_CSV_FILES:
        write_csv(output_dir / "minimum_workers.csv", worker_requirement_rows)

    summary_rows = []
    for row in nominal_rows:
        summary_rows.append(
            {
                "scenario": row["scenario"],
                "batches": row["batches"],
                "configuration": row["generator"],
                "solver": row["solver_status"],
                "schedule_check": row["validation"],
                "latest_finish_active_minutes": row["max_daily_finish_minutes"],
                "planned_overtime_minutes": row["total_overtime_minutes"],
                "bottleneck": row["bottleneck"],
            }
        )
    if EXPORT_CSV_FILES:
        write_csv(output_dir / "results_summary.csv", summary_rows)
    export_excel(
        output_dir / "production_analysis_results.xlsx",
        observed_rows,
        nominal_rows,
        simulation_summary_rows,
        simulation_replication_rows,
        capacity_rows,
        sensitivity_rows,
        utilization_rows,
        validation_rows,
        summary_rows,
        worker_requirement_rows,
        representative_schedule,
    )

    workbook_path = output_dir / "production_analysis_results.xlsx"
    print(
        f"Workbook exported to {workbook_path}; "
        f"separate CSV export={'enabled' if EXPORT_CSV_FILES else 'disabled'}.",
        flush=True,
    )

# ============================================================
# 5. SIMPY SHIFT-AWARE SIMULATION (WITH DISRUPTIONS & HALTS)
# ============================================================

class Mixer:
    def __init__(self, name):
        self.name = name
        self.previous_product = None

def calculate_active_time(t1, t2, makespans, overtime_minutes=0):
    active_mins = 0.0
    for current_day in range(int(t1 // 1440), int(t2 // 1440) + 1):
        if current_day % 7 >= 5:
            continue
        shift_start = current_day * 24 * 60 + PREPARATION_MINS
        shift_end = current_day * 24 * 60 + _case_close_offset(current_day, overtime_minutes)
        
        overlap_start = max(t1, shift_start)
        overlap_end = min(t2, shift_end)
        if overlap_start < overlap_end:
            active_mins += (overlap_end - overlap_start)
    return active_mins

class ShiftCutoff(Exception):
    pass


def _next_case_open(day):
    """Next Monday-Friday opening, using absolute day indices."""
    day += 1
    while day % 7 >= 5:
        day += 1
    return day * 1440 + PREPARATION_MINS


def _case_close_offset(day, overtime_minutes=0):
    """Close on a weekday, including the configured daily overtime allowance."""
    return PREPARATION_MINS + STANDARD_WORK_MINS + (overtime_minutes if day % 7 < 5 else 0)


def wait_for_full_operation_window(env, duration, day_index, active_shift_length, allow_friday_overtime=False, overtime_minutes=0):
    """Wait until an entire processing step can begin and finish in one operating window.

    This represents deferred, identified work-in-process: an operation that cannot
    fit before close is not started and does not hold its machine overnight.
    """
    while True:
        current_day = int(env.now // (24 * 60))
        within_day = env.now - (current_day * 24 * 60)
        if current_day % 7 >= 5:
            yield env.timeout(_next_case_open(current_day) - env.now)
            continue
        if current_day < day_index:
            yield env.timeout((day_index * 24 * 60 + PREPARATION_MINS) - env.now)
            continue
        if within_day < PREPARATION_MINS:
            yield env.timeout(PREPARATION_MINS - within_day)
            continue
        effective_shift_length = _case_close_offset(current_day, overtime_minutes)
        if duration > STANDARD_WORK_MINS + overtime_minutes:
            raise ValueError('Operation exceeds the permitted daily production window including overtime')
        if within_day + duration <= effective_shift_length:
            return
        if current_day == 4 and not allow_friday_overtime:
            raise ShiftCutoff
        yield env.timeout(_next_case_open(current_day) - env.now)


def shift_aware_work(env, duration, day_index, active_shift_length, allow_friday_overtime=False, overtime_minutes=0):
    remaining = float(duration)
    while remaining > 1e-9:
        current_day = int(env.now // (24 * 60))
        within_day = env.now - (current_day * 24 * 60)
        if current_day % 7 >= 5:
            yield env.timeout(_next_case_open(current_day) - env.now)
            continue
        
        if current_day < day_index:
            yield env.timeout((day_index * 24 * 60 + PREPARATION_MINS) - env.now)
            continue
            
        if within_day < PREPARATION_MINS:
            yield env.timeout(PREPARATION_MINS - within_day)
            continue
            
        effective_shift_length = _case_close_offset(current_day, overtime_minutes)

        if within_day >= effective_shift_length:
            if current_day == 4 and not allow_friday_overtime:
                raise ShiftCutoff
            yield env.timeout(_next_case_open(current_day) - env.now)
            continue

        available = effective_shift_length - within_day
        worked = min(remaining, available)
        yield env.timeout(worked)
        remaining -= worked

def run_simulation(
    schedule,
    daily_makespans,
    upgraded=False,
    workers=WORKERS,
    disruption_type="none",
    fail_prob=0.0,
    seed=42,
    allow_friday_overtime=False,
    overtime_minutes=0,
):
    if type(overtime_minutes) is not int or overtime_minutes < 0:
        raise ValueError('Overtime must be a non-negative whole number of minutes')
    # Preserve the existing helper signatures inside the simulator while passing
    # the selected operating calendar to every operation and repair.
    def wait_for_full_operation_window(env, duration, day_index, active_shift_length, projection=False):
        return globals()['wait_for_full_operation_window'](
            env, duration, day_index, active_shift_length, projection, overtime_minutes)

    def shift_aware_work(env, duration, day_index, active_shift_length, projection=False):
        return globals()['shift_aware_work'](
            env, duration, day_index, active_shift_length, projection, overtime_minutes)

    random.seed(seed)
    disruptions = normalize_disruptions(disruption_type)
    env = simpy.Environment()
    
    operators = simpy.Container(env, init=workers, capacity=workers)
    gen_grind = simpy.Resource(env, capacity=UPG_GEN_GRIND if upgraded else STD_GEN_GRIND)
    gen_mix = simpy.Resource(env, capacity=UPG_GEN_MIX if upgraded else STD_GEN_MIX)
    grinder_resources = {g: simpy.Resource(env, capacity=1) for g in range(1, GRINDERS + 1)}
    mixer_resources = {m: simpy.Resource(env, capacity=1) for m in range(1, MIXERS + 1)}
    mixers_state = {m: Mixer(f"M{m}") for m in range(1, MIXERS + 1)}

    # Preserve each planned machine sequence under disruption. Waiting on the
    # previous batch prevents a later batch from overtaking it after a delay.
    grinder_done = {id(row): env.event() for row in schedule}
    mixer_done = {id(row): env.event() for row in schedule}
    grinder_predecessor, mixer_predecessor = {}, {}
    def planned_time(row, key):
        return row['day_index'] * 1440 + PREPARATION_MINS + row.get(key, row['load_start'])
    for machine in grinder_resources:
        rows = sorted((row for row in schedule if row['grinder'] == machine),
                      key=lambda row: planned_time(row, 'load_start'))
        for previous, current in zip(rows, rows[1:]):
            grinder_predecessor[id(current)] = grinder_done[id(previous)]
    for machine in mixer_resources:
        rows = sorted((row for row in schedule if row['mixer'] == machine),
                      key=lambda row: planned_time(row, 'transfer_start'))
        for previous, current in zip(rows, rows[1:]):
            mixer_predecessor[id(current)] = mixer_done[id(previous)]

    completed_count = 0
    completed_times = []
    incomplete_count = 0
    
    metrics = {
        "worker_mins": 0.0,
        "grinder_mins": 0.0,
        "mixer_mins": 0.0,
        "stoppage_count": 0,
        "grinding_material_delay_count": 0,
        "mixing_material_delay_count": 0,
        "mixer_wait_times": [],
        "completion_times_by_scheduled_day": {day: [] for day in DAY_NAMES},
        "completion_times_by_planned_finish_day": {day: [] for day in DAY_NAMES},
        "operation_completions_by_planned_day": {day: [] for day in DAY_NAMES},
    }

    def record_operation_completion(batch, end_key):
        """Track each operation by its planned completion day, including carryover."""
        planned_day = int(planned_time(batch, end_key) // 1440)
        if 0 <= planned_day < len(DAY_NAMES):
            metrics['operation_completions_by_planned_day'][DAY_NAMES[planned_day]].append(env.now)

    def acquire_for_window(resources, worker_count, duration_fn, day_index, projection):
        """Acquire resources without retaining them past closing; retry next workday."""
        if worker_count > workers:
            raise ValueError('Required workers exceed the available worker pool')
        while True:
            duration = duration_fn()
            yield from wait_for_full_operation_window(
                env, duration, day_index, PREPARATION_MINS + STANDARD_WORK_MINS, projection
            )
            day = int(env.now // 1440)
            close = day * 1440 + _case_close_offset(day, overtime_minutes)
            acquired = []
            workers_acquired = False
            try:
                for resource in resources:
                    request = resource.request()
                    outcome = yield request | env.timeout(max(0, close - env.now))
                    if request not in outcome:
                        request.cancel()
                        break
                    acquired.append((resource, request))
                else:
                    if worker_count:
                        worker_request = operators.get(worker_count)
                        outcome = yield worker_request | env.timeout(max(0, close - env.now))
                        if worker_request in outcome:
                            workers_acquired = True
                        else:
                            worker_request.cancel()
                    if (not worker_count or workers_acquired) and env.now + duration_fn() <= close:
                        return acquired, worker_count if workers_acquired else 0
            except BaseException:
                if workers_acquired:
                    operators.put(worker_count)
                for resource, request in reversed(acquired):
                    resource.release(request)
                raise
            if workers_acquired:
                yield operators.put(worker_count)
            for resource, request in reversed(acquired):
                resource.release(request)
            day = int(env.now // 1440)
            if day == 4 and not projection:
                raise ShiftCutoff
            yield env.timeout(_next_case_open(day) - env.now)

    def release_resources(acquired):
        for resource, request in reversed(acquired):
            resource.release(request)

    def prepare_mixer(b, active_shift_length):
        """Clean during the available gap after the preceding mixer operation."""
        try:
            if id(b) in mixer_predecessor:
                yield mixer_predecessor[id(b)]
            mixer = mixers_state[b['mixer']]
            required = CLEANOUT_TRANSITIONS.get((mixer.previous_product, b['type']), 0)
            if required:
                locks, _ = yield from acquire_for_window(
                    [mixer_resources[b['mixer']]], 0,
                    lambda: CLEANOUT_TRANSITIONS.get((mixer.previous_product, b['type']), 0),
                    b['day_index'], allow_friday_overtime)
                try:
                    required = CLEANOUT_TRANSITIONS.get((mixer.previous_product, b['type']), 0)
                    if required:
                        yield from shift_aware_work(env, required, b['day_index'], active_shift_length, allow_friday_overtime)
                        mixer.previous_product = None
                finally:
                    release_resources(locks)
            return True
        except ShiftCutoff:
            return False

    def scheduled_batch_process(b):
        nonlocal completed_count, incomplete_count
        product = b["type"]
        d_idx = b["day_index"]
        
        required_makespan = daily_makespans[DAY_NAMES[d_idx]]
        active_shift_length = max(PREPARATION_MINS + STANDARD_WORK_MINS, PREPARATION_MINS + required_makespan)
        planned_start = (d_idx * 24 * 60) + PREPARATION_MINS + b["load_start"]
        
        if env.now < planned_start:
            yield env.timeout(planned_start - env.now)
        mixer_prepared = env.process(prepare_mixer(b, active_shift_length))
            
        def manual_duration(base_duration):
            # Fatigue is a within-shift effect. If disruption-related work carries
            # into a later operating day, the next shift starts rested rather than
            # inheriting the elapsed calendar time from the original schedule day.
            current_time_in_shift = (env.now % (24 * 60)) - PREPARATION_MINS
            fatigue_multiplier = (
                FATIGUE_MULTIPLIER
                if "worker_fatigue" in disruptions and current_time_in_shift >= FATIGUE_START_MINS
                else 1.0
            )
            return base_duration * fatigue_multiplier

        try:
            if id(b) in grinder_predecessor:
                yield grinder_predecessor[id(b)]
            if "material_delay" in disruptions and random.random() < MATERIAL_DELAY_PROBABILITY:
                metrics['grinding_material_delay_count'] += 1
                yield from shift_aware_work(
                    env,
                    random.uniform(MATERIAL_DELAY_MIN_MINS, MATERIAL_DELAY_MAX_MINS),
                    d_idx,
                    active_shift_length,
                    allow_friday_overtime,
                )

            # Defer work that cannot fit before taking the grinder.
            yield from wait_for_full_operation_window(
                env,
                LOADING_MINS + PROCESS_TIMES[product]["grind"],
                d_idx,
                active_shift_length,
                allow_friday_overtime,
            )
        except ShiftCutoff:
            incomplete_count += 1
            return
        req_grinder = grinder_resources[b["grinder"]]
        try:
            acquired, held_workers = yield from acquire_for_window(
                [req_grinder, gen_grind], LOADING_WORKERS,
                lambda: manual_duration(LOADING_MINS) + PROCESS_TIMES[product]['grind'],
                d_idx, allow_friday_overtime,
            )
            active_fail_prob = fail_prob if "bearing_failure" in disruptions else 0.0
            grinding_failure = random.random() < active_fail_prob
            try:
                actual_loading = manual_duration(LOADING_MINS)
                yield from shift_aware_work(env, actual_loading, d_idx, active_shift_length, allow_friday_overtime)
                record_operation_completion(b, 'load_end')
                metrics['worker_mins'] += actual_loading * LOADING_WORKERS
                yield operators.put(held_workers)
                held_workers = 0
                if not grinding_failure:
                    actual_grind = PROCESS_TIMES[product]['grind']
                    yield from shift_aware_work(env, actual_grind, d_idx, active_shift_length, allow_friday_overtime)
                    metrics['grinder_mins'] += actual_grind
            finally:
                if held_workers:
                    operators.put(held_workers)
                if grinding_failure:
                    # Keep the broken grinder unavailable, but release its power slot.
                    release_resources(acquired[1:])
                else:
                    release_resources(acquired)

            if grinding_failure:
                # Broken equipment remains unavailable while the repair is in progress.
                try:
                    metrics['stoppage_count'] += 1
                    yield from shift_aware_work(env, REPAIR_MINS, d_idx, active_shift_length, allow_friday_overtime)
                finally:
                    release_resources(acquired[:1])
                grind_locks, _ = yield from acquire_for_window(
                    [req_grinder, gen_grind], 0, lambda: PROCESS_TIMES[product]['grind'],
                    d_idx, allow_friday_overtime,
                )
                try:
                    actual_grind = PROCESS_TIMES[product]['grind']
                    yield from shift_aware_work(env, actual_grind, d_idx, active_shift_length, allow_friday_overtime)
                    metrics['grinder_mins'] += actual_grind
                finally:
                    release_resources(grind_locks)

            record_operation_completion(b, 'grind_end')
            grinder_done[id(b)].succeed()

            planned_transfer = planned_time(b, 'transfer_start')
            if env.now < planned_transfer:
                yield env.timeout(planned_transfer - env.now)
            # Mixing ingredients may be staged while the preceding batch uses
            # the mixer; no mixer, power slot or workers are held during this wait.
            if ("material_delay" in disruptions and MIX_MATERIAL_DELAY_PROBABILITY > 0
                    and random.random() < MIX_MATERIAL_DELAY_PROBABILITY):
                metrics['mixing_material_delay_count'] += 1
                yield from shift_aware_work(env, random.uniform(MIX_MATERIAL_DELAY_MIN_MINS,
                                                               MIX_MATERIAL_DELAY_MAX_MINS),
                                            d_idx, active_shift_length, allow_friday_overtime)
            if id(b) in mixer_predecessor:
                yield mixer_predecessor[id(b)]
            if not (yield mixer_prepared):
                raise ShiftCutoff

            m_id = b["mixer"]
            mixer = mixers_state[m_id]
            wait_start = env.now

            # Reserve enough time for a possible cleanout before requesting the
            # mixer. The actual need is checked after the machine is obtained,
            # because another queued batch may have changed its prior product.
            potential_cleaning_duration = max(
                (duration for (source, target), duration in CLEANOUT_TRANSITIONS.items() if target == product and source != product),
                default=0,
            )
            yield from wait_for_full_operation_window(
                env,
                potential_cleaning_duration + TRANSFER_DOSING_MINS + PROCESS_TIMES[product]["mix"],
                d_idx,
                active_shift_length,
                allow_friday_overtime,
            )
        
            mixing_failure = random.random() < active_fail_prob
            failure_handled = False
            while True:
                # First secure the mixer long enough to inspect/perform cleanout.
                mixer_locks, _ = yield from acquire_for_window(
                    [mixer_resources[m_id]], 0,
                    lambda: CLEANOUT_TRANSITIONS.get((mixer.previous_product, product), 0),
                    d_idx, allow_friday_overtime,
                )
                try:
                    required_cleaning = CLEANOUT_TRANSITIONS.get((mixer.previous_product, product), 0)
                    if required_cleaning:
                        yield from shift_aware_work(env, required_cleaning, d_idx, active_shift_length, allow_friday_overtime)
                        # A cleaned machine has no preceding product for the next transition.
                        mixer.previous_product = None
                    if mixing_failure and not failure_handled:
                        metrics['stoppage_count'] += 1
                        failure_handled = True
                        yield from shift_aware_work(env, REPAIR_MINS, d_idx, active_shift_length, allow_friday_overtime)
                finally:
                    release_resources(mixer_locks)

                mix_locks, held_workers = yield from acquire_for_window(
                    [mixer_resources[m_id], gen_mix], TRANSFER_WORKERS,
                    lambda: manual_duration(TRANSFER_DOSING_MINS) + PROCESS_TIMES[product]['mix'],
                    d_idx, allow_friday_overtime,
                )
                try:
                    # Another queued batch may have used the mixer after cleanout.
                    if CLEANOUT_TRANSITIONS.get((mixer.previous_product, product), 0):
                        continue
                    metrics['mixer_wait_times'].append(calculate_active_time(wait_start, env.now, daily_makespans, overtime_minutes))
                    actual_transfer = manual_duration(TRANSFER_DOSING_MINS)
                    yield from shift_aware_work(env, actual_transfer, d_idx, active_shift_length, allow_friday_overtime)
                    record_operation_completion(b, 'transfer_end')
                    metrics['worker_mins'] += actual_transfer * TRANSFER_WORKERS
                    yield operators.put(held_workers)
                    held_workers = 0
                    actual_mix = PROCESS_TIMES[product]['mix']
                    yield from shift_aware_work(env, actual_mix, d_idx, active_shift_length, allow_friday_overtime)
                    record_operation_completion(b, 'mix_end')
                    metrics['mixer_mins'] += actual_mix
                    mixer.previous_product = product
                    mixer_done[id(b)].succeed()
                    break
                finally:
                    if held_workers:
                        operators.put(held_workers)
                    release_resources(mix_locks)

            bag_locks, held_workers = yield from acquire_for_window(
                [], BAGGING_WORKERS, lambda: manual_duration(BAGGING_MINS),
                d_idx, allow_friday_overtime,
            )
            actual_bagging = manual_duration(BAGGING_MINS)
            try:
                yield from shift_aware_work(
                    env,
                    actual_bagging,
                    d_idx,
                    active_shift_length,
                    allow_friday_overtime,
                )
                record_operation_completion(b, 'bag_end')
                metrics["worker_mins"] += actual_bagging * BAGGING_WORKERS
            finally:
                operators.put(held_workers)
        
            completed_count += 1
            completed_times.append(env.now)
            metrics["completion_times_by_scheduled_day"][DAY_NAMES[d_idx]].append(env.now)
            planned_finish_day = int((d_idx * 1440 + PREPARATION_MINS + b.get('bag_end', b['load_start'])) // 1440)
            if planned_finish_day < len(DAY_NAMES):
                metrics['completion_times_by_planned_finish_day'][DAY_NAMES[planned_finish_day]].append(env.now)
        except ShiftCutoff:
            incomplete_count += 1

    def factory_spawner():
        for row in sorted(schedule, key=lambda x: (x["day_index"], x["load_start"])):
            env.process(scheduled_batch_process(row))
            yield env.timeout(0)

    env.process(factory_spawner())
    if allow_friday_overtime:
        env.run()
    else:
        env.run(until=FRIDAY_CUTOFF_MINUTES + 1)
    
    incomplete_count = len(schedule) - completed_count
    finish_time = max(completed_times) if completed_times else FRIDAY_CUTOFF_MINUTES
    extra_hours = max(0.0, (finish_time - FRIDAY_CUTOFF_MINUTES) / 60.0)
    return finish_time, completed_count, incomplete_count, extra_hours, metrics

# ============================================================
# 6. MASTER EXECUTION
# ============================================================

def execute_analysis():
    output_dir = Path(__file__).with_name("analysis_results")
    nominal_rows = []
    simulation_summary_rows = []
    simulation_replication_rows = []
    capacity_rows = []
    sensitivity_rows = []
    worker_requirement_rows = []
    utilization_rows = []
    validation_rows = []

    print("Solving nominal CP-SAT schedules...", flush=True)
    observed_summary = observed_mix_summary(OBSERVED_WEEKLY_PRODUCTION)
    observed_capacity_mix = scaled_mix(
        observed_summary["pooled_mix"],
        round(observed_summary["mean_weekly_batches"]),
    )
    print(
        "Fictional example four-week pooled mix: "
        + ", ".join(
            f"{product}={observed_summary['pooled_mix'][product]} "
            f"({observed_summary['pooled_percentages'][product]:.1f}%)"
            for product in PRODUCTS
        ),
        flush=True,
    )
    print(
        "Fictional example weekly totals: "
        + ", ".join(str(total) for total in observed_summary["weekly_totals"])
        + f" | mean={observed_summary['mean_weekly_batches']:.2f} batches",
        flush=True,
    )
    print(f"Capacity-search reference mix: {observed_capacity_mix}", flush=True)
    daily_data_errors = validate_observed_daily_totals(
        OBSERVED_WEEKLY_PRODUCTION,
        OBSERVED_DAILY_PRODUCTION,
    )
    print(
        "Example daily-to-weekly reconciliation: "
        + ("PASS" if not daily_data_errors else "; ".join(daily_data_errors)),
        flush=True,
    )
    validation_rows.append(
        {
            "category": "Data validation",
            "item": "Daily-to-weekly production reconciliation",
            "result": "PASS" if not daily_data_errors else "FAIL",
            "detail": (
                "All example daily product totals equal the corresponding weekly totals."
                if not daily_data_errors
                else "; ".join(daily_data_errors)
            ),
        }
    )
    validation_rows.extend(
        [
            {
                "category": "Assumption",
                "item": "Simulation replication count",
                "result": str(REPLICATIONS),
                "detail": "Independent replications per workload and disruption combination.",
            },
            {
                "category": "Assumption",
                "item": "Equipment capacity configurations",
                "result": "Modelled scenarios: 2G/4M and 3G/6M",
                "detail": "These are analytical resource limits, not manufacturer nameplate ratings.",
            },
            {
                "category": "Assumption",
                "item": "Material delay",
                "result": "20% chance",
                "detail": "Additional loading delay sampled uniformly from 5 to 15 minutes.",
            },
            {
                "category": "Assumption",
                "item": "Worker fatigue",
                "result": "15% slower",
                "detail": "Applied to manual tasks after five active hours.",
            },
            {
                "category": "Assumption",
                "item": "Bearing failure",
                "result": "5% per affected operation",
                "detail": "Applied independently to grinding and mixing operations in the stress test.",
            },
            {
                "category": "Limitation",
                "item": "Simulation rescheduling",
                "result": "Not included",
                "detail": "The simulation replays planned releases rather than dynamically rescheduling after disruptions.",
            },
            {
                "category": "Limitation",
                "item": "Solver optimality",
                "result": f"{SOLVER_TIME_LIMIT:.1f}-second limit",
                "detail": "FEASIBLE schedules are valid solutions but are not necessarily proven optimal.",
            },
        ]
    )
    print(
        "The fictional example weekday distribution is used for generated daily targets.",
        flush=True,
    )
    scenario_cache = {}
    scenario_status = {}
    for idx in MODEL_SCENARIO_INDICES:
        desc, mix, upgraded, workers, fail_prob = SCENARIOS[idx]
        print(f"  -> Building {desc}...", end="", flush=True)
        sched, daily, status = solve_weekly_discrete(
            mix,
            upgraded,
            workers,
            include_status=True,
        )
        scenario_cache[idx] = (sched, daily)
        scenario_status[idx] = status
        print(" Done.", flush=True)

    # ---------------------------------------------------------
    # PHASE 1: DETAILED DAILY SCHEDULES (ALL SCENARIOS)
    # ---------------------------------------------------------
    print("\n" + "=" * 135, flush=True)
    print("PHASE 1: NOMINAL DAILY SCHEDULE BREAKDOWNS", flush=True)
    print("=" * 135, flush=True)
    
    for idx in PHASE_1_DETAIL_INDICES:
        desc, mix, upgraded, workers, fail_prob = SCENARIOS[idx]
        schedule, daily_makespans = scenario_cache[idx]
        if schedule:
            validation_errors = validate_schedule(
                schedule,
                daily_makespans,
                expected_mix=mix,
                workers=workers,
                upgraded=upgraded,
            )
            utilization = schedule_utilization(schedule, daily_makespans, workers, upgraded)
            bottleneck = max(utilization, key=utilization.get)
            validation_status = "PASS" if not validation_errors else f"FAIL ({len(validation_errors)} errors)"
            schedule_status = schedule_feasibility_label(daily_makespans)
            nominal_rows.append(
                {
                    "scenario": desc,
                    "batches": sum(mix.values()),
                    "generator": "Upgraded" if upgraded else "Standard",
                    "workers": workers,
                    "solver_status": scenario_status[idx],
                    "validation": validation_status,
                    "schedule_status": schedule_status,
                    "max_daily_finish_minutes": max(daily_makespans.values()),
                    "total_overtime_minutes": sum(
                        max(0, makespan - STANDARD_WORK_MINS)
                        for makespan in daily_makespans.values()
                    ),
                    "bottleneck": bottleneck,
                    "bottleneck_utilization_percent": round(
                        utilization[bottleneck], 2
                    ),
                }
            )
            utilization_rows.append(
                {
                    "scenario": desc,
                    **{
                        resource: round(value, 2)
                        for resource, value in utilization.items()
                    },
                }
            )
            validation_rows.append(
                {
                    "category": "Schedule validation",
                    "item": desc,
                    "result": f"{validation_status}; {schedule_status}",
                    "detail": (
                        f"Solver={scenario_status[idx]}; "
                        f"{sum(mix.values())} expected product batches; "
                        f"highest utilization={bottleneck}."
                    ),
                }
            )
            print(
                f"\nSolver status: {scenario_status[idx]} | "
                f"Schedule checks: {validation_status} | {schedule_status} | "
                f"Highest planned utilization: {bottleneck} ({utilization[bottleneck]:.1f}%)",
                flush=True,
            )
            if PRINT_DETAILED_SCHEDULES:
                print_detailed_schedule(desc, schedule, daily_makespans)
            print("=" * 135, flush=True)

    # ---------------------------------------------------------
    # PHASE 2: CP-SAT THEORETICAL MATH VALIDATION
    # ---------------------------------------------------------
    print("\n\n" + "=" * 135, flush=True)
    print("PHASE 2: NOMINAL CP-SAT THEORETICAL MATH VALIDATION", flush=True)
    print("=" * 135, flush=True)
    
    for idx in NOMINAL_SCENARIO_INDICES:
        desc, mix, upgraded, workers, fail_prob = SCENARIOS[idx]
        schedule, daily_makespans = scenario_cache[idx]
        if not schedule:
            continue
            
        print(f"\nScenario: {desc}", flush=True)
        total_batches = sum(mix.values())
        theo_grind = sum(mix[p] * PROCESS_TIMES[p]["grind"] for p in mix)
        theo_mix = sum(mix[p] * PROCESS_TIMES[p]["mix"] for p in mix)
        theo_worker_mins = (total_batches * LOADING_MINS * LOADING_WORKERS) + \
                           (total_batches * TRANSFER_DOSING_MINS * TRANSFER_WORKERS) + \
                           (total_batches * BAGGING_MINS * BAGGING_WORKERS)

        sched_grind = sum(r['grind_end'] - r['grind_start'] for r in schedule)
        sched_mix = sum(r['mix_end'] - r['mix_start'] for r in schedule)
        sched_worker_mins = sum((r['load_end']-r['load_start'])*LOADING_WORKERS + 
                                (r['transfer_end']-r['transfer_start'])*TRANSFER_WORKERS + 
                                (r['bag_end']-r['bag_start'])*BAGGING_WORKERS for r in schedule)

        print(f"  Grinder Mins: Theo {theo_grind} | CP-SAT {sched_grind} -> {'MATCH' if theo_grind == sched_grind else 'ERROR'}", flush=True)
        print(f"  Mixer Mins:   Theo {theo_mix} | CP-SAT {sched_mix} -> {'MATCH' if theo_mix == sched_mix else 'ERROR'}", flush=True)
        print(f"  Worker Mins:  Theo {theo_worker_mins} | CP-SAT {sched_worker_mins} -> {'MATCH' if theo_worker_mins == sched_worker_mins else 'ERROR'}", flush=True)

    # ---------------------------------------------------------
    # PHASE 3: MONTE CARLO RISK & DISRUPTION STRESS TEST (ALL SCENARIOS & DISRUPTIONS)
    # ---------------------------------------------------------
    print("\n\n" + "=" * 135, flush=True)
    print("PHASE 3: MONTE CARLO RISK & DISRUPTION STRESS TEST", flush=True)
    print("Testing operational resilience across all workloads, labor shortages, and crises.", flush=True)
    print("Metric tracks: Cutoff completions, projected extra time, and disruption risk.", flush=True)
    print("=" * 135, flush=True)

    disruptions = [
        ("Raw Material Staging Delays (20% chance of 5-15 min wait at Loading)", "material_delay", 0.0),
        ("Worker Fatigue (Manual tasks 15% slower after 2:00 PM)", "worker_fatigue", 0.0),
        ("Bearing Failure (5% chance per affected operation)", "bearing_failure", 0.05),
    ]
    stress_cases = [
        (0, "Baseline nominal schedule", 0, False, WORKERS, 0.0),
        (1, "Peak nominal schedule", 1, False, WORKERS, 0.0),
        (2, "Stretch nominal schedule", 2, False, WORKERS, 0.0),
        (3, "Worker-shortage schedule (8 workers)", 3, False, 8, 0.0),
        (4, "Equipment-crisis schedule (15% halt probability per affected operation)", 4, False, WORKERS, 0.15),
        (5, "Upgraded nominal schedule", 5, True, WORKERS, 0.0),
    ]
    
    for case_number, desc, source_idx, upgraded, workers, fail_prob in stress_cases:
        mix = SCENARIOS[source_idx][1]
        schedule, daily_makespans = scenario_cache[source_idx]
        if not schedule:
            continue
            
        print(f"\n\n>>> APPLYING STRESS TESTS TO: {desc}", flush=True)
        ideal_cp_sat_finish = max(r['bag_end'] + (r['day_index'] * 24 * 60) + PREPARATION_MINS for r in schedule)
        
        for dis_name, dis_type, default_fail_prob in disruptions:
            print(f"\n  --- {dis_name} ---", flush=True)
            print("  Running Simulations: ", end="", flush=True)
            finishes = []
            completed_batches = []
            incomplete_batches = []
            extra_hours = []
            
            for rep in range(REPLICATIONS):
                simulation_fail_prob = fail_prob if dis_type == "bearing_failure" else default_fail_prob
                _, completed_count, incomplete_count, _, _ = run_simulation(
                    schedule, daily_makespans, upgraded, workers, disruption_type=dis_type, fail_prob=simulation_fail_prob, seed=3000+case_number*100+rep
                )
                projected_finish, _, _, _, _ = run_simulation(
                    schedule,
                    daily_makespans,
                    upgraded,
                    workers,
                    disruption_type=dis_type,
                    fail_prob=simulation_fail_prob,
                    seed=3000+case_number*100+rep,
                    allow_friday_overtime=True,
                )
                finishes.append(projected_finish)
                completed_batches.append(completed_count)
                incomplete_batches.append(incomplete_count)
                extra_hours.append(max(0.0, (projected_finish - FRIDAY_CUTOFF_MINUTES) / 60.0))
                print(".", end="", flush=True)
                
            print(" Done.", flush=True)
                
            mean_finish = statistics.mean(finishes)
            _, finish_half_width = confidence_interval(finishes)
            worst_case_finish = max(finishes)
            p90_finish = percentile(finishes, 0.90)
            p95_finish = percentile(finishes, 0.95)
            
            ot_breaches = [hours for hours in extra_hours if hours > 0]
            prob_ot = (len(ot_breaches) / REPLICATIONS) * 100
            mean_forced_ot_hours = statistics.mean(ot_breaches) if ot_breaches else 0.0
            
            avg_makespan_delay_hours = (mean_finish - ideal_cp_sat_finish) / 60.0
            simulation_summary_rows.append(
                {
                    "scenario": desc,
                    "disruption": dis_name,
                    "batches": len(schedule),
                    "mean_completed_by_cutoff": round(
                        statistics.mean(completed_batches), 3
                    ),
                    "mean_incomplete_at_cutoff": round(
                        statistics.mean(incomplete_batches), 3
                    ),
                    "mean_finish_minutes": round(mean_finish, 3),
                    "finish_ci95_half_width_minutes": round(finish_half_width, 3),
                    "p90_finish_minutes": round(p90_finish, 3),
                    "p95_finish_minutes": round(p95_finish, 3),
                    "worst_finish_minutes": round(worst_case_finish, 3),
                    "probability_extra_time_percent": round(prob_ot, 3),
                    "mean_extra_time_hours_when_required": round(
                        mean_forced_ot_hours, 3
                    ),
                }
            )
            for rep, (finish, completed, incomplete, extra) in enumerate(
                zip(finishes, completed_batches, incomplete_batches, extra_hours),
                start=1,
            ):
                simulation_replication_rows.append(
                    {
                        "scenario": desc,
                        "disruption": dis_name,
                        "replication": rep,
                        "completed_by_cutoff": completed,
                        "incomplete_at_cutoff": incomplete,
                        "projected_finish_minutes": round(finish, 3),
                        "extra_time_hours": round(extra, 3),
                    }
                )
            
            print(f"      Mean Completed by Friday 5:00 PM: {statistics.mean(completed_batches):.1f}/{len(schedule)} batches", flush=True)
            print(f"      Mean Incomplete at Cutoff: {statistics.mean(incomplete_batches):.1f}/{len(schedule)} batches", flush=True)
            print(f"      Mean Projected Completion: {format_sim_time(mean_finish)}", flush=True)
            print(
                f"      95% CI for mean finish: +/- {finish_half_width / 60:.2f} hours",
                flush=True,
            )
            print(f"      P90 Projected Completion: {format_sim_time(p90_finish)}", flush=True)
            print(f"      P95 Projected Completion: {format_sim_time(p95_finish)}", flush=True)
            print(f"      Worst Observed Completion: {format_sim_time(worst_case_finish)} (sample of {REPLICATIONS})", flush=True)
            
            if prob_ot > 0:
                print(f"      EXTRA TIME REQUIRED: {prob_ot:.1f}% of runs need work beyond Friday 5:00 PM.", flush=True)
                print(f"         Mean Extra Time: {mean_forced_ot_hours:.1f} hours (when extra time is required).", flush=True)
            else:
                print("      Schedule completes by Friday 5:00 PM in every run.", flush=True)
                
            print(f"      Makespan Delay: Added average {avg_makespan_delay_hours:.1f} hours to the theoretical CP-SAT schedule.", flush=True)

    # ---------------------------------------------------------
    # PHASE 4: STANDARD AND UPGRADED NO-OT CAPACITY
    # ---------------------------------------------------------
    print("\n\n" + "=" * 135, flush=True)
    print("PHASE 4: MAXIMUM TESTED NO-OT CAPACITY BY HARDWARE CONFIGURATION", flush=True)
    print("=" * 135, flush=True)
    capacity_results = {}
    for upgraded, config_name in (
        (False, "current capacity (2 concurrent grinding, 4 concurrent mixing)"),
        (True, "proposed capacity scenario (3 concurrent grinding, 6 concurrent mixing)"),
    ):
        capacity = find_max_no_ot_capacity(
            observed_capacity_mix,
            upgraded=upgraded,
            workers=WORKERS,
        )
        capacity_results[upgraded] = capacity
        if capacity is None:
            print(f"No no-OT capacity found for the {config_name}.", flush=True)
            continue

        max_batches, max_mix, max_daily = capacity
        capacity_rows.append(
            {
                "configuration": config_name,
                "max_no_overtime_batches": max_batches,
                "starter": max_mix["Starter"],
                "grower": max_mix["Grower"],
                "layer": max_mix["Layer"],
                "breeder": max_mix["Breeder"],
            }
        )
        boundary_mix = scaled_mix(observed_capacity_mix, max_batches + 1)
        _, boundary_daily = solve_weekly_discrete(
            boundary_mix,
            upgraded=upgraded,
            workers=WORKERS,
        )
        print(f"\n{config_name.title()}: {max_batches} batches without daily overtime", flush=True)
        print(f"  Product mix: {max_mix}", flush=True)
        print(
            "  Boundary daily makespans: "
            + ", ".join(f"{day}={max_daily[day]} min" for day in DAY_NAMES),
            flush=True,
        )
        if boundary_daily is None:
            print(f"  At {max_batches + 1} batches: infeasible", flush=True)
        else:
            print(
                f"  At {max_batches + 1} batches: "
                + ", ".join(f"{day}={boundary_daily[day]} min" for day in DAY_NAMES),
                flush=True,
            )
        print(
            "  Interpretation: this is the highest tested no-OT workload "
            "under the current product-proportion and solver assumptions.",
            flush=True,
        )

    # ---------------------------------------------------------
    # PHASE 5: ADVANCED WORKER & CAPACITY SENSITIVITY ANALYSIS
    # ---------------------------------------------------------
    print("\n\n" + "=" * 135, flush=True)
    print("PHASE 5: ADVANCED WORKER & CAPACITY SENSITIVITY ANALYSIS", flush=True)
    print("=" * 135, flush=True)
    
    workloads = [
        ("Fictional example workload", SCENARIOS[0][1]),
        ("Larger example workload", SCENARIOS[1][1]),
        ("Example stretch workload", SCENARIOS[2][1]),
    ]
    if capacity_results.get(False) is not None:
        workloads.append(
            (
                f"Standard no-OT boundary ({capacity_results[False][0]} batches)",
                capacity_results[False][1],
            )
        )
    if capacity_results.get(True) is not None:
        workloads.append(
            (
                f"Upgraded no-OT boundary ({capacity_results[True][0]} batches)",
                capacity_results[True][1],
            )
        )
    
    hardware_configs = [
        (False, "STANDARD GENERATOR (2 Grinders, 4 Mixers Simultaneous)"),
        (True,  "UPGRADED GENERATOR (3 Grinders, 6 Mixers Simultaneous)")
    ]

    for upgraded, config_name in hardware_configs:
        print(f"\n>>> HARDWARE CONFIG: {config_name}", flush=True)
        
        for wl_name, mix in workloads:
            sched_14, daily_14 = solve_weekly_discrete(mix, upgraded=upgraded, workers=14)
            if sched_14 is None:
                print(f"\n--- Workload: {wl_name} ---", flush=True)
                print("INFEASIBLE with this Hardware Config.", flush=True)
                continue
            
            print(f"\n--- Workload: {wl_name} ---", flush=True)
            header = f"{'Wkrs':<4} | {'Status':<17} | {'Tot OT':<6} | {'Monday':<18} | {'Tuesday':<18} | {'Wednesday':<18} | {'Thursday':<18} | {'Friday':<18}"
            print(header, flush=True)
            print("-" * 135, flush=True)
            
            previous_overtime = None
            previous_workers = None
            for w in range(4, 15):
                schedule, daily_makespans = solve_weekly_discrete(mix, upgraded=upgraded, workers=w)
                if schedule is None:
                    print(f"{w:<4} | {'INFEASIBLE':<10} | {'-':<6} | {'-':<18} | {'-':<18} | {'-':<18} | {'-':<18} | {'-':<18}", flush=True)
                    previous_overtime = None
                else:
                    total_ot = sum(max(0, ms - STANDARD_WORK_MINS) for ms in daily_makespans.values())
                    sensitivity_rows.append(
                        {
                            "configuration": "Upgraded" if upgraded else "Standard",
                            "workload": wl_name,
                            "workers": w,
                            "status": "FEASIBLE",
                            "total_overtime_minutes": total_ot,
                            **{
                                f"{day.lower()}_finish_minutes": daily_makespans[day]
                                for day in DAY_NAMES
                            },
                        }
                    )
                    day_strs = []
                    for d in DAY_NAMES:
                        ms = daily_makespans[d]
                        ot = max(0, ms - STANDARD_WORK_MINS)
                        clock = format_clock_time(ms)
                        day_strs.append(f"{clock} ({ot}m OT)" if ot > 0 else clock)
                        
                    schedule_status = schedule_feasibility_label(daily_makespans)
                    print(f"{w:<4} | {schedule_status:<17} | {total_ot:<6} | {day_strs[0]:<18} | {day_strs[1]:<18} | {day_strs[2]:<18} | {day_strs[3]:<18} | {day_strs[4]:<18}", flush=True)
                    if total_ot == 0:
                        print(
                            f"Stopping worker sweep at {w} workers: "
                            "the first no-overtime staffing level was reached.",
                            flush=True,
                        )
                        break
                    previous_overtime = total_ot
                    previous_workers = w

    for configuration in ("Standard", "Upgraded"):
        for workload in sorted(
            {row["workload"] for row in sensitivity_rows}
        ):
            zero_ot_rows = [
                row for row in sensitivity_rows
                if row["configuration"] == configuration
                and row["workload"] == workload
                and row["total_overtime_minutes"] == 0
            ]
            if zero_ot_rows:
                minimum_workers = min(row["workers"] for row in zero_ot_rows)
                worker_requirement_rows.append(
                    {
                        "configuration": configuration,
                        "workload": workload,
                        "minimum_workers": minimum_workers,
                        "criterion": "First tested level with zero planned overtime",
                    }
                )

    export_results(
        output_dir,
        nominal_rows,
        simulation_summary_rows,
        simulation_replication_rows,
        capacity_rows,
        sensitivity_rows,
        utilization_rows,
        validation_rows,
        worker_requirement_rows,
        scenario_cache.get(0, (None, None))[0],
    )

if __name__ == "__main__":
    execute_analysis()
