#!/usr/bin/env bash
set -euo pipefail

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
camera_user=linaro
camera_device=/dev/v4l/by-id/usb-XCG_250718_XH_HDR_CAMERA-A_01.00.00-video-index0
wifi_dir=/opt/em1126b-wifi-setup
wifi_config=/etc/em1126b-wifi-setup

check_package() {
    (cd "$src/models" && sha256sum --check SHA256SUMS)
    bash -n "$src/wifi/refresh_camera.sh"
    python3 - "$src" <<'PY'
from pathlib import Path
import sys

root = Path(sys.argv[1])
for directory in ('camera', 'wifi', 'tools'):
    for path in (root / directory).rglob('*.py'):
        compile(path.read_bytes(), str(path), 'exec')
print('Python source syntax OK')
PY
}

case "${1:-}" in
    --check) check_package; exit ;;
    '') ;;
    *) printf 'Usage: %s [--check]\n' "$0" >&2; exit 2 ;;
esac
if (( EUID != 0 )); then
    printf 'Run sudo bash %s on the EM1126B-P.\n' "$0" >&2
    exit 1
fi
check_package
if [[ $(uname -m) != aarch64 || ! -c /dev/rknpu || ! -r /usr/lib/librknnrt.so ]]; then
    printf 'The EM1126B-P aarch64 BSP, /dev/rknpu and /usr/lib/librknnrt.so are required.\n' >&2
    exit 1
fi
if [[ ! -c "$camera_device" ]]; then
    printf 'Connect the camera expected by camera/server.py: %s\n' "$camera_device" >&2
    exit 1
fi
if ! mountpoint -q /userdata; then
    printf '/userdata must be mounted for recording.\n' >&2
    exit 1
fi

home_dir=$(getent passwd "$camera_user" | cut -d: -f6)
if [[ "$home_dir" != /home/linaro ]]; then
    printf 'This deployment requires the BSP account linaro at /home/linaro.\n' >&2
    exit 1
fi
camera_group=$(id -gn "$camera_user")
runtime_dir="/run/user/$(id -u "$camera_user")"
app="$home_dir/em1126b_rtsp"
unit_dir="$home_dir/.config/systemd/user"
lib_dir="$app/dependencies/usr/lib/aarch64-linux-gnu"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

as_camera() {
    runuser -u "$camera_user" -- "$@"
}

user_systemctl() {
    as_camera env XDG_RUNTIME_DIR="$runtime_dir" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime_dir/bus" systemctl --user "$@"
}

packages=(alsa-utils bluez ca-certificates gstreamer1.0-tools iproute2 network-manager
          openssl python3-cairo python3-cryptography python3-dbus python3-gi python3-venv v4l-utils)
missing=()
for package in "${packages[@]}"; do
    if [[ $(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true) != installed ]]; then
        missing+=("$package")
    fi
