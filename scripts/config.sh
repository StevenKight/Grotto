#!/usr/bin/env bash
# ==============================================================================
#  Media Server Stack — Wiring Script (Step 2)
#  Connects all services together after `docker compose up -d`.
#
#  Prerequisites before running this script:
#    1. All containers must be running (docker compose up -d)
#
#  Usage:
#    chmod +x config.sh
#    ./config.sh
#
#  Requirements:
#    curl and jq — sudo apt install -y curl jq
# ==============================================================================

set -euo pipefail

# ------------------------------------------------------------------------------
#  Load .env
# ------------------------------------------------------------------------------

if [ ! -f .env ]; then
    echo "ERROR: .env file not found. Copy .env.example to .env and fill it in."
    exit 1
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

SERVER_IP="${SERVER_IP:-localhost}"
QBIT_USER="${QBIT_USER:-admin}"
BAZARR_USER="${BAZARR_USER:-admin}"

# ------------------------------------------------------------------------------
#  Colours and helpers
# ------------------------------------------------------------------------------

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()    { echo -e "${BLUE}[INFO]${NC}  $*"; }
success() { echo -e "${GREEN}[OK]${NC}    $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }

wait_for() {
    local name="$1"
    local url="$2"
    local attempts=0
    local max=30

    info "Waiting for $name..."
    # No -f: curl suppresses the body and exits non-zero on 4xx, so with -f the
    # 401/403 cases below could never match even though they mean "up".
    until curl -s -o /dev/null -w "%{http_code}" "$url" 2>/dev/null \
          | grep -qE '^(200|401|403)$'; do
        attempts=$((attempts + 1))
        [ "$attempts" -ge "$max" ] && error "$name did not respond. Check: docker logs ${name,,}"
        sleep 3
    done
    success "$name is ready"
}

read_api_key() {
    local config_file="$1"
    local attempts=0
    local max=20

    until [ -f "$config_file" ]; do
        attempts=$((attempts + 1))
        [ "$attempts" -ge "$max" ] && error "Config not found: $config_file"
        sleep 3
    done

    grep -oP '(?<=<ApiKey>)[^<]+' "$config_file" || error "No API key in $config_file"
}

# ------------------------------------------------------------------------------
#  Preflight
# ------------------------------------------------------------------------------

echo ""
echo "======================================"
echo "  Media Server Stack — Wiring"
echo "======================================"
echo ""

[ -z "${QBIT_PASS:-}" ] && error "QBIT_PASS is not set in .env"
[[ "$QBIT_PASS" == changeme* ]] && error "QBIT_PASS in .env is still the public example. Set your own."
[ -z "${BAZARR_PASS:-}" ] && error "BAZARR_PASS is not set in .env"
[[ "$BAZARR_PASS" == changeme* ]] && error "BAZARR_PASS in .env is still the public example. Set your own."

# ------------------------------------------------------------------------------
#  Wait for all services
# ------------------------------------------------------------------------------

echo ""
info "Waiting for all services to be ready..."
wait_for "Prowlarr"    "http://${SERVER_IP}:${PROWLARR_PORT}/login"
wait_for "Sonarr"      "http://${SERVER_IP}:${SONARR_PORT}/login"
wait_for "Radarr"      "http://${SERVER_IP}:${RADARR_PORT}/login"
wait_for "qBittorrent" "http://${SERVER_IP}:${QBIT_PORT}"
wait_for "Bazarr"      "http://${SERVER_IP}:${BAZARR_PORT}"

# ------------------------------------------------------------------------------
#  Authenticate against qBittorrent
#
#  qBittorrent only prints a temporary password when no permanent one is set,
#  and that password dies with the container. So we try QBIT_PASS first (the
#  steady state on re-runs) and fall back to scraping the log (first run).
# ------------------------------------------------------------------------------

echo ""
info "Authenticating against qBittorrent..."

QBIT_COOKIES=$(mktemp)
trap 'rm -f "$QBIT_COOKIES"' EXIT

qbit_login() {
    # Echoes the HTTP status. No -f, so 4xx still reports its real code.
    local answer
    answer=$(curl -s \
        -w '\n%{http_code}' \
        -c "$QBIT_COOKIES" \
        -H "Referer: http://${SERVER_IP}:${QBIT_PORT}" \
        -H "Origin: http://${SERVER_IP}:${QBIT_PORT}" \
        --data-urlencode "username=${QBIT_USER}" \
        --data-urlencode "password=$1" \
        "http://${SERVER_IP}:${QBIT_PORT}/api/v2/auth/login" 2>/dev/null || true)
    # Older versions answer a wrong password with 200 and this text.
    if [[ "$answer" == Fails.* ]]; then echo 401; else echo "${answer##*$'\n'}"; fi
}

read_temp_password() {
    docker logs qbittorrent 2>&1 \
        | grep -oP '(?<=temporary password is provided for this session: )\S+' \
        | tail -1 || true
}

# A previous run may have left this host's IP banned after failed attempts.
# The ban list is in-memory, so a restart clears it.
clear_qbit_ban() {
    warn "qBittorrent has banned this IP after failed auth attempts — restarting it to clear the ban"
    docker restart qbittorrent > /dev/null
    wait_for "qBittorrent" "http://${SERVER_IP}:${QBIT_PORT}"
}

qbit_authenticate() {
    local status

    # 1. The permanent password from .env — the expected path on any re-run.
    status=$(qbit_login "$QBIT_PASS")
    if [[ "$status" == "200" || "$status" == "204" ]]; then
        success "Authenticated with QBIT_PASS from .env"
        return 0
    fi
    [ "$status" = "403" ] && clear_qbit_ban

    # 2. The temporary password from the container log — first run only.
    local temp_pass
    temp_pass=$(read_temp_password)
    if [ -n "$temp_pass" ]; then
        info "Falling back to the temporary password from the container log"
        status=$(qbit_login "$temp_pass")
        if [[ "$status" == "200" || "$status" == "204" ]]; then
            success "Authenticated with the temporary password"
            return 0
        fi
        if [ "$status" = "403" ]; then
            clear_qbit_ban
            # The restart minted a fresh temporary password — re-read and retry.
            temp_pass=$(read_temp_password)
            status=$(qbit_login "$temp_pass")
            if [[ "$status" == "200" || "$status" == "204" ]]; then
                success "Authenticated with the temporary password"
                return 0
            fi
        fi
    fi

    echo ""
    warn "qBittorrent returned HTTP ${status:-000} (expected 200 or 204)"
    error "qBittorrent authentication failed. Check QBIT_USER and QBIT_PASS in .env.
  If you changed QBIT_PASS, set the same password in qBittorrent's own settings first."
}

qbit_authenticate

# ------------------------------------------------------------------------------
#  Harden qBittorrent WebUI auth
#
#  Set QBIT_PASS as the permanent password. Until one is set, qBittorrent
#  regenerates a temporary password on every restart, which silently
#  invalidates the credentials stored in Sonarr/Radarr/Prowlarr.
#
#  The subnet bypass is switched off because Docker can make a connection from
#  outside look like one from its own network, which skipped the password.
#
#  setPreferences takes the password in the clear and hashes it itself, so we
#  never have to generate a PBKDF2 digest here.
# ------------------------------------------------------------------------------

echo ""
info "Hardening qBittorrent WebUI auth..."

QBIT_PREFS=$(jq -n --arg pass "$QBIT_PASS" \
    '{web_ui_password: $pass, bypass_auth_subnet_whitelist_enabled: false}')

QB_STATUS=$(curl -s \
    -o /dev/null \
    -w "%{http_code}" \
    -b "$QBIT_COOKIES" \
    -H "Referer: http://${SERVER_IP}:${QBIT_PORT}" \
    --data-urlencode "json=${QBIT_PREFS}" \
    "http://${SERVER_IP}:${QBIT_PORT}/api/v2/app/setPreferences" \
    2>/dev/null || true)

if [[ "$QB_STATUS" == "200" || "$QB_STATUS" == "204" ]]; then
    success "Permanent password set, and nobody gets in without it"
else
    error "qBittorrent didn't take the new settings (HTTP ${QB_STATUS}).
  Its password may still be skipped for some addresses."
fi

# ------------------------------------------------------------------------------
#  Read *arr API keys
# ------------------------------------------------------------------------------

echo ""
info "Reading API keys..."

SONARR_KEY=$(read_api_key "${SONARR_CONFIG}/config.xml")
success "Sonarr:   ${SONARR_KEY:0:8}..."

RADARR_KEY=$(read_api_key "${RADARR_CONFIG}/config.xml")
success "Radarr:   ${RADARR_KEY:0:8}..."

PROWLARR_KEY=$(read_api_key "${PROWLARR_CONFIG}/config.xml")
success "Prowlarr: ${PROWLARR_KEY:0:8}..."

# ------------------------------------------------------------------------------
#  Adding things to Sonarr, Radarr and Prowlarr
# ------------------------------------------------------------------------------

# Usage: request <method> <url> <api key> [json]
# Leaves the answer in $reply and $status.
request() {
    reply=$(curl -s -w '\n%{http_code}' -X "$1" "$2" \
        -H "X-Api-Key: $3" \
        -H "Content-Type: application/json" \
        ${4:+--data-binary "$4"} || true)
    status="${reply##*$'\n'}"
    reply="${reply%$'\n'*}"
}

# Usage: add <what> <url> <api key> <json>
# Something that is already there gets the address and login it should have, and
# keeps the rest of its settings. Anything that goes wrong stops the script,
# because the stack wouldn't work.
add() {
    local what="$1" url="$2" key="$3" json="$4"
    local reply status fixed result="$1"

    request POST "$url" "$key" "$json"

    if grep -qi 'already configured' <<< "$reply"; then
        success "Already there: ${what}"
        return
    fi
    if grep -qi 'should be unique' <<< "$reply"; then
        result="Updated: ${what}"
        request GET "$url" "$key"
        fixed=$(jq -e --argjson new "$json" '
            ($new.fields | map(select(.name | test("categor"; "i") | not)
                | {(.name): .value}) | add) as $ours
            | first(.[] | select((.name | ascii_downcase) == ($new.name | ascii_downcase)))
            | .fields |= map(.name as $n | if $ours | has($n) then .value = $ours[$n] else . end)
        ' <<< "$reply") || error "${what} is there but can't be read (HTTP ${status})"
        request PUT "${url}/$(jq .id <<< "$fixed")" "$key" "$fixed"
    fi

    [[ "$status" == 2* ]] || error "${what} failed (HTTP ${status}):
$(jq -r '.[]?.errorMessage // .message // .' <<< "$reply" 2>/dev/null || echo "$reply")"
    success "$result"
}

# Usage: qbit_client <category field> <category>
qbit_client() {
    jq -n --arg user "$QBIT_USER" --arg pass "$QBIT_PASS" \
        --argjson port "$QBIT_PORT" --arg field "$1" --arg category "$2" '{
            name: "qBittorrent",
            implementation: "QBittorrent",
            configContract: "QBittorrentSettings",
            enable: true,
            protocol: "torrent",
            priority: 1,
            fields: [
                {name: "host",     value: "qbittorrent"},
                {name: "port",     value: $port},
                {name: "username", value: $user},
                {name: "password", value: $pass},
                {name: $field,     value: $category}
            ]
        }'
}

# Usage: prowlarr_app <name> <url inside Docker> <api key> <categories>
prowlarr_app() {
    jq -n --arg name "$1" --arg url "$2" --arg key "$3" --argjson categories "$4" '{
        name: $name,
        implementation: $name,
        configContract: ($name + "Settings"),
        syncLevel: "fullSync",
        fields: [
            {name: "prowlarrUrl",    value: "http://prowlarr:9696"},
            {name: "baseUrl",        value: $url},
            {name: "apiKey",         value: $key},
            {name: "syncCategories", value: $categories}
        ]
    }'
}

