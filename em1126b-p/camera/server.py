#!/usr/bin/env python3
import signal
import subprocess
import sys
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Thread

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("GstRtsp", "1.0")
gi.require_version("GstRtspServer", "1.0")
from gi.repository import GLib, Gst, GstRtsp, GstRtspServer, GstVideo

from camera_ai import CameraAI
from camera_net import camera_address, wait_for_address_change
from web_settings import CameraSettings, WEB_PORT, start_web

CAMERA = "/dev/v4l/by-id/usb-XCG_250718_XH_HDR_CAMERA-A_01.00.00-video-index0"
PORT = "8554"
VIEWER = "viewer"
MOUNT = "/camera"
PIPELINE = (
    f"( v4l2src device={CAMERA} io-mode=mmap "
    "! image/jpeg,width=1920,height=1080,framerate=30/1 "
    "! jpegparse ! mppjpegdec ! video/x-raw,format=NV12 "
    "! queue max-size-buffers=3 max-size-bytes=0 max-size-time=0 "
    "! identity name=adjust_color "
    "! mpph264enc bps=4000000 gop=30 "
    "! h264parse ! rtph264pay name=pay0 pt=96 config-interval=-1 )"
)


def adjust_color(element, buffer, settings):
    lut = settings.chroma_lut
    if lut is None:
        return
    # NV12 stores the luma and interleaved chroma in separate planes.
    meta = GstVideo.buffer_get_video_meta(buffer)
    layout = meta or GstVideo.VideoInfo.new_from_caps(
        element.get_static_pad("sink").get_current_caps()
    )
    offset = layout.offset[1]
    size = layout.stride[1] * (layout.height // 2)
    if size > 0 and offset + size <= buffer.get_size():
        chroma = buffer.extract_dup(offset, size)
        buffer.fill(offset, chroma.translate(lut))


def configure_media(_factory, media, settings, ai):
    element = media.get_element()
    element.get_by_name("adjust_color").connect("handoff", adjust_color, settings)
    ai.connect_media(element)
    media.connect("unprepared", ai.disconnect_media, element)


def main():
    try:
        address = camera_address()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Camera network unavailable: {error}", file=sys.stderr, flush=True)
        return 75
    Gst.init(None)
    Gst.parse_launch(PIPELINE)
    for control in (
        "auto_exposure=1",
        "exposure_time_absolute=100",
        "saturation=100",
    ):
        subprocess.run(
            ["v4l2-ctl", "-d", CAMERA, f"--set-ctrl={control}"],
            check=True,
            timeout=5,
        )

    directory = Path(__file__).parent
    settings = CameraSettings(CAMERA, directory)
    ai = CameraAI(directory)

    server = GstRtspServer.RTSPServer.new()
    server.set_address(address)
    server.set_service(PORT)

    password = Path(__file__).with_name("viewer-password").read_text().strip()
    if not password:
        raise ValueError("Viewer password file is empty")
    token = GstRtspServer.RTSPToken.new()
    token.set_string("media.factory.role", VIEWER)
    auth = GstRtspServer.RTSPAuth.new()
    auth.set_supported_methods(GstRtsp.RTSPAuthMethod.DIGEST)
    auth.add_digest(VIEWER, password, token)
    server.set_auth(auth)
    factory = GstRtspServer.RTSPMediaFactory.new()
    factory.set_launch(PIPELINE)
    factory.connect("media-configure", configure_media, settings, ai)
    factory.set_shared(True)
    factory.set_protocols(GstRtsp.RTSPLowerTrans.TCP)
    role = Gst.Structure.new_empty(VIEWER)
    role.set_value("media.factory.access", True)
    role.set_value("media.factory.construct", True)
    factory.add_role_from_structure(role)
    server.get_mount_points().add_factory(MOUNT, factory)

    loop = GLib.MainLoop()
    stream = {"source": server.attach(None)}

    def stream_control(enabled=None):
        future = Future()
        def apply():
            try:
                if enabled is True and not stream["source"]:
                    stream["source"] = server.attach(None)
                    if not stream["source"]:
                        raise RuntimeError("Unable to start RTSP")
                elif enabled is False and stream["source"]:
                    GLib.source_remove(stream["source"])
                    stream["source"] = 0
                    clients = server.client_filter(lambda *_: GstRtspServer.RTSPFilterResult.REF, None)
                    for client in clients:
                        client.close()
                    server.get_session_pool().filter(lambda *_: GstRtspServer.RTSPFilterResult.REMOVE, None)
                future.set_result({"enabled": bool(stream["source"]), "url": f"rtsp://{address}:{PORT}{MOUNT}"})
            except Exception as error:
                future.set_exception(error)
            return False
        GLib.idle_add(apply)
        return future.result(timeout=4)

    if stream["source"]:
        print(f"RTSP camera ready at rtsp://{address}:{PORT}{MOUNT} (Digest authentication)", flush=True)
    else:
        print(f"Unable to listen on TCP {PORT}; RTSP can be retried from HTTPS", file=sys.stderr, flush=True)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, loop.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, loop.quit)
    web = None
    try:
        web = start_web(address, directory, settings, stream_control, ai.state, bool(stream["source"]))
        print(f"Camera settings ready at https://{address}:{WEB_PORT}/", flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Camera settings unavailable: {error}", file=sys.stderr, flush=True)

    stop_watching = Event()
    address_changed = Event()

    def restart_for_address(new_address):
        print(f"Camera LAN address changed from {address} to {new_address}; restarting listeners", flush=True)
        address_changed.set()
        loop.quit()
        return GLib.SOURCE_REMOVE

    def watch_address():
        new_address = wait_for_address_change(address, stop_watching)
        if new_address is not None and not stop_watching.is_set():
            GLib.idle_add(restart_for_address, new_address)

    if web is None:
        if stream["source"]:
            GLib.source_remove(stream["source"])
        return 75
    Thread(target=watch_address, name="camera-lan-address", daemon=True).start()
    try:
        loop.run()
    finally:
        stop_watching.set()
        web.shutdown()
        web.server_close()
        if stream["source"]:
            GLib.source_remove(stream["source"])
    return 75 if address_changed.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
