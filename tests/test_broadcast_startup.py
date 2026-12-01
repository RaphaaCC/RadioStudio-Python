import json
import math
import queue
import struct
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from radiostudio.services.broadcast import (
    FRAME_MS, PCM_BYTES_PER_FRAME, SAMPLE_RATE, BroadcastManager, EncoderOutput,
    LocalStreamServer, PortInUseError, RemoteSink,
)
from radiostudio.i18n import translate
from radiostudio.ui.broadcast_panel import start_broadcast_with_local_fallback


class _FragmentedSocket:
    def __init__(self, response):
        self.response = bytearray(response)
        self.sent = []
        self.closed = False
        self.shutdown_called = False

    def settimeout(self, _timeout):
        pass

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, size):
        data = bytes(self.response[:size])
        del self.response[:size]
        return data

    def close(self):
        self.closed = True

    def shutdown(self, _how):
        self.shutdown_called = True


class _BlockingSocket(_FragmentedSocket):
    def __init__(self):
        super().__init__(b"")
        self.send_started = threading.Event()
        self.release_send = threading.Event()

    def sendall(self, data):
        self.sent.append(data)
        self.send_started.set()
        self.release_send.wait(1)

    def shutdown(self, how):
        super().shutdown(how)
        self.release_send.set()


class _HandshakeBlockingSocket(_FragmentedSocket):
    def __init__(self):
        super().__init__(b"")
        self.recv_started = threading.Event()
        self.closed_event = threading.Event()

    def recv(self, _size):
        self.recv_started.set()
        self.closed_event.wait(2)
        return b""

    def close(self):
        super().close()
        self.closed_event.set()

    def shutdown(self, how):
        super().shutdown(how)
        self.closed_event.set()


