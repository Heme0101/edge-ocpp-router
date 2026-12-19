#!/usr/bin/env bash
# Runs EVerest's simulated charging station (two plugs, two cars) against the edge
# router's demo over OCPP 1.6J. See README "EVerest".
#
# Once, from the repository root, give the station a password (git-ignored data/ files):
#   venv/bin/python -m edge_router.auth --credentials data/everest_credentials.json \
#       add EVEREST_1 --password-file data/everest_password.json
# Then start the router first, without --tls:
#   venv/bin/python -m edge_router.sim.demo --credentials data/everest_credentials.json
# and then this script. It:
#   1. stops EVerest's own AC demo (everest-ac-demo), which has no OCPP and holds port 1880
#   2. copies EVerest's own OCPP 1.6 settings out of its image and changes only where it
#      connects (ws://127.0.0.1:9000/EVEREST_1), its password and its meter readings
#   3. starts the station
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
export TAG="${TAG:-2025.10.0-single-phase}"     # the everest-demo release this was tested with
CHARGER_ID="${CHARGER_ID:-EVEREST_1}"
ROUTER="${ROUTER:-127.0.0.1:9000}"
PASSWORD_FILE="${PASSWORD_FILE:-$REPO/data/everest_password.json}"
export OCPP_CONFIG_FILE="$REPO/data/everest_ocpp_config.json"   # holds the password: git-ignored
IMAGE="ghcr.io/everest/everest-demo/manager:${TAG}"

if ! PASSWORD="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
                 "$PASSWORD_FILE" "$CHARGER_ID" 2>/dev/null)"; then
    echo "ERROR: no password for $CHARGER_ID in $PASSWORD_FILE. Make one, from $REPO:" >&2
    echo "  venv/bin/python -m edge_router.auth --credentials data/everest_credentials.json \\" >&2
    echo "      add $CHARGER_ID --password-file data/everest_password.json" >&2
    exit 1
fi

echo "==> Stopping EVerest's own AC demo (everest-ac-demo), if it is running"
docker compose --project-name everest-ac-demo down || true

echo "==> Finding EVerest's OCPP 1.6 charger settings inside $IMAGE"
docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull "$IMAGE"
docker run --rm --entrypoint sh "$IMAGE" -c 'test -f /ext/build/run-scripts/run-sil-ocpp.sh' || {
    echo "ERROR: this image has no /ext/build/run-scripts/run-sil-ocpp.sh (the OCPP 1.6 setup)." >&2
    exit 1
}
mapfile -t FOUND < <(docker run --rm --entrypoint sh "$IMAGE" -c \
    "find / -xdev -path '*/modules/OCPP/config-docker.json' 2>/dev/null")
if [ "${#FOUND[@]}" -ne 1 ]; then
    echo "ERROR: expected one modules/OCPP/config-docker.json in the image, found ${#FOUND[@]}: ${FOUND[*]:-none}" >&2
    exit 1
fi
export OCPP_CONFIG_IN_IMAGE="${FOUND[0]}"
echo "    $OCPP_CONFIG_IN_IMAGE"

echo "==> Writing $OCPP_CONFIG_FILE: connect to ws://$ROUTER/$CHARGER_ID with its password"
mkdir -p "$(dirname "$OCPP_CONFIG_FILE")"
ORIGINAL="$(mktemp)"
trap 'rm -f "$ORIGINAL"' EXIT
docker run --rm --entrypoint cat "$IMAGE" "$OCPP_CONFIG_IN_IMAGE" > "$ORIGINAL"
umask 077                                   # the settings file holds the password
PASSWORD="$PASSWORD" python3 - "$ORIGINAL" "$OCPP_CONFIG_FILE" "$CHARGER_ID" "$ROUTER" <<'PY'
import json, os, sys
src, dst, charger_id, router = sys.argv[1:]
cfg = json.load(open(src))
internal = cfg.setdefault("Internal", {})
internal["ChargePointId"] = charger_id
internal["CentralSystemURI"] = f"{router}/{charger_id}"   # no ws:// : the profile adds it
# Security Profile 1: plain ws:// (no TLS), HTTP Basic login as charger_id + this password.
security = cfg.setdefault("Security", {})
security["SecurityProfile"] = 1
security["AuthorizationKey"] = os.environ["PASSWORD"]
core = cfg.setdefault("Core", {})
# The router needs the car's power and current to share the panel's capacity.
core["MeterValuesSampledData"] = "Energy.Active.Import.Register,Power.Active.Import,Current.Import"
core["MeterValueSampleInterval"] = 5
json.dump(cfg, open(dst, "w"), indent=4)
PY
chmod 600 "$OCPP_CONFIG_FILE"               # a file left by an older run keeps its old permissions

echo "==> Starting EVerest (Ctrl+C to stop). Control page: http://127.0.0.1:1880/ui"
docker compose --file "$HERE/docker-compose.yml" up
