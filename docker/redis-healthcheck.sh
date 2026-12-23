#!/bin/sh
set -eu

SHARED_DIR="${SCAMSCREENER_SHARED_DIR:-/scamscreener-shared}"
RUNTIME_DIR="${SCAMSCREENER_REDIS_RUNTIME_DIR:-${SHARED_DIR}/runtime/redis}"
PASSWORD_FILE="${SCAMSCREENER_REDIS_PASSWORD_FILE:-${RUNTIME_DIR}/password}"

if [ ! -s "${PASSWORD_FILE}" ]; then
    echo "Redis password file not ready: ${PASSWORD_FILE}" >&2
    exit 1
fi

# redis-cli also exits with 0 when Redis answers with an error, for example after a wrong password.
REDISCLI_AUTH="$(cat "${PASSWORD_FILE}")"
export REDISCLI_AUTH
reply="$(redis-cli ping 2>&1)" || true
if [ "${reply}" != "PONG" ]; then
    echo "Redis did not answer the ping: ${reply}" >&2
    exit 1
fi
