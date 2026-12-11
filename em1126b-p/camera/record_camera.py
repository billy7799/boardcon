#!/usr/bin/env python3
import argparse
from datetime import datetime
from pathlib import Path
import shutil
import signal
import sys
from zoneinfo import ZoneInfo

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from camera_net import camera_address
from record_audio import AudioSidecars
from recording_control import DISK_RESERVE, OUTPUT, SETTINGS_FILE, effective, preferences, storage_problem
from standalone_audio import StandaloneAudio

CHUNK_BYTES = 100_000_000
TIMEZONE = ZoneInfo("Asia/Seoul")


class CameraRecorder:
    def __init__(self, folder, chunk_bytes, record_audio=True):
        self.folder = folder
        self.stopping = False
        self.exit_code = 0
        self.current_day = None
        self.split_requested = False
        self.loop = GLib.MainLoop()
        self.pipeline = Gst.parse_launch(
            "rtspsrc name=source protocols=tcp latency=180 tcp-timeout=12000000 "
            "! application/x-rtp,media=video,encoding-name=H264 "
            "! rtph264depay ! h264parse "
            "! splitmuxsink name=files async-finalize=true muxer-factory=mp4mux "
            f"max-size-bytes={chunk_bytes} mux-overhead=0.005 max-size-time=0"
        )
        clock = Gst.SystemClock.obtain()
        self.pipeline.use_clock(clock)
        self.audio = AudioSidecars(clock) if record_audio else None
        source = self.pipeline.get_by_name("source")
        source.set_property("location", f"rtsp://{camera_address()}:8554/camera")
        source.set_property("user-id", "viewer")
        password = Path(__file__).with_name("viewer-password").read_text().strip()
        if not password:
            raise ValueError("RTSP viewer password is empty")
        source.set_property("user-pw", password)
        self.files = self.pipeline.get_by_name("files")
        self.files.connect("format-location", self.fragment_path)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.handle_message)

    def fragment_path(self, _element, index):
        now = datetime.now(TIMEZONE)
        self.current_day = now.date()
        self.split_requested = False
        folder = self.folder / self.current_day.isoformat()
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            print(f"Unable to create recording directory: {error}", file=sys.stderr, flush=True)
            self.exit_code = 1
            GLib.idle_add(self.stop)
            return "/dev/full"
        return str(folder / f"{now:%H%M%S.%f}_{index:05d}.mp4.part")

    def handle_message(self, _bus, message):
        if message.type == Gst.MessageType.EOS:
            if not self.stopping:
                print("RTSP stream ended; recording will reconnect.", flush=True)
                self.exit_code = 1
            self.loop.quit()
        elif message.type == Gst.MessageType.ERROR:
            error, _ = message.parse_error()
            print(f"Recording error: {error.message}", file=sys.stderr, flush=True)
            self.exit_code = 1
            self.loop.quit()
        elif message.type == Gst.MessageType.ELEMENT:
            info = message.get_structure()
            if info is None:
                return
            event = info.get_name()
            if event not in ("splitmuxsink-fragment-opened", "splitmuxsink-fragment-closed"):
                return
            part = Path(info.get_string("location"))
            position = info.get_value("running-time")
            timestamp = (None if position == Gst.CLOCK_TIME_NONE
                         else self.pipeline.get_base_time() + position)
            if event == "splitmuxsink-fragment-opened":
                if self.audio is not None and timestamp is not None:
                    self.audio.opened_fragment(part, timestamp)
                return
            try:
                finished = part.with_suffix("")
                part.rename(finished)
                print(f"Saved {finished} ({finished.stat().st_size:,} bytes)", flush=True)
                if self.audio is not None:
                    if timestamp is not None:
                        self.audio.closed_fragment(part, finished, timestamp)
                    else:
                        self.audio.opened.pop(part, None)
            except OSError as error:
                print(f"Unable to finalize recording: {error}", file=sys.stderr, flush=True)
                self.exit_code = 1
                self.stop()

    def check_storage_and_date(self):
        if self.stopping:
            return GLib.SOURCE_REMOVE
        if shutil.disk_usage(self.folder).free < DISK_RESERVE:
            print("Recording paused: less than 256 MiB of free storage.", file=sys.stderr, flush=True)
            self.exit_code = 1
            return self.stop()
        today = datetime.now(TIMEZONE).date()
        if self.current_day is not None and self.current_day != today and not self.split_requested:
            self.split_requested = True
            self.files.emit("split-now")
        return GLib.SOURCE_CONTINUE

    def stop(self):
        if not self.stopping:
            self.stopping = True
            self.pipeline.send_event(Gst.Event.new_eos())
            GLib.timeout_add_seconds(8, self.stop_timeout)
        return GLib.SOURCE_REMOVE

    def stop_timeout(self):
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def run(self):
        if self.check_storage_and_date() == GLib.SOURCE_REMOVE:
            return self.exit_code
        GLib.timeout_add_seconds(1, self.check_storage_and_date)
        for signum in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self.stop)
        try:
            if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                return 1
            if self.audio is not None:
                self.audio.start()
                GLib.timeout_add(40, self.audio.drain)
            self.loop.run()
            if self.audio is not None:
                self.audio.drain(finish=True)
            return self.exit_code
        finally:
            if self.audio is not None:
                self.audio.close_pipeline()
            self.pipeline.set_state(Gst.State.NULL)


def main():
    parser = argparse.ArgumentParser(description="Record camera RTSP to date-based MP4 files.")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--chunk-bytes", type=int, default=CHUNK_BYTES)
    parser.add_argument("--managed", action="store_true")
    args = parser.parse_args()
    video, audio = True, True
    if args.managed:
        video, audio = effective(preferences(Path(__file__).with_name(SETTINGS_FILE)))
        if not (video or audio):
            return 0
        problem = storage_problem()
        if problem:
            print(f"Recording unavailable: {problem}", file=sys.stderr, flush=True)
            return 1
    if args.chunk_bytes <= 0:
        parser.error("--chunk-bytes must be greater than zero")
    if not args.output.is_dir():
        parser.error(f"Recording directory does not exist: {args.output}")
    Gst.init(None)
    folder = args.output.resolve()
    if video:
        print(f"Video recording started (voice sidecar {'on' if audio else 'off'})", flush=True)
        return CameraRecorder(folder, args.chunk_bytes, record_audio=audio).run()
    print("Standalone PDM voice recording started", flush=True)
    return StandaloneAudio(folder).run()


if __name__ == "__main__":
    sys.exit(main())
