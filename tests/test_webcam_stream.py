import asyncio
import os
import pathlib
import tempfile

import tornado.httpclient
import tornado.testing
import tornado.web

from moonraker.components.webcam import (
    JpegFileSource,
    WebCam,
    WebcamStreamHandler,
    mjpeg_chunk,
    STREAM_BOUNDARY,
)

JPEG_A = b"\xff\xd8" + b"A" * 64 + b"\xff\xd9"
JPEG_B = b"\xff\xd8" + b"B" * 96 + b"\xff\xd9"
TORN_JPEG = b"\xff\xd8" + b"C" * 64  # no EOI marker: writer still working


def _write(path, data):
    path.write_bytes(data)
    stat = path.stat()
    # Guarantee a distinct mtime even on coarse-resolution filesystems.
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


class TestJpegFileSource:
    def test_missing_file_returns_none(self, tmp_path):
        source = JpegFileSource(str(tmp_path / "monitor.jpg"))
        assert source.refresh() is None
        assert source.frame_digest is None

    def test_first_frame_and_stable_refresh(self, tmp_path):
        path = tmp_path / "monitor.jpg"
        _write(path, JPEG_A)
        source = JpegFileSource(str(path))
        assert source.refresh() == JPEG_A
        digest = source.frame_digest
        assert digest is not None
        # No file change: same frame, same digest (no "new frame" signal).
        assert source.refresh() == JPEG_A
        assert source.frame_digest == digest

    def test_identical_rewrite_keeps_digest(self, tmp_path):
        path = tmp_path / "monitor.jpg"
        _write(path, JPEG_A)
        source = JpegFileSource(str(path))
        source.refresh()
        digest = source.frame_digest
        _write(path, JPEG_A)
        assert source.refresh() == JPEG_A
        assert source.frame_digest == digest

    def test_changed_frame_updates_digest(self, tmp_path):
        path = tmp_path / "monitor.jpg"
        _write(path, JPEG_A)
        source = JpegFileSource(str(path))
        source.refresh()
        digest = source.frame_digest
        _write(path, JPEG_B)
        assert source.refresh() == JPEG_B
        assert source.frame_digest != digest

    def test_torn_write_is_ignored_until_complete(self, tmp_path):
        path = tmp_path / "monitor.jpg"
        _write(path, JPEG_A)
        source = JpegFileSource(str(path))
        assert source.refresh() == JPEG_A
        _write(path, TORN_JPEG)
        assert source.refresh() == JPEG_A  # previous complete frame kept
        _write(path, JPEG_B)
        assert source.refresh() == JPEG_B


def test_mjpeg_chunk_framing():
    chunk = mjpeg_chunk(JPEG_A)
    expected_header = (
        f"--{STREAM_BOUNDARY}\r\n"
        "Content-Type: image/jpeg\r\n"
        f"Content-Length: {len(JPEG_A)}\r\n\r\n"
    ).encode()
    assert chunk == expected_header + JPEG_A + b"\r\n"


class _StubServer:
    def error(self, message, status=500):
        return Exception(message)


def _make_cam(**overrides):
    kwargs = dict(
        name="U1 Cam",
        enabled=True,
        icon="mdiWebcam",
        aspect_ratio="16:9",
        target_fps=15,
        target_fps_idle=5,
        location="printer",
        service="mjpegstreamer",
        stream_url="",
        snapshot_url="",
        flip_horizontal=False,
        flip_vertical=False,
        rotation=0,
        source="config",
        uid="test-uid",
    )
    kwargs.update(overrides)
    return WebCam(_StubServer(), **kwargs)


def test_stream_url_synthesized_from_stream_file():
    cam = _make_cam(stream_file="/data/camera/monitor.jpg")
    assert cam.stream_url == "/server/webcams/stream/U1%20Cam"


def test_explicit_stream_url_wins_over_stream_file():
    cam = _make_cam(
        stream_file="/data/camera/monitor.jpg",
        stream_url="http://127.0.0.1/webcam?action=stream",
    )
    assert cam.stream_url == "http://127.0.0.1/webcam?action=stream"


def test_no_stream_file_keeps_empty_stream_url():
    cam = _make_cam()
    assert cam.stream_file == ""
    assert cam.stream_url == ""


class _StubStreamWebcam:
    def __init__(self, stream_file):
        self.stream_file = stream_file
        self.target_fps = 15


class _StubStreamManager:
    def __init__(self, webcam):
        self.webcams = {"cam": webcam}
        self._source = JpegFileSource(webcam.stream_file)

    def get_stream_source(self, webcam):
        return self._source


class _StubHandlerServer:
    def lookup_component(self, name, default=None):
        return None


class TestWebcamStreamHandler(tornado.testing.AsyncHTTPTestCase):
    def get_app(self):
        tmpdir = tempfile.mkdtemp(prefix="moonraker-webcam-test-")
        self.frame_path = pathlib.Path(tmpdir) / "monitor.jpg"
        _write(self.frame_path, JPEG_A)
        manager = _StubStreamManager(
            _StubStreamWebcam(str(self.frame_path))
        )
        return tornado.web.Application(
            [(r"/server/webcams/stream/(.*)", WebcamStreamHandler,
              {"webcam_manager": manager})],
            server=_StubHandlerServer(),
        )

    @tornado.testing.gen_test(timeout=10)
    async def test_streams_each_distinct_frame_once(self):
        client = tornado.httpclient.AsyncHTTPClient()
        chunks = []
        both_frames = asyncio.Event()

        def on_chunk(data: bytes) -> None:
            chunks.append(data)
            body = b"".join(chunks)
            if JPEG_A in body and JPEG_B in body:
                both_frames.set()

        request = tornado.httpclient.HTTPRequest(
            self.get_url("/server/webcams/stream/cam"),
            streaming_callback=on_chunk,
            request_timeout=10,
        )
        fetch = asyncio.ensure_future(client.fetch(request, raise_error=False))
        await asyncio.sleep(0.3)
        _write(self.frame_path, JPEG_B)
        await asyncio.wait_for(both_frames.wait(), timeout=5)
        client.close()
        fetch.cancel()
        body = b"".join(chunks)
        assert body.count(JPEG_A) == 1
        assert body.count(JPEG_B) == 1
        assert body.startswith(f"--{STREAM_BOUNDARY}\r\n".encode())

    @tornado.testing.gen_test(timeout=10)
    async def test_unknown_webcam_is_404(self):
        response = await tornado.httpclient.AsyncHTTPClient().fetch(
            self.get_url("/server/webcams/stream/nope"), raise_error=False
        )
        assert response.code == 404
