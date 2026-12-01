"""Country holiday calendars. Each module exposes ``proposed_holidays(year)``."""
from app.holidays import ghana

PROVIDERS = {"GH": ghana}


def provider_for(country_code):
    return PROVIDERS.get((country_code or "").upper())
