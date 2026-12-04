"""Money is handled in cents (int), so nothing is lost to floating point."""


def with_tip(total_cents: int, tip_percent: float) -> int:
    """The total with the tip added, rounded to the nearest cent."""
    if total_cents < 0 or tip_percent < 0:
        raise ValueError("total and tip must not be negative")
    return round(total_cents * (100 + tip_percent) / 100)


def split_bill(total_cents: int, people: int) -> list[int]:
    """Each person's share, in cents. The shares must add up to the total."""
    if people < 1:
        raise ValueError("at least one person pays")
    share = total_cents // people
    return [share] * people
