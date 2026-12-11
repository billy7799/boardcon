from collections import deque
import sys
import wave

import gi

gi.require_version("GstAudio", "1.0")
from gi.repository import GLib, Gst, GstAudio

RATE = 16_000
WIDTH = 2
HISTORY = 5 * Gst.SECOND
VOICE_FRAMES = RATE * 3 // 10
MIC_INPUT = (
    "alsasrc device=hw:CARD=rockchippdmmica,DEV=0 provide-clock=false "
    "! audio/x-raw,format=S16LE,rate=16000,channels=2"
)
AUDIO_CHAIN = (
    " ! audioconvert ! audioresample ! audio/x-raw,format=S16LE,rate=16000,channels=1 "
    "! webrtcdsp echo-cancel=false gain-control=false noise-suppression=false high-pass-filter=true "
    "voice-detection=true voice-detection-likelihood=moderate "
    "! appsink name=pcm sync=false max-buffers=150 drop=true"
)


class AudioSidecars:
    def __init__(self, clock):
        self.clock = clock
        self.pipeline = None
        self.sink = None
        self.samples = deque()
        self.opened = {}
        self.pending = {}
        self.latest = 0
        self.voiced = False
        self.retry_at = 0

    def start(self):
        self.retry_at = self.clock.get_time() + 10 * Gst.SECOND
        try:
            self.pipeline = Gst.parse_launch(MIC_INPUT + AUDIO_CHAIN)
            self.pipeline.use_clock(self.clock)
            self.sink = self.pipeline.get_by_name("pcm")
            if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                self.report_error("Unable to start PDM capture")
        except GLib.Error as error:
            self.report_error(error)

    def report_error(self, error):
        print(f"Microphone unavailable: {error}; retrying.", file=sys.stderr, flush=True)
        self.close_pipeline()
        self.retry_at = self.clock.get_time() + 10 * Gst.SECOND

    def close_pipeline(self):
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)
        self.pipeline = self.sink = None
        self.voiced = False

    def opened_fragment(self, part, start):
        self.opened[part] = start

    def closed_fragment(self, part, finished, end):
        start = self.opened.pop(part, None)
        if start is not None and end > start:
            deadline = self.clock.get_time() + Gst.SECOND
            self.pending[finished] = (start, end, deadline)

    def capture_available(self):
        if self.sink is None:
            return
        message = self.pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR)
        if message is not None:
            self.report_error(message.parse_error()[0].message)
            return
        while (sample := self.sink.emit("try-pull-sample", 0)) is not None:
            buf = sample.get_buffer()
            timestamp = sample.get_segment().to_running_time(Gst.Format.TIME, buf.pts)
            if timestamp == Gst.CLOCK_TIME_NONE:
                continue
            if buf.has_flags(Gst.BufferFlags.DISCONT):
                self.voiced = False
            meta = GstAudio.buffer_get_audio_level_meta(buf)
            if meta is not None:
                self.voiced = bool(meta.voice_activity)
            start = self.pipeline.get_base_time() + timestamp
            pcm = buf.extract_dup(0, buf.get_size())
            end = start + (len(pcm) // WIDTH) * Gst.SECOND // RATE
            self.samples.append((start, end, pcm, self.voiced))
            self.latest = max(self.latest, end)

    def drain(self, finish=False):
        now = self.clock.get_time()
        if not finish and self.sink is None and now >= self.retry_at:
            self.start()
        self.capture_available()
        for path, (start, end, deadline) in list(self.pending.items()):
            if finish or self.latest >= end or now >= deadline:
                try:
                    self.write_sidecar(path.with_suffix(".wav"), start, end)
                except (OSError, wave.Error) as error:
                    print(f"Unable to write audio for {path}: {error}", file=sys.stderr, flush=True)
                del self.pending[path]
        oldest = min(
            [now - HISTORY, *self.opened.values(), *(values[0] for values in self.pending.values())]
        )
        while self.samples and self.samples[0][1] <= oldest:
            self.samples.popleft()
        return GLib.SOURCE_CONTINUE

    def write_sidecar(self, path, start, end):
        frames = ((end - start) * RATE + Gst.SECOND // 2) // Gst.SECOND
        slices = []
        written = speech = 0
        for timestamp, stop, data, has_voice in self.samples:
            if stop <= start:
                continue
            if timestamp >= end:
                break
            offset = ((timestamp - start) * RATE + Gst.SECOND // 2) // Gst.SECOND
            begin = max(written, offset)
            limit = min(frames, offset + len(data) // WIDTH)
            if limit > begin:
                slices.append((begin, limit, data[(begin-offset)*WIDTH:(limit-offset)*WIDTH]))
                if has_voice:
                    speech += limit - begin
                written = limit
        if speech < VOICE_FRAMES:
            return

        partial = path.with_suffix(".wav.part")
        try:
            with wave.open(str(partial), "wb") as wav:
                wav.setparams((1, WIDTH, RATE, 0, "NONE", "not compressed"))
                cursor = 0
                for begin, limit, data in slices:
                    self.write_silence(wav, begin - cursor)
                    wav.writeframesraw(data)
                    cursor = limit
                self.write_silence(wav, frames - cursor)
            partial.rename(path)
        finally:
            partial.unlink(missing_ok=True)
        print(f"Saved voice {path} ({speech/RATE:.1f}s detected)", flush=True)

    @staticmethod
    def write_silence(wav, frames):
        seconds, remainder = divmod(frames, RATE)
        for _ in range(seconds):
            wav.writeframesraw(bytes(RATE * WIDTH))
        if remainder:
            wav.writeframesraw(bytes(remainder * WIDTH))
