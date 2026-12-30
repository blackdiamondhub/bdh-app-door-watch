"""The hub's fake Home Assistant (tests/e2e/fake_ha.py, copied next to this
file as fake_ha_base.py) plus a ratgdo garage door (generic ids), and
POST /_set {"entity_id", "state"} to move it. run.sh installs this as the
stack's fake_ha.py. A close_cover call is only recorded: nothing here moves
on its own, so the test drives every state.
"""
import sys

from aiohttp import web

import fake_ha_base as base

GARAGE = "cover.garage_door"
OBSTRUCTION = "binary_sensor.garage_door_obstruction"
REFUSED = "binary_sensor.garage_door_close_refused"

base.DEVICES.append({"id": "dev-ratgdo", "name": "ratgdov2.5i", "name_by_user": None,
                     "manufacturer": "ratgdo", "model": "ratgdov2.5i", "area_id": "garage"})
for eid, name in ((GARAGE, "Door"), (OBSTRUCTION, "Obstruction"), (REFUSED, "Close refused")):
    base.ENTITIES.append({"entity_id": eid, "device_id": "dev-ratgdo", "platform": "esphome", "name": None,
                          "original_name": name, "translation_key": None, "disabled_by": None})
base.STATES[GARAGE] = {"state": "open", "attributes": {"friendly_name": "ratgdov2.5i Door",
                                                       "device_class": "garage", "supported_features": 11}}
base.STATES[OBSTRUCTION] = {"state": "off", "attributes": {"friendly_name": "ratgdov2.5i Obstruction",
                                                           "device_class": "problem"}}
base.STATES[REFUSED] = {"state": "off", "attributes": {"friendly_name": "ratgdov2.5i Close refused",
                                                       "device_class": "problem"}}


async def set_state(request):
    body = await request.json()
    base.STATES[body["entity_id"]]["state"] = body["state"]
    return web.json_response({"ok": True})


def app():
    a = base.app()
    a.router.add_post("/_set", set_state)
    return a


if __name__ == "__main__":
    web.run_app(app(), host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8123, print=None)
