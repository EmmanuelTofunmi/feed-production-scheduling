"""Independent checks for schedules expressed in absolute weekly minutes."""
from collections import Counter, defaultdict
import feed_scheduling_cp_des_model as case


def validate_week(schedule, expected_mix, *, upgraded=False, workers=None, overtime_minutes=0):
    workers = case.WORKERS if workers is None else workers
    errors = []
    counts = Counter(row['type'] for row in schedule)
    if counts != Counter({k: v for k, v in expected_mix.items() if v}):
        errors.append('Product quantities do not match the requested workload')
    ids = [(r['release_day'], r['id']) for r in schedule]
    if len(ids) != len(set(ids)):
        errors.append('Duplicate batch identifier within a release day')
    resources = defaultdict(list)
    for row in schedule:
        p, label = row['type'], row['id']
        l, le, gs, ge, t, te, ms, me, bs, be = (row[k] for k in (
            'load_start', 'load_end', 'grind_start', 'grind_end', 'transfer_start',
            'transfer_end', 'mix_start', 'mix_end', 'bag_start', 'bag_end'))
        if not (le == l + case.LOADING_MINS and gs == le and
                ge == gs + case.PROCESS_TIMES[p]['grind'] and t >= ge and
                te == t + case.TRANSFER_DOSING_MINS and ms == te and
                me == ms + case.PROCESS_TIMES[p]['mix'] and bs == me and
                be == bs + case.BAGGING_MINS):
            errors.append(f'{label}: invalid stage timing')
        if row['grinder'] not in case.GRINDER_ELIGIBILITY[p] or row['mixer'] not in case.MIXER_ELIGIBILITY[p]:
            errors.append(f'{label}: ineligible equipment')
        for start, end in ((l, ge), (t, be)):
            day = start // 1440
            close = day * 1440 + case.PREPARATION_MINS + case.STANDARD_WORK_MINS
            if day < 5:
                close += overtime_minutes
            if day not in range(row['release_day'], 5) or start < day * 1440 + case.PREPARATION_MINS or end > close:
                errors.append(f'{label}: operation outside its permitted working window')
        resources['workers'].extend([(l, le, case.LOADING_WORKERS), (t, te, case.TRANSFER_WORKERS),
                                     (bs, be, case.BAGGING_WORKERS)])
        resources['grinding'].append((l, ge, 1))
        resources['mixing'].append((t, me, 1))
        resources[f"grinder:{row['grinder']}"].append((l, ge, 1))
        resources[f"mixer:{row['mixer']}"].append((t, me, 1))
    for name, intervals in resources.items():
        capacity = (workers if name == 'workers' else
                    (case.UPG_GEN_GRIND if upgraded else case.STD_GEN_GRIND) if name == 'grinding' else
                    (case.UPG_GEN_MIX if upgraded else case.STD_GEN_MIX) if name == 'mixing' else 1)
        events = sorted([(s, n) for s, e, n in intervals] + [(e, -n) for s, e, n in intervals])
        active = 0
        for _, delta in events:
            active += delta
            if active > capacity:
                errors.append(f'{name}: capacity exceeded')
                break
    for mixer in {r['mixer'] for r in schedule}:
        rows = sorted((r for r in schedule if r['mixer'] == mixer), key=lambda r: r['transfer_start'])
        for before, after in zip(rows, rows[1:]):
            clean = case.CLEANOUT_TRANSITIONS.get((before['type'], after['type']), 0)
            if not clean:
                continue
            fits = any(min(after['transfer_start'], d * 1440 + case.PREPARATION_MINS +
                           case.STANDARD_WORK_MINS + (overtime_minutes if d < 5 else 0)) -
                       max(before['mix_end'], d * 1440 + case.PREPARATION_MINS) >= clean
                       for d in range(before['mix_end'] // 1440, after['transfer_start'] // 1440 + 1))
            if not fits:
                errors.append(f'mixer:{mixer}: cleaning cannot fit between batches')
    return errors
