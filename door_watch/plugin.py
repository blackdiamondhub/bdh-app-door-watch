from bdh_sdk import ALL_MODES, PluginSpec, SettingsPage, Tile
from bdh_sdk.plugins import LIFECYCLE_ALWAYS, NETWORK_NONE

spec = PluginSpec(
    id="door_watch",
    app="door_watch.apps.DoorWatchConfig",
    urls="door_watch.urls",
    tiles=(
        # Every mode: guests see the doors and may close a garage door, and a
        # guest tile is what lets the admin share the app with guests.
        Tile("Door Alerts", "door_watch_index", "door_watch/hub/icon.svg",
             section="lodge", modes=ALL_MODES, subtitle="Doors left open"),
    ),
    status="door_watch.homepage.status",
    settings_pages=(
        SettingsPage("Door Alerts", "door_watch_settings",
                     subtitle="Doors, alerts, speakers and phones", icon="fas fa-door-open"),
    ),
    api_version=2,
    permissions=(
        # Reads are per domain (a grant can't name single entities); the app
        # only reads the doors the admin chose, plus their opener's sensors.
        "ha.read:cover.*",
        "ha.read:binary_sensor.*",
        # Close only: the admin picks which garage door on the hub's Manage page.
        "ha.call:cover.close_cover@pick:cover.*",
        "alerts",
        "speakers",
        "notify.phone",
    ),
    min_hub=1,
    ha_paths=("on_demand:close_door",),
    network=NETWORK_NONE,
    # Timers run while nobody is looking.
    lifecycle=LIFECYCLE_ALWAYS,
    memory_mb=96,
)
