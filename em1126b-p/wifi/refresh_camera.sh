#!/usr/bin/env bash
set -eu
camera_user=linaro
camera_uid=$(id -u "$camera_user")
run_dir="/run/user/$camera_uid"
manager() {
    runuser -u "$camera_user" -- env XDG_RUNTIME_DIR="$run_dir" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=$run_dir/bus" systemctl --user "$@"
}
if [[ -S "$run_dir/bus" ]]; then
    manager try-restart em1126b-camera-rtsp.service
    manager try-restart em1126b-camera-recording.service || true
fi
