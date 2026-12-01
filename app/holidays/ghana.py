"""Ghana statutory public holidays — Public Holidays and Commemorative Days Act, 2001
(Act 601) as amended by Act 986 (2019) and Act 1142 (2025, commenced 30 June 2025).

Rules implemented (verified against Ministry of the Interior announcements, Nov 2026):

* 14 statutory holidays: New Year's Day (1 Jan), Constitution Day (7 Jan), Independence
  Day (6 Mar), Good Friday, Easter Monday, Eid-ul-Fitr, Shaqq Day (day after
  Eid-ul-Fitr), May Day (1 May), Eid-ul-Adha, Republic Day (1 Jul), Founder's Day
  (21 Sep), Farmers' Day (1st Friday of December), Christmas Day, Boxing Day.
  August 4 is no longer a public holiday.
* Since the 2025 amendment, a holiday falling on Tuesday, Wednesday or Thursday is
  observed on the Friday of that week (e.g. Constitution Day, Wed 7 Jan 2026 → Fri
  9 Jan 2026; Republic Day, Wed 1 Jul 2026 → Fri 3 Jul 2026). One falling on a weekend
  is observed on the following Monday (Founder's Day, Sun 21 Sep 2025 → Mon 22 Sep).
* New Year's Day, Christmas Day, Boxing Day, Eid-ul-Fitr, Shaqq Day and Eid-ul-Adha are
  observed on the day itself (e.g. New Year's Day, Thu 1 Jan 2026).
* Eid dates follow the lunar calendar and are announced each year by the Ministry of
  the Interior, so they are NOT generated here: HR adds them when announced.

Observance is ultimately set by Executive Instrument, so generated dates are
*proposals*: HR reviews them in the Holidays page and can edit or delete any day.
"""
from datetime import date, timedelta

SOURCE = "Act 601 as amended by Act 1142 (2025); confirm against Ministry of the Interior announcements."
FIXED_DATE_EXEMPT = {"New Year's Day", "Christmas Day", "Boxing Day"}
MOVABLE_NOT_GENERATED = ["Eid-ul-Fitr", "Shaqq Day (day after Eid-ul-Fitr)", "Eid-ul-Adha"]


def easter_sunday(year):
    """Anonymous Gregorian algorithm (Meeus/Jones/Butcher)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def first_friday_of_december(year):
    d = date(year, 12, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7)


ACT_1142_COMMENCED = date(2025, 6, 30)


def observed_date(name, actual):
    if name in FIXED_DATE_EXEMPT:
        return actual
    wd = actual.weekday()
    if wd in (1, 2, 3) and actual >= ACT_1142_COMMENCED:  # Tue/Wed/Thu → Friday of the same week
        return actual + timedelta(days=4 - wd)
    if wd in (5, 6):             # Sat/Sun → following Monday
        return actual + timedelta(days=7 - wd)
    return actual


def proposed_holidays(year):
    """List of dicts: name, actual (statutory) date, observed date."""
    easter = easter_sunday(year)
    fixed = [
        ("New Year's Day", date(year, 1, 1)),
        ("Constitution Day", date(year, 1, 7)),
        ("Independence Day", date(year, 3, 6)),
        ("May Day (Workers' Day)", date(year, 5, 1)),
        ("Republic Day", date(year, 7, 1)),
        ("Founder's Day", date(year, 9, 21)),
        ("Christmas Day", date(year, 12, 25)),
        ("Boxing Day", date(year, 12, 26)),
    ]
    out = [{"name": n, "actual": d, "observed": observed_date(n, d)} for n, d in fixed]
    out += [
        {"name": "Good Friday", "actual": easter - timedelta(days=2), "observed": easter - timedelta(days=2)},
        {"name": "Easter Monday", "actual": easter + timedelta(days=1), "observed": easter + timedelta(days=1)},
        {"name": "Farmers' Day", "actual": first_friday_of_december(year), "observed": first_friday_of_december(year)},
    ]
    return sorted(out, key=lambda h: h["observed"])
