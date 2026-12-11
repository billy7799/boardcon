"""Run the existing voice-triggered PDM recorder without an RTSP session."""
from datetime import datetime
import shutil
import signal
from zoneinfo import ZoneInfo

from gi.repository import GLib, Gst

from record_audio import AudioSidecars
from recording_control import DISK_RESERVE

TIMEZONE = ZoneInfo("Asia/Seoul")
AUDIO_SEGMENT = 180 * Gst.SECOND


class StandaloneAudio:
    def __init__(self, folder):
        self.folder = folder
        self.clock = Gst.SystemClock.obtain()
        self.audio = AudioSidecars(self.clock)
        self.loop = GLib.MainLoop()
        self.segment = None
        self.exit_code = 0

    def open_segment(self, timestamp, now):
        directory = self.folder / now.date().isoformat()
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / f"{now:%H%M%S.%f}_audio.wav"
        self.audio.opened_fragment(path, timestamp)
        self.segment = path, timestamp, now.date()

    def close_segment(self, timestamp):
        if self.segment is not None:
            path, _, _ = self.segment
            self.audio.closed_fragment(path, path, timestamp)
            self.segment = None

    def check(self):
        try:
            if shutil.disk_usage(self.folder).free < DISK_RESERVE:
                raise OSError("less than 256 MiB of free storage")
            timestamp = self.clock.get_time()
            now = datetime.now(TIMEZONE)
            if self.segment is not None:
                _, start, date = self.segment
                if timestamp - start >= AUDIO_SEGMENT or now.date() != date:
                    self.close_segment(timestamp)
            if self.segment is None:
                self.open_segment(timestamp, now)
        except OSError as error:
            print(f"Recording paused: {error}", flush=True)
            self.exit_code = 1
            return self.stop()
        return GLib.SOURCE_CONTINUE

    def stop(self):
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def run(self):
        if self.check() == GLib.SOURCE_REMOVE:
            return self.exit_code
        for signum in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, self.stop)
        GLib.timeout_add_seconds(1, self.check)
        GLib.timeout_add(40, self.audio.drain)
        try:
            self.audio.start()
            self.loop.run()
            self.close_segment(self.clock.get_time())
            self.audio.drain(finish=True)
            return self.exit_code
        finally:
            self.audio.close_pipeline()

