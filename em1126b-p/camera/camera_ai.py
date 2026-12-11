"""Sample RTSP video for RV1126B NPU detection and draw results in NV12."""
import ctypes as c
import os
import sys
from queue import Empty, Full, Queue
from threading import Lock, Thread
from time import monotonic

import cairo
import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo

SIZE = 640
CONTENT_HEIGHT = 360
PADDING = (SIZE - CONTENT_HEIGHT) // 2
SAMPLE_INTERVAL = 0.1
ANCHORS = (
    ((10, 13), (16, 30), (33, 23)),
    ((30, 61), (62, 45), (59, 119)),
    ((116, 90), (156, 198), (373, 326)),
)
CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
)


class Detector:
    def __init__(self, directory, model=None, require_int8=True):
        sys.path.insert(0, str(directory / "vendor"))
        sys.path.insert(0, str(directory))
        import cv2
        import numpy as np
        from rknn_backend import RknnRuntime

        self.cv2 = cv2
        self.np = np
        cv2.setNumThreads(1)
        self.runtime = RknnRuntime(model or directory / "yolov5n-rv1126b-int8.rknn", require_int8)
        api, driver = self.runtime.version
        print(f"Camera AI backend: RV1126B NPU, RKNN Runtime {api}, driver {driver}",
              flush=True)

    def infer(self, frame):
        cv2, np = self.cv2, self.np
        boxes, scores, classes = [], [], []
        with self.runtime.inference(frame) as heads:
            for (out, zero_point, scale), anchors in zip(heads, ANCHORS, strict=True):
                height, width = out.shape[-2:]
                data = out.reshape(3, 85, height, width).transpose(0, 2, 3, 1)
                index, y, x = np.where(data[..., 4] >= 0.30 / scale + zero_point)
                if not index.size:
                    continue
                rows = (data[index, y, x].astype(np.float32) - zero_point) * scale
                class_ids = rows[:, 5:].argmax(axis=1)
                confidence = rows[:, 4] * rows[np.arange(len(rows)), 5 + class_ids]
                valid = confidence >= 0.30
                rows, index, x, y = rows[valid], index[valid], x[valid], y[valid]
                centers = (rows[:, :2] * 2 - 0.5 + np.column_stack((x, y))) * (SIZE / width)
                sizes = (rows[:, 2:4] * 2) ** 2 * np.asarray(anchors)[index]
                boxes.extend(np.column_stack((centers - sizes / 2, sizes)).tolist())
                scores.extend(confidence[valid].tolist())
                classes.extend(class_ids[valid].tolist())
        if not boxes:
            return []
        selected = cv2.dnn.NMSBoxesBatched(boxes, scores, classes, 0.30, 0.45)
        return [(boxes[i], CLASSES[classes[i]], scores[i]) for i in selected[:12]]


# PyGObject returns immutable bytes for Gst.MapInfo.data on Debian 12.
# Use the public C mapping API to paint the writable NV12 planes in place.
class MapInfo(c.Structure):
    _fields_ = [
        ("memory", c.c_void_p), ("flags", c.c_int), ("data", c.c_void_p),
        ("size", c.c_size_t), ("maxsize", c.c_size_t),
        ("user_data", c.c_void_p * 4), ("reserved", c.c_void_p * 4),
    ]


gst = c.CDLL("libgstreamer-1.0.so.0")
gst.gst_buffer_map.argtypes = [c.c_void_p, c.POINTER(MapInfo), c.c_int]
gst.gst_buffer_map.restype = c.c_int
gst.gst_buffer_unmap.argtypes = [c.c_void_p, c.POINTER(MapInfo)]
gst.gst_buffer_unmap.restype = None


def panel(width, height, color):
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    context = cairo.Context(surface)
    context.set_source_rgb(*color)
    context.paint()
    return surface, context