SONARR_API="http://${SERVER_IP}:${SONARR_PORT}/api/v3"
RADARR_API="http://${SERVER_IP}:${RADARR_PORT}/api/v3"
PROWLARR_API="http://${SERVER_IP}:${PROWLARR_PORT}/api/v1"

echo ""
info "Connecting qBittorrent..."
add "qBittorrent in Sonarr" "${SONARR_API}/downloadclient" "$SONARR_KEY" \
    "$(qbit_client tvCategory tv-sonarr)"
add "qBittorrent in Radarr" "${RADARR_API}/downloadclient" "$RADARR_KEY" \
    "$(qbit_client movieCategory radarr)"
# Sonarr and Radarr hand over their own grabs. This one is for the Search tab in
# Prowlarr's own UI, the main way to test an indexer in isolation.
add "qBittorrent in Prowlarr" "${PROWLARR_API}/downloadclient" "$PROWLARR_KEY" \
    "$(qbit_client category prowlarr | jq '. + {categories: []}')"

# Inside Docker each app keeps its own port, whatever .env publishes it as.
echo ""
info "Connecting Prowlarr..."
add "Sonarr in Prowlarr" "${PROWLARR_API}/applications" "$PROWLARR_KEY" \
    "$(prowlarr_app Sonarr http://sonarr:8989 "$SONARR_KEY" \
        '[5000, 5010, 5020, 5030, 5040, 5045, 5050]')"
