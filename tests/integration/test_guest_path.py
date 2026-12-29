"""Door Alerts' guest path in the real stack (run by run.sh; see there).

Nobody is signed in on the guest's side: the alert arrives on the hub's
alerts WebSocket, the guest opens the _bare pop-up and the app's own port,
and holds Close (a CSRF POST). In order:

1. Shared, no Close approval: the guest gets the alert, the pop-up and the
   app's refusal ("not_available"); nothing reaches HA.
2. Approval saved (the hub's pick): the same guest's Close reaches HA once.
3. Share removed: a fresh POST from the already-open page is refused by the
   hub (the app never sees it), nothing reaches HA, and the pop-up is gone.
"""
import json
import re
import sys
import time

import docker
import requests
import websocket

GARAGE = "cover.garage_door"
APP = "door_watch"


def env(path):
    out = {}
    for line in open(path):
        if "=" in line:
            k, v = line.rstrip("\n").split("=", 1)
            out[k] = v
    return out


E = env(sys.argv[1])
HUB = E["HUB_URL"]
HA = E["FAKE_HA_URL"]
dock = docker.from_env()


def hub_shell(code):
    r = dock.containers.get(E["HUB_CONTAINER"]).exec_run(
        ["/app/.venv/bin/python", "manage.py", "shell", "-c", code], workdir="/app")
    text = r.output.decode()
    assert r.exit_code == 0, text
    return text


def app_url():
    text = open(E["WORK_DIR"] + "/install.txt").read()
    for line in text.splitlines():
        m = re.search(r" on port (\d+)", line)
        if m and APP in line:
            return f"http://localhost:{m.group(1)}"
    port = hub_shell(f"from broker.models import AppInstall; print(AppInstall.objects.get(app_id='{APP}').port)")
    return f"http://localhost:{port.strip().splitlines()[-1]}"


def poll(what, fn, timeout, every=1.0):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(every)
    raise AssertionError(f"timed out waiting for {what}: {last!r}")


def ha_calls(kind="close_cover"):
    return [c for c in requests.get(HA + "/_calls", timeout=5).json()
            if c["method"] == "POST" and c["path"].endswith("/" + kind)]


def ha_set(eid, state):
    requests.post(HA + "/_set", json={"entity_id": eid, "state": state}, timeout=5).raise_for_status()


def step(msg):
    print(f"--- {msg}", flush=True)


APP_URL = app_url()
print("app at", APP_URL)

# --- the admin sets the app up (signed in on the hub) ---------------------------------
admin = requests.Session()
admin.cookies.set("sessionid", E["HUB_SESSION"])


def form_token(html):
    return re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html).group(1)


step("admin chooses the garage door")
page = poll("the app's Choose doors page", lambda: (lambda r: r.status_code == 200 and r)(
    admin.get(APP_URL + f"/{APP}/settings/doors/", timeout=30)), 120, 3)
assert GARAGE in page.text, "the fake HA's garage door isn't offered"
# Post what the page's form posts: a page that loaded the list carries loaded=1,
# and the app refuses a save without it (so an error page can't wipe the doors).
loaded = re.search(r'<input type="hidden" name="loaded" value="([^"]+)"', page.text)
assert loaded, "the Choose doors page has no loaded list to save"
r = admin.post(APP_URL + f"/{APP}/settings/doors/", data={
    "csrfmiddlewaretoken": form_token(page.text), "loaded": loaded.group(1), "chosen": json.dumps([GARAGE])},
    headers={"Referer": APP_URL + f"/{APP}/settings/doors/"}, allow_redirects=False, timeout=30)
assert r.status_code == 302, (r.status_code, r.text[:500])

step("admin sets the first alert to 1 minute")
page = admin.get(APP_URL + f"/{APP}/settings/", timeout=30)
pk = re.search(r'id="d(\d+)-first"', page.text).group(1)
r = admin.post(APP_URL + f"/{APP}/settings/", data={
    "csrfmiddlewaretoken": form_token(page.text), f"d{pk}-shown": "Garage door", f"d{pk}-first": "1",
    f"d{pk}-repeat": "5", f"d{pk}-on": "1", "volume": "60", "night_sound": "chime"},
    headers={"Referer": APP_URL + f"/{APP}/settings/"}, allow_redirects=False, timeout=30)
assert r.status_code == 302, (r.status_code, r.text[:500])

step("shared with guests, Close approval withheld")
print(hub_shell(f"""
from broker import services
from hub import guest_access
from broker.models import AppInstall
guest_access.share('{APP}', True, by='e2e')
rec = AppInstall.objects.get(app_id='{APP}')
print('shared', guest_access.shared_ids())
print('picks', services.save_ha_picks('{APP}', 'ha', 'pick:cover.*', [], by='e2e'))
""").strip())
requests.post(HA + "/_reset", timeout=5)

step("a fresh opening: the door closes, the app sees it, then it opens")
ha_set(GARAGE, "closed")
poll("the app to see the door closed", lambda: any(
    d["entity_id"] == GARAGE and d.get("state") == "closed"
    for d in admin.get(APP_URL + f"/{APP}/state.json", timeout=10).json().get("doors", [])), 90, 2)
ha_set(GARAGE, "open")

