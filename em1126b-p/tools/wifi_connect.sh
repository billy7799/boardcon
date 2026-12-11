#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C.UTF-8

device=wlan0
usage() {
    printf '사용법: sudo bash %s ["SSID" [--hidden]]\n' "$0"
    printf 'SSID를 생략하면 입력을 받습니다. 비밀번호는 NetworkManager가 묻습니다.\n'
}
if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then usage; exit; fi
if (( $# > 2 )) || [[ -n "${2:-}" && "${2:-}" != --hidden ]]; then usage >&2; exit 2; fi
if (( EUID != 0 )); then usage >&2; exit 1; fi
if [[ $(nmcli -g GENERAL.TYPE device show "$device") != wifi ]]; then
    printf '%s Wi-Fi 장치를 찾을 수 없습니다.\n' "$device" >&2
    exit 1
fi

ssid=${1:-}
if [[ -z "$ssid" ]]; then read -r -p '접속할 AP 이름(SSID): ' ssid; fi
if [[ -z "$ssid" || "$ssid" == -* ]]; then
    printf 'SSID를 확인하세요.\n' >&2
    exit 2
fi
opts=()
if [[ "${2:-}" == --hidden ]]; then opts+=(hidden yes); fi

nmcli radio wifi on
nmcli --ask --wait 50 device wifi connect "$ssid" ifname "$device" "${opts[@]}"
for attempt in {1..12}; do
    addresses=$(ip -4 -o address show dev "$device" scope global)
    if [[ -n "$addresses" ]]; then
        printf 'wlan0 IPv4 주소:\n'
        ip -4 -br address show dev "$device"
        exit 0
    fi
    sleep 1
done
printf 'Wi-Fi 연결은 완료됐지만 wlan0의 IPv4 주소가 아직 없습니다. DHCP를 확인하세요.\n' >&2
exit 1

