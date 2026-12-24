"""Weekly CP-SAT scheduler with weekday carryover and optional daily overtime.

The normal Friday cutoff remains a separate service measure. When overtime is
allowed, a feasible schedule may finish by the extended Friday closing time.
"""
from ortools.sat.python import cp_model
import feed_scheduling_cp_des_model as case
from weekly_overtime_policy import WeeklyTrial, decide_weekly_policy
from weekly_schedule_validation import validate_week


def _worker_time_proves_infeasible(mix, workers, daily_overtime_minutes=0):
    """Necessary worker and mutually exclusive manual-stage time bounds."""
    count = sum(mix.values())
    if count == 0:
        return False
    stages = [(case.LOADING_MINS * count, case.LOADING_WORKERS),
              (case.TRANSFER_DOSING_MINS * count, case.TRANSFER_WORKERS),
              (case.BAGGING_MINS * count, case.BAGGING_WORKERS)]
    if any(demand > workers for _, demand in stages):
        return True
    available = len(case.DAY_NAMES) * (case.STANDARD_WORK_MINS + daily_overtime_minutes)
    if sum(duration * demand for duration, demand in stages) > workers * available:
        return True
    # Any set of stages whose pairs exceed the worker pool cannot overlap.
    for mask in range(1, 1 << len(stages)):
        selected = [stage for index, stage in enumerate(stages) if mask & (1 << index)]
        # Each stage has many operations. Their total duration is a serial
        # bound only when two operations of the same stage also cannot overlap.
        if (all(2 * demand > workers for _, demand in selected)
                and all(a[1] + b[1] > workers
                        for index, a in enumerate(selected) for b in selected[index + 1:])):
            if sum(stage[0] for stage in selected) > available:
                return True
    return False