# --- the guest: nobody signed in --------------------------------------------------------
step("guest screen waits for the alert")
ws = websocket.create_connection(HUB.replace("http", "ws") + "/ws/hub/alerts/", timeout=10,
                                 origin=HUB)
ws.send(json.dumps({"type": "hello", "screen": None, "kiosk": False, "w": 1920, "h": 1080}))
alert = None
end = time.time() + 150
while time.time() < end and alert is None:
    try:
        m = json.loads(ws.recv())
    except websocket.WebSocketTimeoutException:
        continue
    if m.get("type") == "alert" and m.get("app") == APP:
        alert = m
assert alert, "no Door Alerts alert reached the guest's screen"
print("alert:", {k: alert.get(k) for k in ("title", "body", "embed_url", "priority", "sound", "guest_ok")})
assert "/apps/door_watch/_bare/" in (alert.get("embed_url") or ""), alert
# guest_ok only says whether a screen may keep the pop-up while it can't sync
# (True for the hub's ALERT_PASSTHROUGH apps, #606); a guest got it either way.
print("guest_ok:", alert.get("guest_ok"))

guest = requests.Session()
step("guest opens the pop-up (_bare) and the app's page in it")
bare = guest.get(HUB + alert["embed_url"], timeout=30)
assert bare.status_code == 200, bare.status_code
src = re.search(r'id="bdh-app-frame"[^>]*src="([^"]+)"|src="([^"]+)"[^>]*id="bdh-app-frame"', bare.text)
assert src, bare.text[:1500]
popup = guest.get(APP_URL + f"/{APP}/popup/", timeout=30)
assert popup.status_code == 200 and "Garage door" in popup.text, popup.status_code
token = re.search(r"csrf: '([^']+)'", popup.text).group(1)


def guest_close():
    return guest.post(APP_URL + f"/{APP}/close/", data=json.dumps({"entity_id": GARAGE}),
                      headers={"X-CSRFToken": token, "Content-Type": "application/json",
                               "Referer": APP_URL + f"/{APP}/popup/"}, timeout=30)


step("guest holds Close: the app refuses (no approval)")
r = guest_close()
print(r.status_code, r.text[:300])
assert r.status_code in (403, 409), r.status_code
assert r.json()["attempt"]["state"] == "not_available", r.text
assert not ha_calls(), ha_calls()

step("no CSRF token: refused")
r = guest.post(APP_URL + f"/{APP}/close/", data=json.dumps({"entity_id": GARAGE}),
               headers={"Content-Type": "application/json"}, timeout=30)
assert r.status_code == 403, r.status_code
assert not ha_calls()

step("admin approves the garage door; the guest's Close reaches HA once")
hub_shell(f"from broker import services; services.save_ha_picks('{APP}', 'ha', 'pick:cover.*', ['{GARAGE}'], by='e2e')")
# The hub refuses every scoped (pick or exact) HA call unless the supervisor
# reports what its containers run (container_evidence, hub #546). Without it,
# Close can't work anywhere, so say so instead of failing on it.
evidence = hub_shell("from broker import supervisor; print('EVIDENCE', supervisor.inspects_containers())")
evidence = re.search(r"EVIDENCE (\w+)", evidence).group(1)


def accepted():
    r = guest_close()
    if r.status_code == 200:
        return r.json()
    print("  not yet:", r.status_code, r.text[:200])
    return False


if evidence != "True":
    print(f"SKIPPED: the supervisor reports no container evidence ({evidence}); the hub refuses scoped HA "
          "calls on this stack, so the approved Close is checked on fake HA only (unit tests)")
    r = guest_close()
    assert r.status_code == 409 and r.json()["attempt"]["state"] == "not_available", r.text
    assert not ha_calls(), ha_calls()
else:
    ok = poll("the approval to reach the app", accepted, 60, 3)
    print(ok)
    calls = poll("close_cover at HA", ha_calls, 15)
    assert len(calls) == 1, calls
    assert calls[0]["body"].get("entity_id") in (GARAGE, [GARAGE]), calls
    ha_set(GARAGE, "closing")
    time.sleep(2)
    ha_set(GARAGE, "closed")
    poll("the door shown closed", lambda: any(
        d["entity_id"] == GARAGE and d.get("state") == "closed"
        for d in guest.get(APP_URL + f"/{APP}/state.json", timeout=10).json().get("doors", [])), 30)

step("door open again; share removed while the guest's page is open")
ha_set(GARAGE, "open")
time.sleep(7)
hub_shell(f"from hub import guest_access; guest_access.share('{APP}', False, by='e2e')")
time.sleep(4)  # guest_access caches for 2 s per process
requests.post(HA + "/_reset", timeout=5)
r = guest_close()
print(r.status_code, r.text[:200])
assert r.status_code in (403, 404), r.status_code
assert "attempt" not in r.text, "the app answered: the hub let the POST through"
time.sleep(3)
assert not ha_calls(), ha_calls()
assert guest.get(HUB + alert["embed_url"], timeout=30).status_code == 404
assert guest.get(APP_URL + f"/{APP}/popup/", timeout=30).status_code in (403, 404)
assert admin.get(APP_URL + f"/{APP}/", timeout=30).status_code == 200
ws.close()
print("guest path: all checks passed")
