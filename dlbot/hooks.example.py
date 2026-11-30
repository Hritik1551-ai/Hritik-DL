"""Only needed for `mode: lookup`. Adapt to the real availability JSON shape."""


def extract_slot(availability: dict, pref: dict):
    """
    Return extra template vars for the book request (e.g. {"slot_id": "..."})
    if the preference is bookable, else None.
    """
    for slot in availability.get("slots", []):
        if (slot.get("courtId") == pref["court_id"]
                and slot.get("startTime") == pref["time"]
                and slot.get("available")):
            return {"slot_id": slot["id"]}
    return None