add "Radarr in Prowlarr" "${PROWLARR_API}/applications" "$PROWLARR_KEY" \
    "$(prowlarr_app Radarr http://radarr:7878 "$RADARR_KEY" \
        '[2000, 2010, 2020, 2030, 2040, 2045, 2050, 2060, 2070, 2080]')"

echo ""
info "Configuring root folders..."
for folder in /media/tvshows /media/anime; do
    add "Sonarr root folder ${folder}" "${SONARR_API}/rootfolder" "$SONARR_KEY" \
        "{\"path\": \"${folder}\"}"
done
add "Radarr root folder /media/movies" "${RADARR_API}/rootfolder" "$RADARR_KEY" \
    '{"path": "/media/movies"}'

# ------------------------------------------------------------------------------
#  Connect Bazarr to Sonarr and Radarr
#
#  The login goes first: without one, Bazarr's page hands its own API key to any
#  visitor, and with it the Sonarr and Radarr keys. It goes through the API
#  because Bazarr hashes the password itself.
#
#  The connection details are patched into config.yaml, and the restart makes
#  Bazarr boot with them.
# ------------------------------------------------------------------------------

echo ""
info "Configuring Bazarr to Sonarr and Radarr connections..."

BAZARR_YAML="${BAZARR_CONFIG}/config/config.yaml"

