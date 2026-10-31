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
error()   { echo -e "${RED}[ERROR]${NC} $*"; exit 1; }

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

    grep -oP '(?<=<ApiKey>)[^<]+' "$config_file"
}

# ------------------------------------------------------------------------------
#  Preflight
# ------------------------------------------------------------------------------

echo ""
echo "======================================"
echo "  Media Server Stack — Wiring"
echo "======================================"
echo ""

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
    curl -s \
        -o /dev/null \
        -w "%{http_code}" \
        -c "$QBIT_COOKIES" \
        -H "Referer: http://${SERVER_IP}:${QBIT_PORT}" \
        -H "Origin: http://${SERVER_IP}:${QBIT_PORT}" \
        --data-urlencode "username=${QBIT_USER}" \
        --data-urlencode "password=$1" \
        "http://${SERVER_IP}:${QBIT_PORT}/api/v2/auth/login" 2>/dev/null || echo "000"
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
    if [ -n "${QBIT_PASS:-}" ]; then
        status=$(qbit_login "$QBIT_PASS")
        if [[ "$status" == "200" || "$status" == "204" ]]; then
            success "Authenticated with QBIT_PASS from .env"
            return 0
        fi
        [ "$status" = "403" ] && clear_qbit_ban
    fi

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
    error "qBittorrent authentication failed. Check QBIT_USER and QBIT_PASS in .env"
}

qbit_authenticate

# ------------------------------------------------------------------------------
#  Harden qBittorrent WebUI auth
#
#  Two changes, both of which stop the *arrs from ever being locked out:
#
#    1. Set QBIT_PASS as the permanent password. Until one is set, qBittorrent
#       regenerates a temporary password on every restart, which silently
#       invalidates the credentials stored in Sonarr/Radarr/Prowlarr.
#    2. Whitelist the Docker subnet so the *arrs bypass WebUI auth entirely.
#       Without this, a rotated password means repeated 401s, and qBittorrent
#       eventually IP-bans the container.
#
#  setPreferences takes the password in the clear and hashes it itself, so we
#  never have to generate a PBKDF2 digest here.
# ------------------------------------------------------------------------------

echo ""
info "Hardening qBittorrent WebUI auth..."

if [ -z "${QBIT_PASS:-}" ]; then
    warn "QBIT_PASS is not set in .env — skipping"
    warn "qBittorrent will keep regenerating a temporary password on each restart,"
    warn "which will break the download client connections below."
else
    AUTH_SUBNET="${QBIT_AUTH_SUBNET:-}"

    if [ -z "$AUTH_SUBNET" ]; then
        QBIT_NETWORK=$(docker inspect qbittorrent \
            --format '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}' \
            2>/dev/null | head -1)
        if [ -n "$QBIT_NETWORK" ]; then
            AUTH_SUBNET=$(docker network inspect "$QBIT_NETWORK" \
                --format '{{range .IPAM.Config}}{{.Subnet}}{{"\n"}}{{end}}' \
                2>/dev/null | head -1)
        fi
    fi

    if [ -z "$AUTH_SUBNET" ]; then
        warn "Could not auto-detect the Docker subnet — set QBIT_AUTH_SUBNET in .env"
        warn "Proceeding with the permanent password only"
        QBIT_PREFS=$(jq -n \
            --arg pass "$QBIT_PASS" \
            '{web_ui_password: $pass}')
    else
        info "Docker subnet: ${AUTH_SUBNET}"
        QBIT_PREFS=$(jq -n \
            --arg pass "$QBIT_PASS" \
            --arg subnet "$AUTH_SUBNET" \
            '{
                web_ui_password: $pass,
                bypass_auth_subnet_whitelist_enabled: true,
                bypass_auth_subnet_whitelist: $subnet
            }')
    fi

    QB_STATUS=$(curl -s \
        -o /dev/null \
        -w "%{http_code}" \
        -b "$QBIT_COOKIES" \
        -H "Referer: http://${SERVER_IP}:${QBIT_PORT}" \
        --data-urlencode "json=${QBIT_PREFS}" \
        "http://${SERVER_IP}:${QBIT_PORT}/api/v2/app/setPreferences" \
        2>/dev/null || echo "000")

    if [[ "$QB_STATUS" == "200" || "$QB_STATUS" == "204" ]]; then
        success "Permanent password set — it now survives container restarts"
        [ -n "$AUTH_SUBNET" ] && success "Auth bypass enabled for ${AUTH_SUBNET}"
    else
        warn "setPreferences returned HTTP ${QB_STATUS} — WebUI auth left unchanged"
    fi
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
#  Connect qBittorrent to Sonarr
# ------------------------------------------------------------------------------

echo ""
info "Connecting qBittorrent to Sonarr..."

