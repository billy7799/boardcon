#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C.UTF-8

device=wlan0
usage() {
    printf '사용법: %s [--list | --yes]\n' "$0"
    printf '저장된 wlan0 Wi-Fi 프로필을 삭제합니다. --list는 삭제 대상만 표시합니다.\n'
}
if (( $# > 1 )); then usage >&2; exit 2; fi
case "${1:-}" in
    -h|--help) usage; exit ;;
    ''|--list|--yes) ;;
    *) usage >&2; exit 2 ;;
esac

if [[ $(nmcli -g GENERAL.TYPE device show "$device") != wifi ]]; then
    printf '%s Wi-Fi 장치를 찾을 수 없습니다.\n' "$device" >&2
    exit 1
fi
profiles=$(nmcli -t -f UUID,TYPE connection show)
targets=()
while IFS=: read -r uuid type; do
    [[ "$type" == 802-11-wireless || "$type" == wifi ]] || continue
    bound=$(nmcli -g connection.interface-name connection show uuid "$uuid")
    if [[ -z "$bound" || "$bound" == "$device" || "$bound" == '--' ]]; then
        targets+=("$uuid")
        name=$(nmcli --escape no -g connection.id connection show uuid "$uuid")
        printf '  %s  %s\n' "$uuid" "$name"
    fi
done <<< "$profiles"
printf '삭제 대상 Wi-Fi 프로필: %d개\n' "${#targets[@]}"
if [[ "${1:-}" == --list ]]; then exit; fi
if (( ${#targets[@]} == 0 )); then exit; fi
if (( EUID != 0 )); then
    printf '권한이 필요합니다. sudo bash %s\n' "$0" >&2
    exit 1
fi
if [[ "${1:-}" != --yes ]]; then
    printf 'wlan0 연결이 끊깁니다. 유선 또는 로컬 콘솔에서 실행하세요.\n'
    read -r -p '계속하려면 YES를 입력하세요: ' answer
    if [[ "$answer" != YES ]]; then
        printf '취소했습니다.\n'
        exit 0
    fi
fi

state=$(nmcli -g GENERAL.STATE device show "$device")
state=${state%% *}
if [[ "$state" =~ ^[0-9]+$ ]] && (( state >= 40 && state <= 100 )); then
    nmcli --wait 15 device disconnect "$device"
fi
for uuid in "${targets[@]}"; do
    nmcli --wait 10 connection delete uuid "$uuid"
done
printf 'wlan0 Wi-Fi 프로필 %d개를 삭제했습니다.\n' "${#targets[@]}"

