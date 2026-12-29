from bdh_sdk import INFO, ON, WARN, Status

LEVELS = {"info": INFO, "on": ON, "warn": WARN}


def status(mode=None):
    """The home tile: "All closed", "Garage door open", "2 doors open" or
    "Can't check doors"."""
    from . import pages

    text, level = pages.tile_status()
    return Status(text, level=LEVELS[level], refresh=30, fresh=level != "info" or text == "No doors chosen")