RESULT=$(curl -sf -X POST \
    "http://${SERVER_IP}:${SONARR_PORT}/api/v3/downloadclient" \
    -H "X-Api-Key: ${SONARR_KEY}" \
    -H "Content-Type: application/json" \
    -d "{
        \"name\": \"qBittorrent\",
        \"implementation\": \"QBittorrent\",
        \"configContract\": \"QBittorrentSettings\",
        \"enable\": true,
        \"protocol\": \"torrent\",
        \"priority\": 1,
        \"fields\": [
            {\"name\": \"host\",       \"value\": \"qbittorrent\"},
            {\"name\": \"port\",       \"value\": ${QBIT_PORT}},
            {\"name\": \"username\",   \"value\": \"${QBIT_USER}\"},
            {\"name\": \"password\",   \"value\": \"${QBIT_PASS:-}\"},
            {\"name\": \"tvCategory\", \"value\": \"tv-sonarr\"}
        ]
    }" 2>/dev/null || echo "")

if echo "$RESULT" | jq -e '.id' &>/dev/null; then
    success "qBittorrent connected to Sonarr"
else
    warn "qBittorrent may already be connected to Sonarr — skipping"
fi

# ------------------------------------------------------------------------------
#  Connect qBittorrent to Radarr
# ------------------------------------------------------------------------------

echo ""
info "Connecting qBittorrent to Radarr..."

RESULT=$(curl -sf -X POST \
    "http://${SERVER_IP}:${RADARR_PORT}/api/v3/downloadclient" \
    -H "X-Api-Key: ${RADARR_KEY}" \
    -H "Content-Type: application/json" \
    -d "{
        \"name\": \"qBittorrent\",
        \"implementation\": \"QBittorrent\",
        \"configContract\": \"QBittorrentSettings\",
        \"enable\": true,
        \"protocol\": \"torrent\",
        \"priority\": 1,
        \"fields\": [
            {\"name\": \"host\",          \"value\": \"qbittorrent\"},
            {\"name\": \"port\",          \"value\": ${QBIT_PORT}},
            {\"name\": \"username\",      \"value\": \"${QBIT_USER}\"},
            {\"name\": \"password\",      \"value\": \"${QBIT_PASS:-}\"},
            {\"name\": \"movieCategory\", \"value\": \"radarr\"}
        ]
    }" 2>/dev/null || echo "")

if echo "$RESULT" | jq -e '.id' &>/dev/null; then
    success "qBittorrent connected to Radarr"
else
    warn "qBittorrent may already be connected to Radarr — skipping"
fi

# ------------------------------------------------------------------------------
#  Connect qBittorrent to Prowlarr
#
#  Sonarr and Radarr each hand their own grabs to qBittorrent, so this is not
#  on the automated path. It is what makes the "Search" tab in Prowlarr's own
#  UI able to grab a release directly, which is the main way to test an
#  indexer in isolation.
# ------------------------------------------------------------------------------

echo ""
info "Connecting qBittorrent to Prowlarr..."

RESULT=$(curl -sf -X POST \
    "http://${SERVER_IP}:${PROWLARR_PORT}/api/v1/downloadclient" \
    -H "X-Api-Key: ${PROWLARR_KEY}" \
    -H "Content-Type: application/json" \
    -d "{
        \"name\": \"qBittorrent\",
        \"implementation\": \"QBittorrent\",
        \"configContract\": \"QBittorrentSettings\",
        \"enable\": true,
        \"protocol\": \"torrent\",
        \"priority\": 1,
        \"categories\": [],
        \"fields\": [
            {\"name\": \"host\",     \"value\": \"qbittorrent\"},
            {\"name\": \"port\",     \"value\": ${QBIT_PORT}},
            {\"name\": \"username\", \"value\": \"${QBIT_USER}\"},
            {\"name\": \"password\", \"value\": \"${QBIT_PASS:-}\"},
            {\"name\": \"category\", \"value\": \"prowlarr\"}
        ]
    }" 2>/dev/null || echo "")

if echo "$RESULT" | jq -e '.id' &>/dev/null; then
    success "qBittorrent connected to Prowlarr"
else
    warn "qBittorrent may already be connected to Prowlarr — skipping"
fi

# ------------------------------------------------------------------------------
#  Connect Prowlarr to Sonarr
# ------------------------------------------------------------------------------

echo ""
info "Connecting Prowlarr to Sonarr..."

RESULT=$(curl -sf -X POST \
    "http://${SERVER_IP}:${PROWLARR_PORT}/api/v1/applications" \
    -H "X-Api-Key: ${PROWLARR_KEY}" \
    -H "Content-Type: application/json" \
    -d "{
        \"name\": \"Sonarr\",
        \"implementation\": \"Sonarr\",
        \"configContract\": \"SonarrSettings\",
        \"syncLevel\": \"fullSync\",
        \"fields\": [
            {\"name\": \"prowlarrUrl\",    \"value\": \"http://prowlarr:${PROWLARR_PORT}\"},
            {\"name\": \"baseUrl\",        \"value\": \"http://sonarr:${SONARR_PORT}\"},
            {\"name\": \"apiKey\",         \"value\": \"${SONARR_KEY}\"},
            {\"name\": \"syncCategories\", \"value\": [5000, 5010, 5020, 5030, 5040, 5045, 5050]}
        ]
    }" 2>/dev/null || echo "")

if echo "$RESULT" | jq -e '.id' &>/dev/null; then
    success "Prowlarr connected to Sonarr"
else
    warn "Prowlarr may already be connected to Sonarr — skipping"
fi

# ------------------------------------------------------------------------------
#  Connect Prowlarr to Radarr
# ------------------------------------------------------------------------------

echo ""
info "Connecting Prowlarr to Radarr..."

RESULT=$(curl -sf -X POST \
    "http://${SERVER_IP}:${PROWLARR_PORT}/api/v1/applications" \
    -H "X-Api-Key: ${PROWLARR_KEY}" \
    -H "Content-Type: application/json" \
    -d "{
        \"name\": \"Radarr\",
        \"implementation\": \"Radarr\",
        \"configContract\": \"RadarrSettings\",
        \"syncLevel\": \"fullSync\",
        \"fields\": [
            {\"name\": \"prowlarrUrl\",    \"value\": \"http://prowlarr:${PROWLARR_PORT}\"},
            {\"name\": \"baseUrl\",        \"value\": \"http://radarr:${RADARR_PORT}\"},
            {\"name\": \"apiKey\",         \"value\": \"${RADARR_KEY}\"},
            {\"name\": \"syncCategories\", \"value\": [2000, 2010, 2020, 2030, 2040, 2045, 2050, 2060, 2070, 2080]}
        ]
    }" 2>/dev/null || echo "")

if echo "$RESULT" | jq -e '.id' &>/dev/null; then
    success "Prowlarr connected to Radarr"
else
    warn "Prowlarr may already be connected to Radarr — skipping"
fi

# ------------------------------------------------------------------------------
#  Configure Sonarr root folders
# ------------------------------------------------------------------------------

echo ""
info "Configuring Sonarr root folders..."

for folder in "/media/tvshows" "/media/anime"; do
    RESULT=$(curl -sf -X POST \
        "http://${SERVER_IP}:${SONARR_PORT}/api/v3/rootfolder" \
        -H "X-Api-Key: ${SONARR_KEY}" \
        -H "Content-Type: application/json" \
        -d "{\"path\": \"${folder}\"}" \
        2>/dev/null || echo "")

    if echo "$RESULT" | jq -e '.id' &>/dev/null; then
        success "Sonarr root folder added: ${folder}"
    else
        warn "Sonarr root folder may already exist: ${folder} — skipping"
    fi
done

# ------------------------------------------------------------------------------
#  Configure Radarr root folder
# ------------------------------------------------------------------------------

echo ""
info "Configuring Radarr root folder..."

RESULT=$(curl -sf -X POST \
    "http://${SERVER_IP}:${RADARR_PORT}/api/v3/rootfolder" \
    -H "X-Api-Key: ${RADARR_KEY}" \
    -H "Content-Type: application/json" \
    -d "{\"path\": \"/media/movies\"}" \
    2>/dev/null || echo "")

if echo "$RESULT" | jq -e '.id' &>/dev/null; then
    success "Radarr root folder added: /media/movies"
else
    warn "Radarr root folder may already exist: /media/movies — skipping"
fi

# ------------------------------------------------------------------------------
#  Connect Bazarr to Sonarr and Radarr
#  Bazarr has no settings API — we patch its config.yaml directly and
#  restart the container so it boots with the correct connection details.
# ------------------------------------------------------------------------------

echo ""
info "Configuring Bazarr to Sonarr and Radarr connections..."

BAZARR_YAML="${BAZARR_CONFIG}/config/config.yaml"

[ -f "$BAZARR_YAML" ] || error "Bazarr config not found at ${BAZARR_YAML}. Is the bazarr container running?"

sed -i \
    -e 's/^  use_sonarr:.*/  use_sonarr: true/' \
    -e 's/^  use_radarr:.*/  use_radarr: true/' \
    "$BAZARR_YAML"

sed -i "/^sonarr:/,/^[a-z]/{
    s|^  ip:.*|  ip: sonarr|
    s|^  apikey:.*|  apikey: ${SONARR_KEY}|
    s|^  port:.*|  port: ${SONARR_PORT}|
    s|^  base_url:.*|  base_url: ''|
}" "$BAZARR_YAML"

sed -i "/^radarr:/,/^[a-z]/{
    s|^  ip:.*|  ip: radarr|
    s|^  apikey:.*|  apikey: ${RADARR_KEY}|
    s|^  port:.*|  port: ${RADARR_PORT}|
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