def solve_weekly_with_carryover(mix, *, upgraded=False, workers=None,
                                daily_overtime_minutes=0, time_limit=30,
                                minimise_overtime=False):
    workers = case.WORKERS if workers is None else workers
    if type(daily_overtime_minutes) is not int or daily_overtime_minutes < 0:
        raise ValueError('Overtime limit must be a non-negative whole number of minutes')
    if _worker_time_proves_infeasible(mix, workers, daily_overtime_minutes):
        return WeeklyTrial('INFEASIBLE')
    normal_end = case.PREPARATION_MINS + case.STANDARD_WORK_MINS
    if normal_end + daily_overtime_minutes + case.SHIFT_START_CLOCK_MINS > 1440:
        raise ValueError('An extended shift cannot pass midnight')
    targets = case.distribute_mix_to_days(mix)
    jobs = []
    for day, day_name in enumerate(case.DAY_NAMES):
        for product in case.PRODUCTS:
            for n in range(targets[day_name].get(product, 0)):
                jobs.append({'id': f'{day_name}_{product}_{n+1}', 'type': product, 'release_day': day})
    if not jobs:
        return WeeklyTrial('OPTIMAL', [])
    horizon = 4 * 1440 + normal_end + daily_overtime_minutes
    cp = cp_model.CpModel()
    worker_intervals, worker_demands, grind_slots, mix_slots = [], [], [], []
    grinders = {g: [] for g in range(1, case.GRINDERS+1)}
    mixers = {m: [] for m in range(1, case.MIXERS+1)}
    assignments = {m: {} for m in mixers}
    vars_by_id = {}
    cleaning_intervals = []

    def allowed_start(duration, release_day):
        spans = []
        for d in range(release_day, 5):
            start = d*1440 + case.PREPARATION_MINS
            end = d*1440 + normal_end + daily_overtime_minutes
            if end-duration >= start:
                spans.append((start, end-duration))
        return cp_model.Domain.FromIntervals(spans)

    for b in jobs:
        key, product, release = b['id'], b['type'], b['release_day']
        gd = case.LOADING_MINS + case.PROCESS_TIMES[product]['grind']
        md = case.TRANSFER_DOSING_MINS + case.PROCESS_TIMES[product]['mix']
        # Transfer, mixing and bagging remain contiguous, matching the daily model.
        post = md + case.BAGGING_MINS
        ls = cp.NewIntVarFromDomain(allowed_start(gd, release), 'load_'+key)
        te = cp.NewIntVarFromDomain(allowed_start(post, release), 'transfer_'+key)
        ge = cp.NewIntVar(0, horizon, 'grind_end_'+key)
        me = cp.NewIntVar(0, horizon, 'mix_end_'+key)
        be = cp.NewIntVar(0, horizon, 'bag_end_'+key)
        cp.Add(ge == ls + gd); cp.Add(te >= ge)
        cp.Add(me == te + md); cp.Add(be == me + case.BAGGING_MINS)
        gi = cp.NewIntervalVar(ls, gd, ge, 'grind_'+key)
        mi = cp.NewIntervalVar(te, md, me, 'mix_'+key)
        li = cp.NewIntervalVar(ls, case.LOADING_MINS, ls+case.LOADING_MINS, 'loading_'+key)
        ti = cp.NewIntervalVar(te, case.TRANSFER_DOSING_MINS, te+case.TRANSFER_DOSING_MINS, 'dosing_'+key)
        bi = cp.NewIntervalVar(me, case.BAGGING_MINS, be, 'bagging_'+key)
        worker_intervals.extend([li,ti,bi]); worker_demands.extend([case.LOADING_WORKERS,case.TRANSFER_WORKERS,case.BAGGING_WORKERS])
        grind_slots.append(gi); mix_slots.append(mi)
        ga, ma = {}, {}
        for g in case.GRINDER_ELIGIBILITY[product]:
            a=cp.NewBoolVar(f'{key}_grinder_{g}'); ga[g]=a
            grinders[g].append(cp.NewOptionalIntervalVar(ls, gd, ge, a, f'{key}_g_{g}'))
        for m in case.MIXER_ELIGIBILITY[product]:
            a=cp.NewBoolVar(f'{key}_mixer_{m}'); ma[m]=a; assignments[m][key]=a
            mixers[m].append(cp.NewOptionalIntervalVar(te, md, me, a, f'{key}_m_{m}'))
        cp.AddExactlyOne(list(ga.values())); cp.AddExactlyOne(list(ma.values()))
        vars_by_id[key]={'ls':ls,'ge':ge,'te':te,'me':me,'be':be,'ga':ga,'ma':ma}

    cp.AddCumulative(worker_intervals, worker_demands, workers)
    cp.AddCumulative(grind_slots, [1]*len(grind_slots), case.UPG_GEN_GRIND if upgraded else case.STD_GEN_GRIND)
    cp.AddCumulative(mix_slots, [1]*len(mix_slots), case.UPG_GEN_MIX if upgraded else case.STD_GEN_MIX)
    for values in grinders.values(): cp.AddNoOverlap(values)

    # Each mixer forms one path through its assigned batches. Cleaning applies
    # only to consecutive batches on that mixer, not every earlier batch.
    by_id={b['id']:b for b in jobs}
    for m, eligible in assignments.items():
        keys=list(eligible); arcs=[]
        if not keys: continue
        empty=cp.NewBoolVar(f'mixer_{m}_empty')
        cp.Add(sum(eligible.values()) == 0).OnlyEnforceIf(empty)
        cp.Add(sum(eligible.values()) >= 1).OnlyEnforceIf(empty.Not())
        arcs.append((0,0,empty))
        for i,key in enumerate(keys,1):
            assigned=eligible[key]; arcs.append((i,i,assigned.Not()))
            first=cp.NewBoolVar(f'{m}_first_{i}'); last=cp.NewBoolVar(f'{m}_last_{i}')
            cp.AddImplication(first,assigned); cp.AddImplication(last,assigned)
            arcs.extend([(0,i,first),(i,0,last)])
        for i,first_key in enumerate(keys,1):
            for j,second_key in enumerate(keys,1):
                if i==j: continue
                edge=cp.NewBoolVar(f'{m}_edge_{i}_{j}')
                cp.AddImplication(edge,eligible[first_key]); cp.AddImplication(edge,eligible[second_key])
                clean=case.CLEANOUT_TRANSITIONS.get((by_id[first_key]['type'],by_id[second_key]['type']),0)
                cp.Add(vars_by_id[second_key]['te'] >= vars_by_id[first_key]['me'] + clean).OnlyEnforceIf(edge)
                if clean:
                    cs=cp.NewIntVarFromDomain(allowed_start(clean, 0), f'{m}_clean_start_{i}_{j}')
                    ce=cp.NewIntVar(0, horizon, f'{m}_clean_end_{i}_{j}')
                    cp.Add(cs >= vars_by_id[first_key]['me']).OnlyEnforceIf(edge)
                    cp.Add(ce <= vars_by_id[second_key]['te']).OnlyEnforceIf(edge)
                    mixers[m].append(cp.NewOptionalIntervalVar(cs, clean, ce, edge,
                                                              f'{m}_clean_{i}_{j}'))
                    cleaning_intervals.append((cs, ce, edge, clean))
                arcs.append((i,j,edge))
        cp.AddCircuit(arcs)

    for values in mixers.values(): cp.AddNoOverlap(values)

    if minimise_overtime:
        # Map each operation and selected cleanout to its actual day; each
        # day's overtime must cover the latest activity beyond normal close.
        daily_overtime = [cp.NewIntVar(0, daily_overtime_minutes, f'ot_total_{day}')
                          for day in range(5)]
        def account_overtime(name, start, end, present=None):
            day = cp.NewIntVar(0, 4, f'ot_day_{name}')
            cp.AddDivisionEquality(day, start, 1440)
            selected_overtime = cp.NewIntVar(0, daily_overtime_minutes, f'ot_selected_{name}')
            cp.AddElement(day, daily_overtime, selected_overtime)
            constraint = cp.Add(selected_overtime >= end - (day * 1440 + normal_end))
            if present is not None:
                constraint.OnlyEnforceIf(present)
        for b in jobs:
            v = vars_by_id[b['id']]
            account_overtime(f"{b['id']}_grind", v['ls'], v['ge'])
            account_overtime(f"{b['id']}_post", v['te'], v['be'])
        for index, (start, end, present, _duration) in enumerate(cleaning_intervals):
            account_overtime(f'clean_{index}', start, end, present)
        cp.Minimize(sum(daily_overtime))
    else:
        last=cp.NewIntVar(0,horizon,'weekly_finish')
        cp.AddMaxEquality(last,[vars_by_id[b['id']]['be'] for b in jobs]); cp.Minimize(last)
    solver=cp_model.CpSolver(); solver.parameters.max_time_in_seconds=time_limit
    solver.parameters.random_seed=case.SOLVER_RANDOM_SEED; solver.parameters.num_search_workers=case.SOLVER_SEARCH_WORKERS
    status=solver.Solve(cp); status_name=solver.StatusName(status)
    if status not in (cp_model.OPTIMAL,cp_model.FEASIBLE): return WeeklyTrial(status_name)
    result=[]
    for b in jobs:
        v=vars_by_id[b['id']]; ls,ge,te,me,be=(solver.Value(v[k]) for k in ('ls','ge','te','me','be'))
        result.append({**b, 'load_start':ls,'load_end':ls+case.LOADING_MINS,'grind_start':ls+case.LOADING_MINS,
                       'grind_end':ge,'transfer_start':te,'transfer_end':te+case.TRANSFER_DOSING_MINS,
                       'mix_start':te+case.TRANSFER_DOSING_MINS,'mix_end':me,'bag_start':me,'bag_end':be,
                       'grinder':next(g for g,a in v['ga'].items() if solver.Value(a)),
                       'mixer':next(m for m,a in v['ma'].items() if solver.Value(a))})
    result = sorted(result, key=lambda b: b['load_start'])
    errors = validate_week(result, mix, upgraded=upgraded, workers=workers,
                           overtime_minutes=daily_overtime_minutes)
    if errors:
        raise RuntimeError('Weekly schedule failed independent validation: ' + '; '.join(errors))
    actual_cleaning = tuple((solver.Value(start), solver.Value(end))
                            for start, end, present, _ in cleaning_intervals if solver.Value(present))
    return WeeklyTrial(status_name, result, actual_cleaning)