def nv12_overlay(detections, width, height, cv2, np):
    patches = []
    for (x, y, w, h), label, score in detections:
        left = max(0, round(x * width / SIZE)) & ~1
        top = max(0, round((y - PADDING) * height / CONTENT_HEIGHT)) & ~1
        right = min(width, round((x + w) * width / SIZE)) & ~1
        bottom = min(height, round((y + h - PADDING) * height / CONTENT_HEIGHT)) & ~1
        box_w, box_h = right - left, bottom - top
        if box_w < 8 or box_h < 8:
            continue
        color = (0.1, 0.85, 0.55) if label == "person" else (0.2, 0.65, 1.0)
        parts = [(left, top, box_w, 4), (left, bottom - 4, box_w, 4),
                 (left, top + 4, 4, box_h - 8), (right - 4, top + 4, 4, box_h - 8)]
        rgb = np.array([[color]], dtype=np.float32)
        yy, uu, vv = cv2.cvtColor(np.tile((rgb * 255).astype(np.uint8), (2, 2, 1)),
                                 cv2.COLOR_RGB2YUV_I420).reshape(-1)[-3:]
        for px, py, pw, ph in parts:
            if ph:
                chroma = np.full((ph // 2, pw), uu, np.uint8)
                chroma[:, 1::2] = vv
                patches.append((px, py, np.full((ph, pw), yy, np.uint8), chroma))
        surface, context = panel(240, 30, color)
        context.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        context.set_font_size(18)
        context.set_source_rgb(0.03, 0.10, 0.13)
        context.move_to(7, 21)
        context.show_text(f"{label} {score:.0%}")
        surface.flush()
        bgra = np.frombuffer(surface.get_data(), np.uint8).reshape(30, 240, 4)
        planar = cv2.cvtColor(bgra, cv2.COLOR_BGRA2YUV_I420).reshape(-1)
        luma = planar[:7200].reshape(30, 240)
        chroma = np.empty((15, 240), np.uint8)
        chroma[:, 0::2] = planar[7200:9000].reshape(15, 120)
        chroma[:, 1::2] = planar[9000:].reshape(15, 120)
        patches.append((min(left, width - 240), max(0, top - 30), luma, chroma))
    return patches


class CameraAI:
    def __init__(self, directory):
        self.directory = directory / "ai"
        self.preference = directory / "ai-enabled"
        self.enabled = self.preference.exists() and self.preference.read_text().strip() == "1"
        self.error = False
        self.frames = Queue(maxsize=1)
        self.lock = Lock()
        self.element = None
        self.generation = 0
        self.overlay = None
        self.result_at = 0
        self.width, self.height = 1920, 1080
        self.detector = None
        self.next_frame = 0
        Thread(target=self.work, name="camera-ai", daemon=True).start()

    def state(self, enabled=None):
        with self.lock:
            if enabled is not None and enabled != self.enabled:
                temp = self.preference.with_suffix(".tmp")
                temp.write_text("1\n" if enabled else "0\n")
                os.replace(temp, self.preference)
                self.enabled = enabled
                self.error = False
                self.generation += 1
                self.overlay = None
                self.next_frame = 0
            return {"enabled": self.enabled, "error": self.error}

    def connect_media(self, element):
        with self.lock:
            self.element = element
            self.generation += 1
            self.overlay = None
            self.next_frame = 0
        element.get_by_name("adjust_color").connect("handoff", self.take_frame, element)

    def disconnect_media(self, _media, element):
        with self.lock:
            if element == self.element:
                self.element = None
                self.generation += 1
                self.overlay = None

    def take_frame(self, identity, buffer, element):
        now = monotonic()
        with self.lock:
            if not self.enabled or element != self.element:
                return
            collect = now >= self.next_frame and not self.frames.full()
            overlay = self.overlay if now - self.result_at < 1.5 else None
            if not collect and not overlay:
                return
            if collect:
                self.next_frame = now + SAMPLE_INTERVAL
            generation = self.generation
        layout = GstVideo.buffer_get_video_meta(buffer)
        if layout is None:
            pad = identity.get_static_pad("sink")
            layout = GstVideo.VideoInfo.new_from_caps(pad.get_current_caps())
        offsets, strides = tuple(layout.offset), tuple(layout.stride)
        length = max(offsets[0] + strides[0] * self.height,
                     offsets[1] + strides[1] * (self.height // 2))
        mapping = MapInfo()
        flags = Gst.MapFlags.READ | Gst.MapFlags.WRITE if overlay else Gst.MapFlags.READ
        pointer = hash(buffer)
        if not gst.gst_buffer_map(pointer, c.byref(mapping), int(flags)):
            return
        try:
            if length > mapping.size:
                return
            if collect:
                job = generation, now, c.string_at(mapping.data, length), offsets, strides
                try:
                    self.frames.put_nowait(job)
                except Full:
                    pass
            if overlay:
                np = self.detector.np
                source = (c.c_ubyte * length).from_address(mapping.data)
                luma = np.ndarray((self.height, self.width), np.uint8, source,
                                  offsets[0], (strides[0], 1))
                chroma = np.ndarray((self.height // 2, self.width), np.uint8, source,
                                    offsets[1], (strides[1], 1))
                for x, y, patch_y, patch_uv in overlay:
                    height, width = patch_y.shape
                    luma[y:y + height, x:x + width] = patch_y
                    chroma[y // 2:(y + height) // 2, x:x + width] = patch_uv
        finally:
            gst.gst_buffer_unmap(pointer, c.byref(mapping))

    def work(self):
        os.nice(5)
        while True:
            generation, captured, data, offsets, strides = self.frames.get()
            with self.lock:
                if not self.enabled or generation != self.generation:
                    continue
            try:
                if self.detector is None:
                    self.detector = Detector(self.directory)
                cv2, np = self.detector.cv2, self.detector.np
                y = np.ndarray((self.height, self.width), dtype=np.uint8, buffer=data,
                               offset=offsets[0], strides=(strides[0], 1))
                uv = np.ndarray((self.height // 2, self.width // 2, 2), dtype=np.uint8,
                                buffer=data, offset=offsets[1], strides=(strides[1], 2, 1))
                y_small = cv2.resize(y, (SIZE, CONTENT_HEIGHT), interpolation=cv2.INTER_AREA)
                uv_small = cv2.resize(uv, (SIZE // 2, CONTENT_HEIGHT // 2), interpolation=cv2.INTER_AREA)
                rgb = cv2.cvtColorTwoPlane(y_small, uv_small, cv2.COLOR_YUV2RGB_NV12)
                frame = np.zeros((SIZE, SIZE, 3), np.uint8)
                frame[PADDING:PADDING + CONTENT_HEIGHT] = rgb
                detections = self.detector.infer(frame)
                overlay = nv12_overlay(detections, self.width, self.height, cv2, np)
            except Exception as error:
                with self.lock:
                    if generation == self.generation:
                        if not self.error:
                            print(f"Camera AI inference failed: {error}", file=sys.stderr, flush=True)
                        self.error = True
                        self.overlay = None
                continue
            with self.lock:
                if self.enabled and generation == self.generation:
                    self.error = False
                    self.overlay = overlay
                    self.result_at = captured

