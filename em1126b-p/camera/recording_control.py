"""Persist the recording selections and manage the user recording service."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Lock

OUTPUT = Path("/userdata/camera_recordings")
MOUNT = OUTPUT.parent
DISK_RESERVE = 256 * 1024 * 1024
SERVICE = "em1126b-camera-recording.service"
SETTINGS_FILE = "recording-settings.json"


def preferences(path):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"video": False, "audio": False, "stream": True}
    if set(data) != {"video", "audio", "stream"} or any(type(value) is not bool for value in data.values()):
        raise ValueError("Invalid recording settings file")
    return data


def storage_problem():
    if not MOUNT.is_mount() or not OUTPUT.is_dir() or not os.access(OUTPUT, os.W_OK):
        return "storage_unavailable"
    if shutil.disk_usage(OUTPUT).free < DISK_RESERVE:
        return "storage_full"
    return None


def effective(state):
    return state["video"] and state["stream"], state["audio"]


class RecordingControl:
    def __init__(self, directory):
        self.path = directory / SETTINGS_FILE
        self.lock = Lock()

    def write(self, state):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state) + "\n")
        temporary.replace(self.path)

    def change(self, changes, wait=False):
        with self.lock:
            previous = preferences(self.path)
            state = {**previous, **changes}
            if any(changes.get(key) and not previous[key] for key in ("video", "audio")):
                problem = storage_problem()
                if problem:
                    return self.snapshot(previous, problem)
            if state != previous or not self.path.exists():
                self.write(state)
            if effective(state) != effective(previous):
                action = "restart" if any(effective(state)) else "stop"
                try:
                    flags = [] if wait else ["--no-block"]
                    subprocess.run(["systemctl", "--user", *flags, action, SERVICE],
                                   check=True, timeout=18 if wait else 3, capture_output=True)
                except (OSError, subprocess.SubprocessError):
                    self.write(previous)
                    raise
            return self.snapshot(state)

    def set_stream(self, available, wait=False):
        return self.change({"stream": available}, wait=wait)

    def start_configured(self):
        with self.lock:
            if any(effective(preferences(self.path))) and not storage_problem():
                subprocess.run(["systemctl", "--user", "--no-block", "start", SERVICE],
                               check=True, timeout=3, capture_output=True)

    def get(self):
        with self.lock:
            return self.snapshot(preferences(self.path))

    @staticmethod
    def snapshot(state, rejected=None):
        process = subprocess.run(["systemctl", "--user", "show", "--property=ActiveState",
                                  "--value", SERVICE], check=True, timeout=3,
                                 text=True, capture_output=True)
        status = process.stdout.strip()
        problem = storage_problem()
        def channel(name, available):
            if not state[name]:
                return "off"
            if problem:
                return problem
            if not available:
                return "stream_off"
            return {"active": "active", "failed": "failed"}.get(status, "starting")

        return {
            "video": {"enabled": state["video"], "status": channel("video", state["stream"])},
            "audio": {"enabled": state["audio"], "status": channel("audio", True)},
            "rejected": rejected,
        }

