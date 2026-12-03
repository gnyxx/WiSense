#!/usr/bin/env bash
set -eo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
IDF_ACTIVATE="${WISENSE_IDF_ACTIVATE:-${HOME}/.espressif/tools/activate_idf_v6.1.sh}"
SERIAL_PORT="${1:-}"

if [[ -z "$SERIAL_PORT" ]]; then
  printf 'Usage: bash tools/flash_node.sh /dev/cu.usbserial-PORT\n' >&2
  printf 'List available ports with: ls /dev/cu.*\n' >&2
  exit 2
fi

if [[ "$SERIAL_PORT" != /dev/cu.* || ! -e "$SERIAL_PORT" ]]; then
  printf 'Serial port not found: %s\n' "$SERIAL_PORT" >&2
  printf 'Connect only the board being flashed, then list ports with: ls /dev/cu.*\n' >&2
  exit 2
fi

if [[ ! -f "$IDF_ACTIVATE" ]]; then
  printf 'ESP-IDF 6.1 activation script not found: %s\n' "$IDF_ACTIVATE" >&2
  exit 2
fi

# EIM's generated activation script identifies a sourced file by inspecting
# $0. When sourced directly from this helper, $0 is this script's filename,
# so EIM incorrectly says it was executed. Source it in a bash -c session,
# where $0 is bash, then run idf.py in that same configured shell.
export WISENSE_IDF_ACTIVATE="$IDF_ACTIVATE"
export WISENSE_PROJECT_ROOT="$PROJECT_ROOT"
export WISENSE_SERIAL_PORT="$SERIAL_PORT"
exec /bin/bash -c '
source "$WISENSE_IDF_ACTIVATE"
set -u
export IDF_COMPONENT_MANAGER=0
cd "$WISENSE_PROJECT_ROOT/firmware/wifi_csi_node"
exec idf.py -p "$WISENSE_SERIAL_PORT" flash monitor
'