def choose_weekly_schedule(mix, *, overtime_limit_minutes=0, upgraded=False, workers=None, time_limit=30,
                           witness_time_limit=3.0, optimize_witness=True):
    if type(overtime_limit_minutes) is not int or overtime_limit_minutes < 0:
        raise ValueError('Overtime limit must be a non-negative whole number of minutes')
    available_workers = case.WORKERS if workers is None else workers
    if _worker_time_proves_infeasible(mix, available_workers, 0):
        return decide_weekly_policy(lambda limit: solve_weekly_with_carryover(
            mix, upgraded=upgraded, workers=workers, daily_overtime_minutes=limit,
            time_limit=time_limit), overtime_limit_minutes)
    # A validated schedule that fits each normal day is a constructive weekly
    # witness. Check inter-day mixer cleaning before accepting it.
    candidate, daily, status = case.solve_weekly_discrete(
        mix, upgraded=upgraded, workers=case.WORKERS if workers is None else workers,
        include_status=True, time_limit=min(witness_time_limit, time_limit),
        makespan_limit=case.STANDARD_WORK_MINS, optimize_with_limit=optimize_witness)
    if candidate is not None and all(v <= case.STANDARD_WORK_MINS for v in daily.values()):
        errors = case.validate_schedule(candidate, daily, expected_mix=mix,
                                        workers=case.WORKERS if workers is None else workers,
                                        upgraded=upgraded)
        cleaning_ok = True
        by_machine = {}
        for row in candidate:
            by_machine.setdefault(row['mixer'], []).append(row)
        normal_close = case.PREPARATION_MINS + case.STANDARD_WORK_MINS
        for rows in by_machine.values():
            rows.sort(key=lambda r: r['day_index']*1440+r['transfer_start'])
            for prev, nxt in zip(rows, rows[1:]):
                duration = case.CLEANOUT_TRANSITIONS.get((prev['type'], nxt['type']), 0)
                if not duration or prev['day_index'] == nxt['day_index']:
                    continue
                first_end = prev['day_index']*1440 + case.PREPARATION_MINS + prev['mix_end']
                next_start = nxt['day_index']*1440 + case.PREPARATION_MINS + nxt['transfer_start']
                has_window = any(
                    min(next_start, d*1440+normal_close) - max(first_end, d*1440+case.PREPARATION_MINS) >= duration
                    for d in range(prev['day_index'], nxt['day_index']+1)
                )
                if not has_window:
                    cleaning_ok = False
        if not errors and cleaning_ok:
            absolute=[]
            for row in candidate:
                offset=row['day_index']*1440+case.PREPARATION_MINS
                absolute.append({**row, 'release_day':row['day_index'],
                                 **{k:row[k]+offset for k in ('load_start','load_end','grind_start','grind_end',
                                    'transfer_start','transfer_end','mix_start','mix_end','bag_start','bag_end')}})
            weekly_errors = validate_week(absolute, mix, upgraded=upgraded, workers=workers)
            if not weekly_errors:
                return decide_weekly_policy(lambda _: WeeklyTrial('FEASIBLE', absolute), overtime_limit_minutes)
    def trial(limit):
        if limit:
            candidate, daily, status = case.solve_weekly_discrete(
                mix, upgraded=upgraded, workers=available_workers,
                include_status=True, time_limit=min(15.0, time_limit),
                makespan_limit=case.STANDARD_WORK_MINS + limit, optimize_with_limit=True)
            if candidate is not None and not case.validate_schedule(
                    candidate, daily, expected_mix=mix, workers=available_workers, upgraded=upgraded):
                absolute=[]
                for row in candidate:
                    offset=row['day_index']*1440+case.PREPARATION_MINS
                    absolute.append({**row, 'release_day':row['day_index'],
                        **{k:row[k]+offset for k in ('load_start','load_end','grind_start','grind_end',
                           'transfer_start','transfer_end','mix_start','mix_end','bag_start','bag_end')}})
                if not validate_week(absolute, mix, upgraded=upgraded, workers=workers, overtime_minutes=limit):
                    return WeeklyTrial('FEASIBLE', absolute)
        return solve_weekly_with_carryover(mix, upgraded=upgraded, workers=workers,
                                           daily_overtime_minutes=limit, time_limit=time_limit)
    return decide_weekly_policy(trial, overtime_limit_minutes)
