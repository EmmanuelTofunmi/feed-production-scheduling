"""Conservative 95% t intervals for means and Wilson intervals for proportions."""
import math
import statistics

# Two-sided 95% Student-t critical values, rounded upwards. For degrees of
# freedom between table entries the lower df is used (conservative).
_T95 = {
    1: 12.707, 2: 4.303, 3: 3.183, 4: 2.777, 5: 2.571,
    6: 2.447, 7: 2.365, 8: 2.307, 9: 2.263, 10: 2.229,
    11: 2.201, 12: 2.179, 13: 2.161, 14: 2.145, 15: 2.132,
    16: 2.120, 17: 2.110, 18: 2.101, 19: 2.094, 20: 2.086,
    21: 2.080, 22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060,
    26: 2.056, 27: 2.052, 28: 2.049, 29: 2.046, 30: 2.043,
    40: 2.022, 49: 2.010, 60: 2.001, 120: 1.980,
}


_TABLES = {
    90: {1: 6.314, 2: 2.920, 5: 2.016, 10: 1.813, 20: 1.725, 30: 1.698, 60: 1.671, 120: 1.658},
    95: _T95,
    99: {1: 63.657, 2: 9.925, 5: 4.033, 10: 3.170, 20: 2.846, 30: 2.751, 60: 2.661, 120: 2.618},
}

def mean_ci(values, level=95):
    """Return lower/upper t interval; None when fewer than two replications."""
    if level not in _TABLES:
        raise ValueError('Confidence level must be 90, 95 or 99 percent')
    data = list(values)
    if len(data) < 2:
        return None
    df = len(data) - 1
    table = _TABLES[level]
    critical = table[max(k for k in table if k <= df)]
    mean = statistics.mean(data)
    margin = critical * statistics.stdev(data) / math.sqrt(len(data))
    return mean - margin, mean + margin


def wilson_ci(successes, total, level=95):
    """Two-sided Wilson score interval; handles zero and all events."""
    if total < 1 or not 0 <= successes <= total:
        raise ValueError('Event count must be between zero and total replications')
    if level not in _TABLES:
        raise ValueError('Confidence level must be 90, 95 or 99 percent')
    z = statistics.NormalDist().inv_cdf((1 + level / 100) / 2)
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return max(0.0, centre - margin), min(1.0, centre + margin)

def mean_ci95(values):
    return mean_ci(values, 95)

def wilson_ci95(successes, total):
    return wilson_ci(successes, total, 95)
