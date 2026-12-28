#!/usr/bin/env bash
#
# Sets up and starts a self-hosted SonarQube Community Build on Debian, with PostgreSQL,
# in Docker. Safe to run again: a step that is already done is skipped.
#
#   1. Install Docker             skipped if `docker compose` works
#   2. Write the configuration    each file is skipped if it exists
#   3. Start the containers       always
#   4. Install the Rust plugin    skipped if the server already has one
#
# Run it as yourself; it uses sudo where it needs to.
# Test: tests/python/test_sonarqube.py

set -euo pipefail

SONARQUBE_DIR="${SONARQUBE_DIR:-/etc/sonarqube}"
SONARQUBE_BIND="${SONARQUBE_BIND:-0.0.0.0}"
SONARQUBE_WAIT="${SONARQUBE_WAIT:-900}"  # seconds to wait for a new server to come up

SONARQUBE_IMAGE="sonarqube:26.12.0.136340-community"
POSTGRES_IMAGE="postgres:17"
PLUGIN_VERSION="1.8.1.3395"
PLUGIN_JAR="sonar-rust-plugin-${PLUGIN_VERSION}.jar"
PLUGIN_URL="https://github.com/SonarQubeCommunity/sonar-rust/releases/download/${PLUGIN_VERSION}/${PLUGIN_JAR}"
PLUGIN_SHA256="2a90db3515e4a168d59d40b13af49d2a7969c57cceb4a0c69423406ea9bd8e75"
PLUGIN_DIR="/opt/sonarqube/extensions/plugins"

usage() {
    cat <<EOF
Usage: sonarqube.sh [-h|--help]

Set up and start SonarQube on port 9000. Steps already done are skipped.

Environment:
  SONARQUBE_DIR   configuration directory (default: /etc/sonarqube)
  SONARQUBE_BIND  address to listen on, used when compose.yaml is first written
                  (default: 0.0.0.0, every interface; 127.0.0.1 for this machine only)
  SONARQUBE_WAIT  seconds to wait for the server before installing the plugin (default: 900)
EOF
}

log() {
    echo "==> $*"
}

die() {
    echo "Error: $*" >&2
    exit 1
}

as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

compose() {
    as_root docker compose --project-directory "$SONARQUBE_DIR" "$@"
}

install_docker() {
    if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
        log "Docker is installed, skipping"
        return
    fi
    log "Installing Docker"
    as_root apt-get update
    as_root apt-get install -y docker.io docker-cli docker-compose curl
    as_root systemctl enable --now docker
}

write_env() {
    if [ -e "$SONARQUBE_DIR/.env" ]; then
        log "$SONARQUBE_DIR/.env exists, skipping"
        return
    fi
    log "Writing $SONARQUBE_DIR/.env with a new database password"
    local password
    password="$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')"
    # Created unreadable to others; the password never appears in a process's arguments.
    printf 'POSTGRES_PASSWORD=%s\n' "$password" |
        as_root sh -c 'umask 077; cat > "$1"' sh "$SONARQUBE_DIR/.env"
}

write_compose() {
    if [ -e "$SONARQUBE_DIR/compose.yaml" ]; then
        log "$SONARQUBE_DIR/compose.yaml exists, skipping"
        return
    fi
    log "Writing $SONARQUBE_DIR/compose.yaml"
    as_root tee "$SONARQUBE_DIR/compose.yaml" >/dev/null <<EOF
name: sonarqube

services:
  sonarqube:
    image: ${SONARQUBE_IMAGE}
    restart: unless-stopped
    depends_on:
      db:
        condition: service_healthy
    environment:
      SONAR_JDBC_URL: jdbc:postgresql://db:5432/sonar
      SONAR_JDBC_USERNAME: sonar
      SONAR_JDBC_PASSWORD: \${POSTGRES_PASSWORD}
    ports:
      - "${SONARQUBE_BIND}:9000:9000"
    ulimits:
      nofile: { soft: 131072, hard: 131072 }
      nproc: 8192
    volumes:
      - sonarqube_data:/opt/sonarqube/data
      - sonarqube_extensions:/opt/sonarqube/extensions
      - sonarqube_logs:/opt/sonarqube/logs

  db:
    image: ${POSTGRES_IMAGE}
    restart: unless-stopped
    environment:
      POSTGRES_USER: sonar
      POSTGRES_PASSWORD: \${POSTGRES_PASSWORD}
      POSTGRES_DB: sonar
    volumes:
      - postgres_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U sonar -d sonar"]
      interval: 10s
      timeout: 5s
      retries: 10

volumes:
  sonarqube_data:
  sonarqube_extensions:
  sonarqube_logs:
  postgres_data:
EOF
}

write_config() {
    as_root mkdir -p "$SONARQUBE_DIR"
    write_env
    write_compose
}

start() {
    log "Starting SonarQube"
    as_root systemctl start docker
    compose up -d
}

# The plugin step restarts the server, which must not interrupt a first-time database setup.
wait_until_up() {
    local address status deadline=$((SECONDS + SONARQUBE_WAIT))
    address="$(compose port sonarqube 9000)"
    address="${address/#0.0.0.0/127.0.0.1}"
    log "Waiting for SonarQube to come up (a first start takes several minutes)"
    while true; do
        status="$(curl -fsS --max-time 10 "http://${address}/api/system/status" 2>/dev/null || true)"
        [[ "$status" == *'"status":"UP"'* ]] && return
        [ "$SECONDS" -lt "$deadline" ] ||
            die "SonarQube didn't come up. See: sudo docker compose --project-directory $SONARQUBE_DIR logs sonarqube"
        sleep 5
    done
}

install_rust_plugin() {
    local installed
    installed="$(compose exec -T sonarqube find "$PLUGIN_DIR" -name 'sonar-rust-plugin-*.jar')" ||
        die "couldn't look for the Rust plugin: is the sonarqube container running?"
    if [ -n "$installed" ]; then
        log "Rust plugin is installed, skipping"
        return
    fi
    wait_until_up
    log "Installing the Rust plugin ${PLUGIN_VERSION}"
    local download
    download="$(mktemp -d)"
    # shellcheck disable=SC2064  # expand now: $download is local
    trap "rm -rf '$download'" EXIT
    curl -fsSL -o "$download/$PLUGIN_JAR" "$PLUGIN_URL"
    echo "$PLUGIN_SHA256  $download/$PLUGIN_JAR" | sha256sum -c --quiet ||
        die "the downloaded plugin doesn't match its checksum"
    chmod 644 "$download/$PLUGIN_JAR"  # the server runs as another user
    compose cp "$download/$PLUGIN_JAR" "sonarqube:$PLUGIN_DIR/"
    compose restart sonarqube
}

main() {
    case "${1:-}" in
        -h | --help) usage; return ;;
        "") ;;
        *) usage >&2; exit 2 ;;
    esac
    install_docker
    write_config
    start
    install_rust_plugin
    log "SonarQube is starting on port 9000. On a new server, log in as admin/admin and change the password now."
}

main "$@"
