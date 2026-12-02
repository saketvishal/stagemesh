"""Validate the age timestamp on a provider readiness receipt."""


def valid_acceptance_time(value: object, now: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= now:
        return None
    return float(value)
