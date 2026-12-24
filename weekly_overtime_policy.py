"""Decision layer for weekly normal-hours and limited-overtime searches.

The callback solves the weekly model, including operation carryover. Never use
failure of a day-by-day solve or of a simulation replay as proof.
"""
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class WeeklyTrial:
    status: str
    schedule: object = None
    cleaning_intervals: tuple = ()


@dataclass(frozen=True)
class WeeklyDecision:
    status: str
    normal_status: str
    overtime_status: str | None
    overtime_limit_minutes: int
    schedule: object = None


def decide_weekly_policy(solve_week: Callable[[int], WeeklyTrial], overtime_limit_minutes: int = 0) -> WeeklyDecision:
    """Try normal hours first, then the permitted overtime if needed.

    FEASIBLE/OPTIMAL require an actual schedule. INFEASIBLE means proven
    infeasible; UNKNOWN does not establish infeasibility.
    This is a decision protocol, not proof that the callback models the plant.
    """
    if type(overtime_limit_minutes) is not int or overtime_limit_minutes < 0:
        raise ValueError('Overtime limit must be a non-negative whole number of minutes')
    normal = solve_week(0)
    if normal.status in {'OPTIMAL', 'FEASIBLE'}:
        if normal.schedule is None:
            raise ValueError('A feasible result must include a schedule')
        return WeeklyDecision('NORMAL_HOURS_SCHEDULE_FOUND', normal.status, None, 0, normal.schedule)
    if normal.status not in {'INFEASIBLE', 'UNKNOWN'}:
        return WeeklyDecision('NORMAL_HOURS_UNRESOLVED', normal.status, None, 0)
    if overtime_limit_minutes == 0:
        return WeeklyDecision('NORMAL_HOURS_INFEASIBLE_NO_OVERTIME' if normal.status == 'INFEASIBLE' else 'NORMAL_HOURS_UNRESOLVED', normal.status, None, 0)
    overtime = solve_week(overtime_limit_minutes)
    if overtime.status in {'OPTIMAL', 'FEASIBLE'}:
        if overtime.schedule is None:
            raise ValueError('A feasible result must include a schedule')
        return WeeklyDecision('OVERTIME_SCHEDULE_FOUND' if normal.status == 'INFEASIBLE' else 'OVERTIME_SCHEDULE_FOUND_NORMAL_UNRESOLVED', normal.status, overtime.status,
                              overtime_limit_minutes, overtime.schedule)
    if overtime.status == 'INFEASIBLE':
        return WeeklyDecision('INFEASIBLE_WITH_LIMIT', normal.status, overtime.status, overtime_limit_minutes)
    return WeeklyDecision('OVERTIME_UNRESOLVED', normal.status, overtime.status, overtime_limit_minutes)
