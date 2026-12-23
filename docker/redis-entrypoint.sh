#!/bin/sh
set -eu

SHARED_DIR="${SCAMSCREENER_SHARED_DIR:-/scamscreener-shared}"
RUNTIME_DIR="${SCAMSCREENER_REDIS_RUNTIME_DIR:-${SHARED_DIR}/runtime/redis}"
PASSWORD_FILE="${SCAMSCREENER_REDIS_PASSWORD_FILE:-${RUNTIME_DIR}/password}"
MAXMEMORY="${SCAMSCREENER_REDIS_MAXMEMORY:-128mb}"
MAXMEMORY_POLICY="${SCAMSCREENER_REDIS_MAXMEMORY_POLICY:-allkeys-lru}"

require_command() {
    command_name="$1"
    if ! command -v "${command_name}" >/dev/null 2>&1; then
        echo "Missing required command in Redis container: ${command_name}" >&2
        exit 1
    fi
}

generate_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
        return
    fi
    if command -v od >/dev/null 2>&1; then
        od -An -N32 -tx1 /dev/urandom | tr -d ' \n'
        return
    fi
    echo "Missing required command in Redis container: expected openssl or od for secret generation." >&2
    exit 1
}

ensure_secret_file() {
    file_path="$1"
    env_value="${2:-}"
    mode="${3:-600}"

    if [ -n "${env_value}" ]; then
        printf '%s' "${env_value}" > "${file_path}"
        chmod "${mode}" "${file_path}"
        printf '%s' "${env_value}"
        return
    fi

    if [ -s "${file_path}" ]; then
        chmod "${mode}" "${file_path}" 2>/dev/null || true
        cat "${file_path}"
        return
    fi

    value="$(generate_secret)"
    printf '%s' "${value}" > "${file_path}"
    chmod "${mode}" "${file_path}"
    printf '%s' "${value}"
}

quote_config_value() {
    printf '"%s"' "$(printf '%s' "$1" | sed 's/[\\"]/\\&/g')"
}

# This script runs as root and may be the first one to create the shared runtime
# directory. The app user has to be able to write there too: it keeps its secret key in it.
share_runtime_directory() {
    [ -d "${SHARED_DIR}/runtime" ] || return 0
    chown "$(stat -c '%u:%g' "${SHARED_DIR}")" "${SHARED_DIR}/runtime"
}

main() {
    require_command redis-server
    require_command setpriv

    mkdir -p "${RUNTIME_DIR}"
    chmod 755 "${RUNTIME_DIR}" 2>/dev/null || true
    share_runtime_directory
    umask 077

    redis_password="$(ensure_secret_file "${PASSWORD_FILE}" "${SCAMSCREENER_REDIS_PASSWORD:-}" 644)"

    # The password goes in through stdin ("-"), so it shows up neither in the
    # process list nor in the environment. Root is only needed up to here.
    unset SCAMSCREENER_REDIS_PASSWORD
    exec setpriv --reuid=redis --regid=redis --clear-groups --no-new-privs \
        --inh-caps=-all --ambient-caps=-all --bounding-set=-all \
        redis-server - \
        --bind 0.0.0.0 \
        --protected-mode yes \
        --appendonly no \
        --save "" \
        --maxmemory "${MAXMEMORY}" \
        --maxmemory-policy "${MAXMEMORY_POLICY}" <<EOF
requirepass $(quote_config_value "${redis_password}")
EOF
}

main "$@"
