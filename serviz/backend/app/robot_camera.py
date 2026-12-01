from io import BytesIO
import socket

from flask import Response, abort
from PIL import Image

FRAME_SIZE = (640, 480)
FRAME_BYTES = FRAME_SIZE[0] * FRAME_SIZE[1] * 3
CAMERA_PORT = 5000
CAMERA_TIMEOUT = 4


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


def register_robot_camera(app, async_mode):
    create_connection = socket.create_connection
    resolve = socket.gethostbyname
    if async_mode == "eventlet":
        from eventlet import tpool
        from eventlet.green.socket import create_connection

        # Use the system resolver for the robots' mDNS names without blocking Eventlet.
        def resolve(host):
            return tpool.execute(socket.gethostbyname, host)
    elif async_mode.startswith("gevent"):
        from gevent import get_hub
        from gevent.socket import create_connection

        def resolve(host):
            return get_hub().threadpool.apply(socket.gethostbyname, (host,))

    @app.get("/api/robots/<int:robot_id>/camera")
    def robot_camera(robot_id):
        if not 0 <= robot_id < 16:
            abort(404)

        try:
            connection = create_connection(
                (resolve(f"fb4-{robot_id:02d}.local"), CAMERA_PORT), timeout=CAMERA_TIMEOUT
            )
        except OSError:
            abort(502, "Robot camera is unavailable.")

        def stream():
            try:
                yield from camera_frames(connection)
            except OSError:
                return

        response = Response(
            stream(), content_type="multipart/x-mixed-replace; boundary=frame"
        )
        response.headers["Cache-Control"] = "no-store"
        response.call_on_close(connection.close)
        return response
