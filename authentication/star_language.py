"""
Which language's star name to show, chosen from a profile's OWN state.

logindetails.Profile_state holds the masterstate id:
    Telangana  = '3'  -> telugu_series
    Karnataka  = '4'  -> kannada_series
    every other state, or no state -> tamil_series
(Add '1' to TELUGU_STATES if Andhra Pradesh should also get Telugu.)

masterbirthstar / masterrasi keep one text per language, e.g. "Anusham/Anuraadha/Anuradha"
(the language's own spelling first).
"""

TELUGU_STATES = {"3"}      # Telangana
KANNADA_STATES = {"4"}     # Karnataka


def star_language(profile_state):
    """'telugu', 'kannada' or 'tamil' for a profile's state id."""
    state = str(profile_state if profile_state is not None else "").strip()
    if state in TELUGU_STATES:
        return "telugu"
    if state in KANNADA_STATES:
        return "kannada"
    return "tamil"


def series_for(row, profile_state):
    """The full 'A/B/C' text of a masterbirthstar / masterrasi row, own language first."""
    return getattr(row, f"{star_language(profile_state)}_series")


def first_name(series_text):
    """One name only: the first part of an 'A/B/C' text."""
    return str(series_text or "").split("/")[0].strip()