class BroadcastStartupTests(unittest.TestCase):
    def test_busy_embedded_ports_do_not_block_configured_remote_outputs(self):
        class BroadcastHarness:
            def __init__(self):
                self.start_attempts = []
                self.startup_errors = {}
                self.outputs = []

            def start(self, profiles, local):
                self.start_attempts.append(dict(local))
                if local["enabled"]:
                    raise PortInUseError("Porta em uso")
                self.outputs = list(profiles)

        broadcast = BroadcastHarness()
        local = {"enabled": True, "port": 8090}
        profiles = [{"id": "remote", "enabled": True}]

        effective_local = start_broadcast_with_local_fallback(
            broadcast, profiles, local)

        self.assertEqual(len(broadcast.start_attempts), 22)
        self.assertEqual(broadcast.start_attempts[0]["port"], 8090)
        self.assertEqual(broadcast.start_attempts[20]["port"], 8110)
        self.assertFalse(effective_local["enabled"])
        self.assertEqual(broadcast.outputs, profiles)
        self.assertEqual(
            broadcast.startup_errors["local"],
            translate("Nenhuma porta livre entre {first_port} e {last_port}").format(
                first_port=8090, last_port=8110))

    def test_stalled_listener_socket_is_closed_when_its_queue_overflows(self):
        server = LocalStreamServer("127.0.0.1", 0, 2, "Test")
        server.start()
        response = None
        try:
            port = server.server.server_address[1]
            response = urlopen(f"http://127.0.0.1:{port}/live.mp3", timeout=2)
            deadline = time.monotonic() + 2
            while not server.client_sockets and time.monotonic() < deadline:
                time.sleep(0.01)
            with server.lock:
                client = next(iter(server.clients))
                connection = server.client_sockets[client]

            # Simulate a listener whose bounded queue can no longer accept audio.
            with patch.object(client, "put_nowait", side_effect=queue.Full):
                server.publish(b"audio")

            self.assertEqual(server.listeners, 0)
            self.assertEqual(server.client_sockets, {})
            deadline = time.monotonic() + 2
            while connection.fileno() != -1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(connection.fileno(), -1)
        finally:
            if response:
                response.close()
            server.stop()

    def test_stopping_embedded_server_closes_active_listener_sockets(self):
        server = LocalStreamServer("127.0.0.1", 0, 2, "Test")
        server.start()
        response = None
        try:
            port = server.server.server_address[1]
            response = urlopen(f"http://127.0.0.1:{port}/live.mp3", timeout=2)
            deadline = time.monotonic() + 2
            while not server.client_sockets and time.monotonic() < deadline:
                time.sleep(0.01)
            with server.lock:
                connection = next(iter(server.client_sockets.values()))

            server.stop()

            self.assertEqual(server.listeners, 0)
            self.assertEqual(server.client_sockets, {})
            deadline = time.monotonic() + 2
            while connection.fileno() != -1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(connection.fileno(), -1)
        finally:
            if response:
                response.close()
            server.stop()

    def test_listener_limit_response_does_not_hold_audio_client_lock(self):
        server = LocalStreamServer("127.0.0.1", 0, 1, "Test")
        server.start()
        first_listener = None
        try:
            url = f"http://127.0.0.1:{server.server.server_address[1]}/live.mp3"
            first_listener = urlopen(url, timeout=2)
            lock_states = []
            send_error = BaseHTTPRequestHandler.send_error

            def inspect_lock(handler, code, *args, **kwargs):
                if code == 503:
                    lock_states.append(server.lock.locked())
                return send_error(handler, code, *args, **kwargs)

            with patch.object(BaseHTTPRequestHandler, "send_error", new=inspect_lock):
                with self.assertRaises(HTTPError) as error:
                    urlopen(url, timeout=2)
            self.assertEqual(error.exception.code, 503)
            error.exception.close()
            self.assertEqual(lock_states, [False])
        finally:
            if first_listener:
                first_listener.close()
            server.stop()

    def test_embedded_stream_delivers_live_mp3_before_source_ends(self):
        server = LocalStreamServer("127.0.0.1", 0, 2, "Synthetic")
        server.start()
        output = EncoderOutput("Servidor embutido", 192, server)
        output.start()
        response = None
        feeder_stop = threading.Event()
        feeder = None
        try:
            deadline = time.monotonic() + 5
            while output.status != "Ativo" and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(output.status, "Ativo", output.error)
            port = server.server.server_address[1]
            response = urlopen(f"http://127.0.0.1:{port}/live.mp3", timeout=4)

            def feed_synthetic_pcm():
                samples_per_frame = PCM_BYTES_PER_FRAME // 4
                for frame in range(200):
                    if feeder_stop.is_set():
                        return
                    first_sample = frame * samples_per_frame
                    samples = (int(5000 * math.sin(
                        2 * math.pi * 440 * (first_sample + index) / SAMPLE_RATE))
                        for index in range(samples_per_frame))
                    pcm = b"".join(struct.pack("<hh", sample, sample) for sample in samples)
                    output.feed(pcm)
                    time.sleep(FRAME_MS / 1000)

            feeder = threading.Thread(target=feed_synthetic_pcm, daemon=True)
            feeder.start()
            started = time.monotonic()
            encoded_audio = response.read(1024)
            elapsed = time.monotonic() - started

            self.assertEqual(response.status, 200)
            self.assertTrue(encoded_audio.startswith(b"\xff"))
            self.assertLess(elapsed, 3)
            self.assertEqual(output.dropped_encoded_chunks, 0)
        finally:
            feeder_stop.set()
            if response:
                response.close()
            if feeder:
                feeder.join(timeout=1)
            output.stop()
            if output.thread:
                output.thread.join(timeout=3)
            server.stop()

    def test_embedded_status_endpoint_returns_audio_diagnostics(self):
        server = LocalStreamServer("127.0.0.1", 0, 10, "Test")
        server.diagnostics_provider = lambda: {"mixer": {"overruns": 0}}
        server.start()
        try:
            port = server.server.server_address[1]
            with urlopen(f"http://127.0.0.1:{port}/status.json", timeout=2) as response:
                data = json.load(response)
            self.assertEqual(data["audio_diagnostics"]["mixer"]["overruns"], 0)
        finally:
            server.stop()

    def test_embedded_server_serves_cover_only_when_enabled(self):
        cover = b"test-image-bytes"
        server = LocalStreamServer("127.0.0.1", 0, 10, "Test", send_cover_art=True)
        server.set_cover_art(cover, "image/png")
        server.start()
        try:
            base_url = f"http://127.0.0.1:{server.server.server_address[1]}"
            with urlopen(base_url + "/status.json", timeout=2) as response:
                status = json.load(response)
            self.assertEqual(status["cover_url"], "/cover")
            self.assertEqual(status["cover_mime_type"], "image/png")
            with urlopen(base_url + status["cover_url"], timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                self.assertEqual(response.read(), cover)
            cache_busted_cover = base_url + status["cover_url"] + "?rs_cover=cache-key"
            with urlopen(cache_busted_cover, timeout=2) as response:
                self.assertEqual(response.read(), cover)
        finally:
            server.stop()

    def test_embedded_server_hides_cover_when_disabled(self):
        server = LocalStreamServer("127.0.0.1", 0, 10, "Test", send_cover_art=False)
        server.set_cover_art(b"must-not-leak", "image/jpeg")
        server.start()
        try:
            base_url = f"http://127.0.0.1:{server.server.server_address[1]}"
            with urlopen(base_url + "/status.json", timeout=2) as response:
                status = json.load(response)
            self.assertIsNone(status["cover_url"])
            self.assertEqual(status["cover_mime_type"], "")
            with self.assertRaises(HTTPError) as error:
                urlopen(base_url + "/cover", timeout=2)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()
        finally:
            server.stop()

    def test_cover_delivery_can_be_toggled_without_losing_current_art(self):
        server = LocalStreamServer("127.0.0.1", 0, 10, "Test", send_cover_art=True)
        manager = BroadcastManager()
        manager.local_server = server
        manager.cover_art_data = b"current-cover"
        manager.cover_art_mime_type = "image/jpeg"
        manager.set_cover_art(manager.cover_art_data, manager.cover_art_mime_type)

        manager.set_cover_art_enabled(False)
        self.assertFalse(server.send_cover_art)
        self.assertIsNone(server.cover_art_data)
        manager.set_cover_art_enabled(True)
        self.assertTrue(server.send_cover_art)
        self.assertEqual(server.cover_art_data, b"current-cover")
        self.assertEqual(server.cover_art_mime_type, "image/jpeg")

    def test_shoutcast_authentication_accepts_fragmented_status_line(self):
        sock = _FragmentedSocket(b"OK2\n")
        sink = RemoteSink({"kind": "shoutcast", "host": "localhost", "port": 8000,
                           "stream_id": 1, "station": "Test", "genre": "", "url": "",
                           "bitrate": 128}, "secret")
        with patch("radiostudio.services.broadcast.socket.create_connection", return_value=sock):
            sink.connect()

        self.assertIs(sink.sock, sock)
        self.assertEqual(sock.sent[0], b"secret\n")
        self.assertIn(b"icy-name:Test", sock.sent[1])

    def test_shoutcast_metadata_cannot_inject_protocol_headers(self):
        sock = _FragmentedSocket(b"OK2\n")
        sink = RemoteSink({"kind": "shoutcast", "host": "localhost", "port": 8000,
                           "stream_id": 1, "station": "Test\r\nicy-pub:1",
                           "genre": "Pop\nicy-br:320", "url": "https://radio.example/\r\nX:1",
                           "bitrate": 128}, "secret")
        with patch("radiostudio.services.broadcast.socket.create_connection", return_value=sock):
            sink.connect()

        headers = sock.sent[1]
        self.assertIn(b"icy-name:Test icy-pub:1\n", headers)
        self.assertIn(b"icy-genre:Pop icy-br:320\n", headers)
        self.assertIn(b"icy-url:https://radio.example/ X:1\n", headers)
        self.assertNotIn(b"\nicy-pub:1\n", headers)
        self.assertNotIn(b"\nicy-br:320\n", headers)

    def test_listener_count_builds_valid_urls_for_ipv6_hosts(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"icestats":{"source":{"listenurl":"http://[::1]:8000/live.mp3","listeners":3}}}'

        sink = RemoteSink({"kind": "icecast", "host": "::1", "port": 8000,
                           "mount": "/live.mp3"}, "secret")
        with patch("radiostudio.services.broadcast.urlopen", return_value=Response()) as open_url:
            self.assertEqual(sink.listener_count(), 3)
        self.assertEqual(open_url.call_args.args[0], "http://[::1]:8000/status-json.xsl")

        sink.profile["host"] = "[fe80::1%3]"
        with patch("radiostudio.services.broadcast.urlopen", return_value=Response()) as open_url:
            sink.listener_count()
        self.assertEqual(open_url.call_args.args[0], "http://[fe80::1%253]:8000/status-json.xsl")

    def test_metadata_updates_build_valid_urls_for_ipv6_hosts(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size=-1):
                return b"OK"

        profile = {"id": "profile-ipv6", "kind": "icecast", "host": "[::1]",
                   "port": 8000, "mount": "/live.mp3", "metadata_user": "admin"}
        with patch("radiostudio.services.broadcast.get_password", return_value="secret"), \
                patch("radiostudio.services.broadcast.urlopen", return_value=Response()) as open_url:
            BroadcastManager._send_metadata(profile, "Track")
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url.split("?", 1)[0], "http://[::1]:8000/admin/metadata")

        profile.update(kind="shoutcast", host="::1", stream_id=1)
        with patch("radiostudio.services.broadcast.get_password", return_value="secret"), \
                patch("radiostudio.services.broadcast.urlopen", return_value=Response()) as open_url:
            BroadcastManager._send_metadata(profile, "Track")
        self.assertTrue(open_url.call_args.args[0].full_url.startswith(
            "http://[::1]:8000/admin.cgi?"))

    def test_icecast_uses_raw_put_body_with_expect_continue(self):
        sock = _FragmentedSocket(b"HTTP/1.1 100 Continue\r\n\r\n")
        sink = RemoteSink({"kind": "icecast", "host": "localhost", "port": 8000,
                           "mount": "/live.mp3", "station": "Test", "genre": "",
                           "url": "", "description": ""}, "secret")
        with patch("radiostudio.services.broadcast.socket.create_connection", return_value=sock):
            sink.connect()
        try:
            sink.publish(b"mp3-frame")
            request = sock.sent[0]
            self.assertTrue(request.startswith(b"PUT /live.mp3 HTTP/1.1"))
            self.assertIn(b"Expect: 100-continue", request)
            self.assertNotIn(b"Transfer-Encoding: chunked", request)
            self.assertEqual(sock.sent[1], b"mp3-frame")
        finally:
            sink.close()

    def test_icecast_accepts_success_without_continue_response(self):
        sock = _FragmentedSocket(b"HTTP/1.0 200 OK\r\n\r\n")
        sink = RemoteSink({"kind": "icecast", "host": "localhost", "port": 8000,
                           "mount": "/live.mp3"}, "secret")
        with patch("radiostudio.services.broadcast.socket.create_connection", return_value=sock):
            sink.connect()
        self.assertIs(sink.sock, sock)
        sink.close()

    def test_cancel_connect_interrupts_a_pending_icecast_handshake(self):
        sock = _HandshakeBlockingSocket()
        sink = RemoteSink({"kind": "icecast", "host": "localhost", "port": 8000,
                           "mount": "/live.mp3"}, "secret")
        failures = []

        def connect():
            try:
                sink.connect()
            except Exception as exc:
                failures.append(exc)

        with patch("radiostudio.services.broadcast.socket.create_connection",
                   return_value=sock):
            thread = threading.Thread(target=connect)
            thread.start()
            self.assertTrue(sock.recv_started.wait(1))

            self.assertTrue(sink.cancel_connect())
            thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertTrue(failures)
        self.assertIsNone(sink.sock)
        self.assertTrue(sock.closed)
        self.assertFalse(sink.cancel_connect())

    def test_icecast_handshake_timeout_reports_a_clear_error(self):
        class TimeoutSocket(_FragmentedSocket):
            def recv(self, _size):
                raise TimeoutError("timed out")

        sock = TimeoutSocket(b"")
        sink = RemoteSink({"kind": "icecast", "host": "localhost", "port": 8000,
                           "mount": "/live.mp3"}, "secret")
        with patch("radiostudio.services.broadcast.socket.create_connection",
                   return_value=sock):
            with self.assertRaisesRegex(TimeoutError, "Tempo esgotado ao conectar"):
                sink.connect()
        self.assertTrue(sock.closed)

    def test_retry_keeps_last_connection_error_visible_while_reconnecting(self):
        profile = {"id": "profile-1", "kind": "icecast", "host": "localhost", "port": 8000,
                   "mount": "/live.mp3"}
        sink = RemoteSink(profile, "secret")
        output = EncoderOutput("Icecast", 128, sink)
        output.stop_event = threading.Event()
        states = []
        output.status_callback = lambda: states.append((output.status, output.error))
        attempts = 0

        def fail_then_stop():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("connection refused")
            output.stop_event.set()

        with patch.object(RemoteSink, "connect", side_effect=fail_then_stop), \
                patch("radiostudio.services.broadcast.reconnect_delay", return_value=0):
            output._run()

        self.assertGreaterEqual(states.count(("Reconectando", "connection refused")), 2)

    def test_abort_remote_icecast_does_not_write_chunk_terminator(self):
        sock = _FragmentedSocket(b"")
        sink = RemoteSink({"kind": "icecast", "id": "icecast-1"}, "secret")
        sink.sock = sock

        sink.close(graceful=False)

        self.assertEqual(sock.sent, [])
        self.assertTrue(sock.shutdown_called)
        self.assertTrue(sock.closed)

    def test_close_interrupts_blocked_writer_before_stream_shutdown(self):
        sock = _BlockingSocket()
        sink = RemoteSink({"kind": "icecast", "id": "icecast-2"}, "secret")
        sink.sock = sock
        output = EncoderOutput("Icecast", 128, sink)
        writer = threading.Thread(target=sink.publish, args=(b"audio",))
        output.writer_thread = writer
        writer.start()
        self.assertTrue(sock.send_started.wait(1))

        output._close_connection()

        self.assertFalse(writer.is_alive())
        self.assertTrue(sock.shutdown_called)
        self.assertEqual(sock.sent, [b"audio"])
        self.assertTrue(sock.closed)

    def test_graceful_icecast_close_finishes_unframed_request(self):
        sock = _FragmentedSocket(b"")
        sink = RemoteSink({"kind": "icecast"}, "secret")
        sink.sock = sock

        sink.close()

        self.assertEqual(sock.sent, [])
        self.assertTrue(sock.shutdown_called)
        self.assertTrue(sock.closed)

    def test_publish_after_close_reports_connection_error(self):
        sink = RemoteSink({"kind": "shoutcast"}, "secret")

        with self.assertRaisesRegex(ConnectionError, "Conexão de transmissão encerrada"):
            sink.publish(b"audio")

    def test_missing_remote_password_does_not_block_embedded_output(self):
        manager = BroadcastManager()
        profile = {"id": "profile-1", "enabled": True, "name": "Icecast",
                   "kind": "icecast", "host": "example.invalid", "port": 8000,
                   "mount": "/live.mp3", "bitrate": 128}
        with patch("radiostudio.services.broadcast.get_password", return_value=None), \
                patch.object(LocalStreamServer, "start"), \
                patch.object(EncoderOutput, "start"):
            manager.start([profile], {"enabled": True, "port": 8090, "bitrate": 128})
            try:
                self.assertEqual(len(manager.outputs), 1)
                self.assertEqual(manager.outputs[0].name, "Servidor embutido")
                self.assertIn("profile-1", manager.startup_errors)
            finally:
                manager.stop()

    def test_credential_store_failure_does_not_block_embedded_output(self):
        manager = BroadcastManager()
        profile = {"id": "profile-1", "enabled": True, "name": "Icecast",
                   "kind": "icecast", "host": "example.invalid", "port": 8000,
                   "mount": "/live.mp3", "bitrate": 128}
        with patch("radiostudio.services.broadcast.get_password",
                   side_effect=OSError("credential store unavailable")), \
                patch.object(LocalStreamServer, "start"), \
                patch.object(EncoderOutput, "start"):
            manager.start([profile], {"enabled": True, "port": 8090, "bitrate": 128})
            try:
                self.assertEqual([output.name for output in manager.outputs], ["Servidor embutido"])
                self.assertIn("Credencial indisponível", manager.startup_errors["profile-1"])
            finally:
                manager.stop()

    def test_reports_missing_credential_when_it_is_the_only_destination(self):
        manager = BroadcastManager()
        profile = {"id": "profile-1", "enabled": True, "name": "Icecast",
                   "kind": "icecast", "host": "example.invalid", "port": 8000,
                   "mount": "/live.mp3", "bitrate": 128}
        with patch("radiostudio.services.broadcast.get_password", return_value=None):
            with self.assertRaisesRegex(ValueError, "Icecast.*Senha ausente"):
                manager.start([profile], {"enabled": False})

    def test_embedded_startup_failure_does_not_block_remote_output(self):
        manager = BroadcastManager()
        profile = {"id": "profile-1", "enabled": True, "name": "Icecast",
                   "kind": "icecast", "host": "example.invalid", "port": 8000,
                   "mount": "/live.mp3", "bitrate": 128}
        with patch("radiostudio.services.broadcast.get_password", return_value="secret"), \
                patch.object(LocalStreamServer, "start", side_effect=OSError("bind failed")), \
                patch.object(LocalStreamServer, "stop") as stop_local, \
                patch.object(EncoderOutput, "start"):
            manager.start([profile], {"enabled": True, "port": 8090, "bitrate": 128})
            try:
                self.assertEqual([output.name for output in manager.outputs], ["Icecast"])
                self.assertEqual(manager.startup_errors["local"], "bind failed")
                stop_local.assert_called_once()
            finally:
                manager.stop()

    def test_embedded_listener_closes_socket_if_serve_thread_cannot_start(self):
        server = LocalStreamServer("127.0.0.1", 0, 10, "Test")
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                server.start()
        self.assertIsNone(server.server)
        self.assertIsNone(server.thread)


if __name__ == "__main__":
    unittest.main()