[ -f "$BAZARR_YAML" ] || error "Bazarr config not found at ${BAZARR_YAML}. Is the bazarr container running?"

BAZARR_KEY=$(sed -n "/^auth:/,/^[a-z]/s/^  apikey: *//p" "$BAZARR_YAML" | tr -d "'\"")
[ -n "$BAZARR_KEY" ] || error "No API key in ${BAZARR_YAML}"

BAZARR_STATUS=$(curl -s \
    -o /dev/null \
    -w "%{http_code}" \
    -H "X-API-KEY: ${BAZARR_KEY}" \
    --data-urlencode "settings-auth-type=form" \
    --data-urlencode "settings-auth-username=${BAZARR_USER}" \
    --data-urlencode "settings-auth-password=${BAZARR_PASS}" \
    "http://${SERVER_IP}:${BAZARR_PORT}/api/system/settings" \
    2>/dev/null || true)
[ "$BAZARR_STATUS" = "204" ] || error "Bazarr didn't take the login (HTTP ${BAZARR_STATUS}). It may still be open to anyone on the network."

BAZARR_PAGE=$(curl -s "http://${SERVER_IP}:${BAZARR_PORT}/") || error "Bazarr's page can't be read to check the login"
[[ "$BAZARR_PAGE" != *"$BAZARR_KEY"* ]] || error "Bazarr still shows its API key without a login"
success "Bazarr login set, and nobody gets in without it"

sed -i \
    -e 's/^  use_sonarr:.*/  use_sonarr: true/' \
    -e 's/^  use_radarr:.*/  use_radarr: true/' \
    "$BAZARR_YAML"

sed -i "/^sonarr:/,/^[a-z]/{
    s|^  ip:.*|  ip: sonarr|
    s|^  apikey:.*|  apikey: ${SONARR_KEY}|
    s|^  port:.*|  port: 8989|
    s|^  base_url:.*|  base_url: ''|
}" "$BAZARR_YAML"

sed -i "/^radarr:/,/^[a-z]/{
    s|^  ip:.*|  ip: radarr|
    s|^  apikey:.*|  apikey: ${RADARR_KEY}|
    s|^  port:.*|  port: 7878|
    s|^  base_url:.*|  base_url: ''|
}" "$BAZARR_YAML"

docker restart bazarr > /dev/null
wait_for "Bazarr" "http://${SERVER_IP}:${BAZARR_PORT}"
success "Bazarr connected to Sonarr and Radarr"

# ------------------------------------------------------------------------------
#  Done
# ------------------------------------------------------------------------------

echo ""
echo "======================================"
echo "  Configuration Complete"
echo "======================================"
echo ""
echo "  qBittorrent WebUI:"
echo ""
echo "    User: ${QBIT_USER}"
echo "    Pass: QBIT_PASS from .env (now set permanently)"
echo ""
echo "  Bazarr:"
echo ""
echo "    User: ${BAZARR_USER}"
echo "    Pass: BAZARR_PASS from .env"
echo ""
echo "  Remaining manual steps:"
echo ""
echo "  1. Add indexers in Prowlarr — they sync to Sonarr"
echo "     and Radarr automatically:"
echo "     http://${SERVER_IP}:${PROWLARR_PORT} > Indexers > Add Indexer"
echo ""
echo "  2. Add subtitle providers in Bazarr:"
echo "     http://${SERVER_IP}:${BAZARR_PORT}"
echo "     Settings > Providers > Add Provider"
echo "     Recommended: OpenSubtitles (free account required)"
echo "     For anime: also add Animetosho"
echo ""
echo "  3. Setup Shoko Server:"
echo "     http://${SERVER_IP}:${SHOKO_PORT}"
echo ""
echo "======================================"
echo ""