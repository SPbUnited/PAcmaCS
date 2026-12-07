from io import BytesIO
import socket
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired

from flask import Response, abort
from PIL import Image

FRAME_SIZE = (640, 480)
FRAME_BYTES = FRAME_SIZE[0] * FRAME_SIZE[1] * 3
CAMERA_PORT = 5000
CAMERA_TIMEOUT = 4
RTSP_PORT = 8554


def camera_frames(connection):
    with connection:
        pixels = bytearray(FRAME_BYTES)
        while True:
            remaining = memoryview(pixels)
            while remaining:
                received = connection.recv_into(remaining)
                if not received:
                    return
                remaining = remaining[received:]
            with BytesIO() as output:
                Image.frombytes("RGB", FRAME_SIZE, pixels).save(output, format="JPEG")
                jpeg = output.getvalue()
            yield (
                b"--frame\r\nContent-Type: image/jpeg\r\n"
                + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                + jpeg
                + b"\r\n"
            )


def rtsp_camera_frames(host, start_process):
    # MediaMTX publishes RTP/JPEG on older releases. Keep the original JPEGs.
    command = [
        "ffmpeg", "-nostdin", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-timeout", str(CAMERA_TIMEOUT * 1_000_000),
        "-i", f"rtsp://{host}:{RTSP_PORT}/ball",
        "-map", "0:v:0", "-c:v", "copy", "-f", "mpjpeg", "-boundary_tag", "frame",
        "pipe:1",
    ]
    with start_process(command, stdout=PIPE, stderr=DEVNULL, bufsize=0) as process:
        try:
            yield from iter(lambda: process.stdout.read(8192), b"")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except TimeoutExpired:
                    process.kill()


def register_robot_camera(app, async_mode):
    create_connection = socket.create_connection
    start_process = Popen
    resolve = socket.gethostbyname
    if async_mode == "eventlet":
        from eventlet import tpool
        from eventlet.green.socket import create_connection
        from eventlet.green.subprocess import Popen as start_process

        # Use the system resolver for the robots' mDNS names without blocking Eventlet.
        def resolve(host):
            return tpool.execute(socket.gethostbyname, host)
    elif async_mode.startswith("gevent"):
        from gevent import get_hub
        from gevent.socket import create_connection
        from gevent.subprocess import Popen as start_process

        def resolve(host):
            return get_hub().threadpool.apply(socket.gethostbyname, (host,))

    @app.get("/api/robots/<int:robot_id>/camera")
    def robot_camera(robot_id):
        if not 0 <= robot_id < 16:
            abort(404)

        try:
            host = resolve(f"fb4-{robot_id:02d}.local")
            try:
                connection = create_connection((host, CAMERA_PORT), timeout=CAMERA_TIMEOUT)
            except OSError:
                frames = rtsp_camera_frames(host, start_process)
            else:
                frames = camera_frames(connection)
            first = next(frames)
        except (OSError, StopIteration):
            abort(502, "Robot camera is unavailable.")

        def stream():
            yield first
            try:
                yield from frames
            except OSError:
                return

        response = Response(
            stream(), content_type="multipart/x-mixed-replace; boundary=frame"
        )
        response.headers["Cache-Control"] = "no-store"
        response.call_on_close(frames.close)
        return response
