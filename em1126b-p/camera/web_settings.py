import base64
import hmac
import json
import os
import ssl
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from threading import Lock, Thread

from camera_net import web_certificate
from recording_control import RecordingControl

WEB_PORT = 8443
SETTINGS_USER = "camera-admin"
LIMITS = {
    "brightness": (-64, 64),
    "gamma": (100, 300),
    "saturation": (0, 200),
    "mic_gain": (0, 127),
}
DEFAULTS = {"brightness": 0, "gamma": 165, "saturation": 170, "mic_gain": 116}
PDM_CARD = "rockchippdmmica"
PDM_GAIN_CONTROL = "name=PDM0 Gain Volume 0"
HARDWARE_CONTROLS = ("brightness", "gamma")


class CameraSettings:
    def __init__(self, device, directory):
        self.device = device
        self.path = directory / "picture-settings.json"
        self.lock = Lock()
        self.values = DEFAULTS.copy()
        if self.path.exists():
            saved = json.loads(self.path.read_text())
            self.validate(saved)
            self.values.update(saved)
        self.chroma_lut = self.make_lut(self.values["saturation"])
        self.apply_hardware({name: self.values[name] for name in HARDWARE_CONTROLS})
        try:
            self.apply_pdm_gain(self.values["mic_gain"])
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Unable to initialize PDM microphone gain: {error}", file=sys.stderr, flush=True)

    @staticmethod
    def make_lut(saturation):
        if saturation == 100:
            return None
        gain = saturation / 100
        return bytes(max(16, min(240, round(128 + (value - 128) * gain))) for value in range(256))

    @staticmethod
    def validate(changes):
        if not isinstance(changes, dict) or not changes:
            raise ValueError("Expected at least one picture setting")
        for name, value in changes.items():
            limits = LIMITS.get(name)
            if limits is None or type(value) is not int or not limits[0] <= value <= limits[1]:
                raise ValueError("Invalid picture setting or value")

    @staticmethod
    def apply_pdm_gain(gain):
        subprocess.run(
            ["amixer", "-c", PDM_CARD, "cset", PDM_GAIN_CONTROL, str(gain)],
            check=True,
            timeout=3,
            capture_output=True,
        )

    def apply_hardware(self, values):
        controls = [f"{name}={values[name]}" for name in HARDWARE_CONTROLS if name in values]
        if controls:
            subprocess.run(
                ["v4l2-ctl", "-d", self.device, "--set-ctrl=" + ",".join(controls)],
                check=True,
                timeout=3,
                capture_output=True,
            )

        if "mic_gain" in values:
            self.apply_pdm_gain(values["mic_gain"])

    def snapshot(self):
        with self.lock:
            return {"values": self.values.copy(), "defaults": DEFAULTS, "limits": LIMITS}

    def update(self, changes):
        self.validate(changes)
        with self.lock:
            changes = {name: value for name, value in changes.items() if self.values[name] != value}
            if changes:
                candidate = self.values | changes
                pending = self.path.with_suffix(".tmp")
                try:
                    self.apply_hardware(changes)
                    pending.write_text(json.dumps(candidate) + "\n")
                    os.replace(pending, self.path)
                except (OSError, subprocess.SubprocessError):
                    try:
                        self.apply_hardware({name: self.values[name] for name in changes})
                    finally:
                        pending.unlink(missing_ok=True)
                    raise
                self.chroma_lut = self.make_lut(candidate["saturation"])
                self.values = candidate
            return self.values.copy()


