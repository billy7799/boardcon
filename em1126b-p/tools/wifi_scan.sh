#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C.UTF-8

device=wlan0
if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
    printf '사용법: sudo bash %s\n' "$0"
    exit 0
fi
if (( $# )); then
    printf '사용법: sudo bash %s\n' "$0" >&2
    exit 2
fi
if [[ $(nmcli -g GENERAL.TYPE device show "$device") != wifi ]]; then
    printf '%s Wi-Fi 장치를 찾을 수 없습니다.\n' "$device" >&2
    exit 1
fi
if [[ $(nmcli radio wifi) != enabled ]]; then
    printf 'Wi-Fi가 꺼져 있습니다. sudo nmcli radio wifi on 후 다시 실행하세요.\n' >&2
    exit 1
fi

nmcli --colors no --wait 20 -f IN-USE,SSID,BSSID,CHAN,FREQ,SIGNAL,SECURITY \
    device wifi list ifname "$device" --rescan yes

