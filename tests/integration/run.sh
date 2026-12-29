#!/usr/bin/env bash
# Door Alerts in the real hub + supervisor stack, the guest's path end to end:
# the alert over the hub's WebSocket, the _bare pop-up, the app's port and a
# Close POST; then the share removed and the same POST from the open page
# refused by the hub, with nothing reaching Home Assistant.
#
#   bash tests/integration/run.sh            # on builder.mi (needs docker, git, python3)
#
# Uses BlackDiamondHub main's tests/e2e/run_stack.sh with SUITE=caps (its fake
# Home Assistant, here with the garage door added) and EXTRA_APP_DIR (this
# app's image built by the SDK's builder, as app CI's stack-e2e does).
# The stack uses fixed names and ports (bdh-e2e-*, :8000, :5000): one run per host.
set -euo pipefail
app=$(cd "$(dirname "$0")/../.." && pwd)
work=${WORK:-$HOME/dw-int}
sdk_ref=${SDK_REF:-v0.68.0}
mkdir -p "$work"
cd "$work"

if docker ps -q --filter name=bdh-e2e- | grep -q .; then
    echo "another stack is running here (bdh-e2e-*); stop it first" >&2
    exit 2
fi

echo "::group::checkouts"
[ -d hub ] || git clone -q https://github.com/blackdiamondhub/BlackDiamondHub hub
git -C hub fetch -q origin && git -C hub checkout -q -f --detach origin/main && git -C hub clean -qfdx tests/e2e
[ -d sdk ] || git clone -q https://github.com/blackdiamondhub/bdh-sdk sdk
git -C sdk fetch -q --tags origin && git -C sdk checkout -q -f --detach "$sdk_ref"
echo "hub $(git -C hub rev-parse --short HEAD), sdk $sdk_ref"
echo "::endgroup::"

echo "::group::app image"
rm -rf dist image stack-app && mkdir -p dist stack-app
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$app":/src:ro -v "$work/dist":/dist python:3.12 \
    sh -c 'cp -r /src /tmp/src && cd /tmp/src && pip -q install build && python -m build -q --wheel --outdir /dist'
bash sdk/builder/app_artifacts.sh dist/*.whl "$app/pyproject.toml" "$work/image"
cp image/bdh-app.json image/*.whl stack-app/
cp image/base.txt stack-app/base.txt
docker save -o stack-app/image.tar bdh-app-door_watch:candidate
echo "::endgroup::"

# The hub harness's catalog.py sorts versions as dotted ints and fails on a beta
# ("0.1.0b1"); there is one version per app here, so sort by the string.
sed -i 's/key=lambda v: tuple(int(p) for p in v\["version"\].split("."))/key=lambda v: v["version"]/' hub/tests/e2e/catalog.py

# The fake HA with the garage door.
cp hub/tests/e2e/fake_ha.py hub/tests/e2e/fake_ha_base.py
cp "$app/tests/integration/fake_ha_doors.py" hub/tests/e2e/fake_ha.py

cleanup() {
    bash hub/tests/e2e/collect_logs.sh >/dev/null 2>&1 || true
    for f in hub/tests/e2e/.work/*.pid; do [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null || true; done
    docker ps -aq --filter name=bdh-e2e- | xargs -r docker rm -f >/dev/null
    for c in $(docker ps -aq --filter name=bdh-app-door_watch --filter name=bdh-app-e2e_); do docker rm -f "$c" >/dev/null; done
    docker volume rm bdh-e2e-socket bdh-e2e-state >/dev/null 2>&1 || true
}
[ "${KEEP:-}" = 1 ] || trap cleanup EXIT

(cd hub && SUITE=caps EXTRA_APP_DIR="$work/stack-app" BDH_SDK="$work/sdk" bash tests/e2e/run_stack.sh)

echo "::group::guest path"
docker run --rm --network host -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$app/tests/integration":/t:ro -v "$work/hub/tests/e2e/.work":"$work/hub/tests/e2e/.work":ro python:3.12 \
    sh -c "pip -q install --root-user-action=ignore --disable-pip-version-check requests websocket-client docker && python -u /t/test_guest_path.py $work/hub/tests/e2e/.work/stack.env"
echo "::endgroup::"
echo "GUEST-PATH-OK"
