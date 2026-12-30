# Door Alerts

A BlackDiamondHub app (id `door_watch`) that watches doors in Home Assistant and
tells people when one is left open. For a garage door, it lets anyone at the
screen close it.

- **Alerts.** The first alert comes when a door has been open for its "first
  alert" time (10 min by default). It repeats every "repeat" interval (15 min
  by default). Both times are set per door. Each alert is a pop-up on the hub's
  screens, an announcement and, optionally, a push to the admin's phones.
  Doors that fall due on the same tick share one pop-up and one announcement.
  When no doors are still alerting, the pop-up is dismissed.
- **Close.** A garage door can have a Close button: a 3 s hold that calls
  `cover.close_cover`. It is never a toggle and it never opens a door. The hold
  is only for the UI. Each request is a CSRF POST with the hub's signed
  identity, and the app checks that the door is enabled, watched and approved
  by the hub pick. Only one attempt per door is in flight at a time, and a
  failed attempt is never resent. The pop-up then shows "Sent", "Waiting for
  the garage door" (when HA's answer was unclear), "Closed", "Not closed" (with
  the reason: something in the doorway when the obstruction sensor saw it, the
  door went back up, the opener refused, or the door didn't move) or "Not available".
- **Guests.** Shared with guests, the app lets a guest see the doors and hold
  Close, on a wall screen or a phone. Settings, Choose doors and HA discovery
  require the admin.
- **Night (the hub's quiet hours).** The pop-up still shows. The wall screens
  the app is offered (`speakers.devices()` of kind screen) play a soft chime
  with `speakers.play(..., night=True, volume=30)`; the hub plays each screen at
  the lower of 30% and that screen's Pop-up sound volume. Nothing is spoken and
  nothing plays on Sonos. With "No sound", or no
  screen, nothing plays. If quiet hours are unknown, the app treats it as night.
- **Restarts.** In `/data`, the app keeps each door's opening (its id, since
  when, its next deadline and whether the first phone push went out). Before it
  sends anything, it reads the door's state from HA again; "unavailable" does
  not count as closed. After downtime, an overdue deadline sends one alert, not
  a burst, and never a second first push. A phone push whose outcome is unknown
  is not retried.

## Permissions

| Grant | Why |
|---|---|
| `ha.read:cover.*`, `ha.read:binary_sensor.*` | Door and opener states. Grants are per domain; the app reads only the doors the admin chose and their opener's obstruction sensor. |
| `ha.call:cover.close_cover@pick:cover.*` | Close only, for the cover(s) the admin picks on the app's Manage page |
| `alerts` | Pop-ups |
| `speakers` | Daytime announcements and the night chime |
| `notify.phone` | Optional pushes to the admin's phones |

The app runs with `network: none`, `lifecycle: always` and 96 MB.

## Tests

Run on builder.mi in `python:3.12`, with the SDK wheel pinned by hub main's
`requirements.txt`:

```sh
python -m django test door_watch --settings=tests_settings -v 2   # unit, incl. the ratgdo replay
python -m bdh_sdk.lint .
```

App CI (`app-ci.yml@v0`) also runs the tests inside the hub (Selenium included)
and runs an image smoke.

`tests/integration/run.sh` runs the guest path in the real hub and supervisor
stack (the hub's `tests/e2e/run_stack.sh` with a fake HA that has the garage
door): alert over the WebSocket, `_bare` pop-up, the app's port, Close POST, then
the share removed and a POST from the open page refused by the hub with no HA
call. It uses fixed ports, so run one at a time on a host.

## Release

Version `0.1.0b2` ships to the beta channel, Sun Peaks only, and only after hub
#606 (screen volume cap and wake for pop-ups) is live there. After the app
release: `gh workflow run build.yml -R blackdiamondhub/bdh-app-catalog -f apps=door_watch`.