done
if (( ${#missing[@]} )); then
    apt-get update
    apt-get install -y "${missing[@]}"
fi
for plugin in mppjpegdec mpph264enc h264parse rtph264pay rtph264depay \
              rtspsrc splitmuxsink mp4mux alsasrc webrtcdsp appsink; do
    if ! gst-inspect-1.0 "$plugin" >/dev/null 2>&1; then
        printf 'Missing GStreamer element %s. Install the matching BSP/plugin package.\n' "$plugin" >&2
        exit 1
    fi
done

install -d -m 0755 -o "$camera_user" -g "$camera_group" "$app" "$app/ai" "$unit_dir"
install -d -m 0700 -o "$camera_user" -g "$camera_group" /userdata/camera_recordings

# Keep RTSP dependency extraction isolated from the vendor GStreamer libraries.
if ! /usr/bin/python3 -c 'import gi; gi.require_version("GstRtspServer","1.0"); from gi.repository import GstRtspServer' 2>/dev/null &&
   [[ ! -r "$lib_dir/girepository-1.0/GstRtspServer-1.0.typelib" || ! -r "$lib_dir/libgstrtspserver-1.0.so.0" ]]; then
    install -d -m 0755 "$app/dependencies"
    (
        cd "$tmp"
        apt-get download gir1.2-gst-rtsp-server-1.0 libgstrtspserver-1.0-0
        for package in ./*.deb; do dpkg-deb -x "$package" "$app/dependencies"; done
    )
fi
if ! as_camera env PYTHONPATH="$app/ai/vendor" /usr/bin/python3 -c \
    'import cv2, numpy; assert hasattr(cv2.dnn, "NMSBoxesBatched")' 2>/dev/null; then
    /usr/bin/python3 -m venv "$tmp/wheels-env"
    "$tmp/wheels-env/bin/pip" install --only-binary=:all: --no-deps \
        --target "$tmp/vendor" -r "$src/requirements-board.txt"
    install -d -m 0755 -o "$camera_user" -g "$camera_group" "$app/ai/vendor"
    cp -a "$tmp/vendor/." "$app/ai/vendor/"
fi
as_camera env LD_LIBRARY_PATH="$lib_dir" GI_TYPELIB_PATH="$lib_dir/girepository-1.0" \
    PYTHONPATH="$app/ai/vendor" /usr/bin/python3 - <<'PY'
import cairo, cv2, gi, numpy
for library in ('Gst', 'GstVideo', 'GstAudio', 'GstRtsp', 'GstRtspServer'):
    gi.require_version(library, '1.0')
from gi.repository import Gst, GstAudio, GstRtsp, GstRtspServer, GstVideo
assert hasattr(cv2.dnn, 'NMSBoxesBatched')
PY

for file in "$src"/camera/*.py "$src"/camera/settings.{css,html,js}; do
    install -m 0644 -o "$camera_user" -g "$camera_group" "$file" "$app/"
done
install -m 0644 -o "$camera_user" -g "$camera_group" \
    "$src/camera/ai/rknn_backend.py" "$src/models/yolov5n-rv1126b-int8.rknn" "$app/ai/"
for unit in em1126b-camera-rtsp em1126b-camera-recording; do
    install -m 0644 -o "$camera_user" -g "$camera_group" "$src/systemd/$unit.service" "$unit_dir/"
done

create_camera_state() {
    as_camera /usr/bin/python3 - "$app" <<'PY'
from pathlib import Path
import os
import secrets
import sys

app = Path(sys.argv[1])
for name, value in (('viewer-password', secrets.token_urlsafe(24)),
                    ('settings-password', secrets.token_urlsafe(24)),
                    ('ai-enabled', '1')):
    path = app / name
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as handle:
            handle.write(value + '\n')
    if name.endswith('-password'):
        path.chmod(0o600)
PY
}
create_camera_state
if [[ ! -f "$app/settings-key.pem" && ! -f "$app/settings-cert.pem" ]]; then
    (
        umask 077
        as_camera openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
            -nodes -sha256 -days 1825 -subj '/CN=EM1126B-P Camera Local CA' \
            -addext 'basicConstraints=critical,CA:TRUE' \
            -addext 'keyUsage=critical,digitalSignature,keyCertSign,cRLSign' \
            -addext 'subjectAltName=IP:192.168.0.107' \
            -keyout "$app/settings-key.pem" -out "$app/settings-cert.pem"
    )
elif [[ ! -s "$app/settings-key.pem" || ! -s "$app/settings-cert.pem" ]]; then
    printf 'Existing TLS credentials are incomplete under %s. Restore the missing file.\n' "$app" >&2
    exit 1
fi

install -d -m 0755 "$wifi_dir"
install -d -m 0700 "$wifi_config"
install -m 0644 "$src"/wifi/*.py "$wifi_dir/"
install -m 0755 "$src/wifi/refresh_camera.sh" "$wifi_dir/"
install -m 0644 "$src/systemd/em1126b-wifi-setup.service" /etc/systemd/system/
if [[ ! -e "$wifi_config/setup-code" ]]; then
    (umask 077; /usr/bin/python3 -c 'import secrets; print(secrets.token_hex(8))' > "$wifi_config/setup-code")
fi
chown root:root "$wifi_config/setup-code"
chmod 0600 "$wifi_config/setup-code"

install -m 0644 "$src/udev/99-em1126b-rknpu.rules" /etc/udev/rules.d/
if ! id -nG "$camera_user" | tr ' ' '\n' | grep -qx video; then
    usermod -aG video "$camera_user"
    printf 'Reboot once after installation so the user service manager inherits video group membership.\n'
fi
udevadm control --reload-rules
udevadm trigger --action=add --subsystem-match=misc --sysname-match=rknpu
udevadm settle --timeout=10

loginctl enable-linger "$camera_user"
systemctl start "user@$(id -u "$camera_user").service"
user_systemctl daemon-reload
user_systemctl enable em1126b-camera-rtsp.service em1126b-camera-recording.service
systemctl daemon-reload
systemctl enable --now em1126b-wifi-setup.service
systemctl restart em1126b-wifi-setup.service
user_systemctl --no-block restart em1126b-camera-rtsp.service
printf 'Installed. Board credentials remain in %s and %s.\n' "$app" "$wifi_config"
printf 'Camera starts automatically when the board has a LAN IPv4 address.\n'