class SettingsHTTPS(ThreadingHTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address


class SettingsHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def respond(self, status, body, content_type="application/json", challenge=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="EM1126B-P Camera Settings"')
        self.end_headers()
        self.wfile.write(body)

    def json_response(self, status, data, **options):
        self.respond(status, json.dumps(data).encode(), **options)

    def authorized(self):
        if self.headers.get("Host") != self.server.authority:
            self.json_response(400, {"error": "Invalid host"})
            return False
        scheme, _, credentials = self.headers.get("Authorization", "").partition(" ")
        if (scheme.lower() == "basic" and credentials.isascii()
                and hmac.compare_digest(credentials, self.server.credentials)):
            return True
        self.json_response(401, {"error": "Authentication required"}, challenge=True)
        return False

    def stream_response(self, enabled=None):
        try:
            with self.server.stream_lock:
                if enabled is False:
                    self.server.recording.set_stream(False, wait=True)
                state = self.server.stream_control(enabled)
                if enabled is True:
                    self.server.recording.set_stream(state["enabled"])
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"RTSP control failed: {error}", file=sys.stderr, flush=True)
            self.json_response(503, {"error": "RTSP control unavailable"})
        else:
            self.json_response(200, state)

    def recording_response(self, changes=None):
        try:
            control = self.server.recording
            state = control.get() if changes is None else control.change(changes)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Recording control failed: {error}", file=sys.stderr, flush=True)
            self.json_response(503, {"error": "Recording control unavailable"})
        else:
            self.json_response(200, state)

    def do_GET(self):
        if not self.authorized():
            return
        path = urlsplit(self.path).path
        if path == "/api/stream":
            self.stream_response()
        elif path == "/api/ai":
            self.json_response(200, self.server.ai_control())
        elif path == "/api/recording":
            self.recording_response()
        elif path == "/api/settings":
            self.json_response(200, self.server.settings.snapshot())
        elif path in self.server.assets:
            body, content_type = self.server.assets[path]
            self.respond(200, body, content_type)
        else:
            self.json_response(404, {"error": "Page not found"})

    def do_POST(self):
        if not self.authorized():
            return
        path = urlsplit(self.path).path
        if path not in ("/api/settings", "/api/stream", "/api/ai", "/api/recording"):
            self.json_response(404, {"error": "Page not found"})
            return
        if (self.headers.get("Origin") != self.server.origin
                or self.headers.get("X-Camera-Settings") != "1"
                or self.headers.get_content_type() != "application/json"):
            self.json_response(403, {"error": "Request origin rejected"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 256:
                raise ValueError("Invalid request length")
            request = json.loads(self.rfile.read(length))
            if path == "/api/recording":
                if (not isinstance(request, dict) or len(request) != 1
                        or not request.keys() <= {"video", "audio"}
                        or any(type(value) is not bool for value in request.values())):
                    self.json_response(400, {"error": "Expected one boolean video or audio selection"})
                    return
                self.recording_response(request)
            elif path in ("/api/stream", "/api/ai"):
                if not isinstance(request, dict) or set(request) != {"enabled"} or type(request["enabled"]) is not bool:
                    self.json_response(400, {"error": "Expected a boolean enabled value"})
                    return
                if path == "/api/ai":
                    self.json_response(200, self.server.ai_control(request["enabled"]))
                else:
                    self.stream_response(request["enabled"])
            else:
                self.json_response(200, {"values": self.server.settings.update(request)})
        except (ValueError, UnicodeError):
            self.json_response(400, {"error": "Invalid picture setting or value"})
        except (OSError, subprocess.SubprocessError):
            self.log_error("Unable to apply camera settings")
            self.json_response(503, {"error": "Unable to apply camera settings"})


def start_web(address, directory: Path, settings, stream_control, ai_control, stream_available):
    password = (directory / "settings-password").read_text().strip()
    if not password:
        raise ValueError("Settings password file is empty")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    certificate, key = web_certificate(directory, address)
    context.load_cert_chain(certificate, key)
    assets = {
        "/": ("settings.html", "text/html; charset=utf-8"),
        "/settings.css": ("settings.css", "text/css; charset=utf-8"),
        "/settings.js": ("settings.js", "text/javascript; charset=utf-8"),
    }
    assets = {route: ((directory / name).read_bytes(), mime) for route, (name, mime) in assets.items()}
    assets["/index.html"] = assets["/"]
    server = SettingsHTTPS((address, WEB_PORT), SettingsHandler)
    server.authority = f"{address}:{WEB_PORT}"
    server.origin = f"https://{server.authority}"
    server.settings = settings
    server.stream_control = stream_control
    server.ai_control = ai_control
    server.recording = RecordingControl(directory)
    server.stream_lock = Lock()
    server.recording.set_stream(stream_available)
    server.recording.start_configured()
    server.credentials = base64.b64encode(f"{SETTINGS_USER}:{password}".encode()).decode()
    server.assets = assets
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    Thread(target=server.serve_forever, name="camera-settings", daemon=True).start()
    return server
