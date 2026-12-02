#!/usr/bin/env bash
# Start a throwaway Home Assistant with this integration and add the lock.
# First run onboards HA (user "dev", random password saved in
# dev/config/.dev_password) and adds the lock from .env. Later runs just start
# the container. dev/down.sh stops it and wipes it.
#
# This instance can operate your real lock, so:
#   - it listens on 127.0.0.1 only (see docker-compose.yml);
#   - the password is random per setup, and the files holding it are mode 600;
#   - credentials and tokens are sent to curl on stdin or from a 600 file,
#     never as command-line arguments (those show up in `ps`).
set -euo pipefail
umask 077
cd "$(dirname "$0")"
HA=http://127.0.0.1:8123
CID="$HA/"

env_file=""
for f in ../.env ../../.env; do [[ -f $f ]] && { env_file=$f; break; }; done
[[ -n $env_file ]] || { echo "No .env found in the repo or its parent (TAPO_USERNAME, TAPO_PASSWORD, TAPO_LOCK_IP)"; exit 1; }
set -a; source "$env_file"; set +a

mkdir -p config
chmod 700 config
docker compose up -d >/dev/null
printf "Waiting for Home Assistant"
until curl -sf -o /dev/null "$HA/api/onboarding" 2>/dev/null || curl -sf -o /dev/null "$HA/manifest.json"; do printf .; sleep 2; done; echo

json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
# POST a JSON (or form) body read from stdin. Extra arguments are curl options.
post() { local url=$1; shift; curl -sf -X POST "$url" "$@" --data-binary @-; }

if [[ -f config/.storage/onboarding ]] && grep -q '"user"' config/.storage/onboarding; then
  echo "Already set up. Open $HA (user dev, password in dev/config/.dev_password)."; exit 0
fi

DEV_PW=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
export DEV_PW
printf '%s\n' "$DEV_PW" > config/.dev_password
chmod 600 config/.dev_password

code=$(CID="$CID" python3 -c 'import json,os; print(json.dumps({"client_id":os.environ["CID"],"name":"Dev","username":"dev","password":os.environ["DEV_PW"],"language":"en"}))' \
  | post "$HA/api/onboarding/users" -H 'Content-Type: application/json' | json '["auth_code"]')
unset DEV_PW
token=$(printf 'grant_type=authorization_code&code=%s&client_id=%s' "$code" "$CID" \
  | post "$HA/auth/token" | json '["access_token"]')

# The bearer token goes in a 600 file that curl reads, not on the command line.
umask 077
printf 'Authorization: Bearer %s\nContent-Type: application/json\n' "$token" > config/.dev_headers
chmod 600 config/.dev_headers
auth=(-H @config/.dev_headers)
echo '{}' | post "$HA/api/onboarding/core_config" "${auth[@]}" >/dev/null
echo '{}' | post "$HA/api/onboarding/analytics" "${auth[@]}" >/dev/null
printf '{"client_id":"%s","redirect_uri":"%s/?auth_callback=1"}' "$CID" "${HA}" \
  | post "$HA/api/onboarding/integration" "${auth[@]}" >/dev/null

flow=$(echo '{"handler":"tapo_dl100"}' | post "$HA/api/config/config_entries/flow" "${auth[@]}" | json '["flow_id"]')
# The TP-Link credentials are written to curl's stdin, never to its arguments.
TAPO_LOCK_NAME="${TAPO_LOCK_NAME:-Front Door}" python3 -c 'import json,os; print(json.dumps({"name":os.environ["TAPO_LOCK_NAME"],"ip":os.environ["TAPO_LOCK_IP"],"cloud_username":os.environ["TAPO_USERNAME"],"cloud_password":os.environ["TAPO_PASSWORD"],"poll_seconds":300}))' \
  | curl -s -X POST "$HA/api/config/config_entries/flow/$flow" "${auth[@]}" --data-binary @- \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("Add lock:", r.get("type"), r.get("errors") or r.get("title",""))'

printf '%s\n' "$token" > config/.dev_token
chmod 600 config/.dev_token
echo "Open $HA (user dev, password in dev/config/.dev_password). API token: dev/config/.dev_token."
