import asyncio
import importlib.util
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HAS_SERVER_DEPS = all(
    importlib.util.find_spec(mod) is not None
    for mod in ("aiohttp", "moshi", "numpy", "sphn", "torch")
)

SERVER_HARNESS = textwrap.dedent(
    """\
    import asyncio
    import runpy
    import sys
    import huggingface_hub
    import numpy as np
    import sentencepiece
    import torch
    import moshi.models
    import moshi.models.loaders


    class FakeMimi:
        sample_rate = 24000
        frame_rate = 12.5

        def __init__(self):
            self.frame_size = int(self.sample_rate / self.frame_rate)

        def streaming_forever(self, batch_size):
            pass

        def reset_streaming(self):
            pass

        def encode(self, chunk):
            return torch.zeros((1, 8, 1), dtype=torch.long, device=chunk.device)

        def decode(self, tokens):
            t = np.linspace(
                0,
                self.frame_size / self.sample_rate,
                self.frame_size,
                endpoint=False,
                dtype=np.float32,
            )
            wave = 0.1 * np.sin(2.0 * np.pi * 440.0 * t)
            return torch.from_numpy(wave)[None, None, :]


    class FakeLM:
        dep_q = 8

        def eval(self):
            return self


    class FakeLMGen:
        def __init__(self, lm_model, **kwargs):
            self.lm_model = lm_model
            self.voice_prompt = None
            self.text_prompt_tokens = None
            self.step_count = 0

        def streaming_forever(self, batch_size):
            pass

        def reset_streaming(self):
            self.step_count = 0

        def load_voice_prompt(self, path):
            self.voice_prompt = path

        def load_voice_prompt_embeddings(self, path):
            self.voice_prompt = path

        async def step_system_prompts_async(self, mimi, is_alive=None):
            for _ in range(3):
                if is_alive is not None and not await is_alive():
                    return
                await asyncio.sleep(0.03)

        def step(self, codes):
            self.step_count += 1
            tokens = torch.zeros((1, self.lm_model.dep_q + 1, 1), dtype=torch.long)
            tokens[0, 0, 0] = 42 if self.step_count % 2 == 1 else 0
            return tokens


    class FakeTokenizer:
        def __init__(self, path):
            self.path = path

        def encode(self, text):
            return [1, 2, 3]

        def id_to_piece(self, token_id):
            return "\u2581hello"


    huggingface_hub.hf_hub_download = lambda repo, filename, **kw: f"/tmp/fake/{filename}"
    moshi.models.loaders.get_mimi = lambda path, device: FakeMimi()
    moshi.models.loaders.get_moshi_lm = lambda path, device=None, cpu_offload=False: FakeLM()
    moshi.models.LMGen = FakeLMGen
    sentencepiece.SentencePieceProcessor = FakeTokenizer

    sys.argv = ["moshi.server"] + sys.argv[1:]
    runpy.run_module("moshi.server", run_name="__main__")
    """
)


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(HAS_SERVER_DEPS, "requires moshi server dependencies")
class ServerAiohttpSmokeTest(unittest.TestCase):
    def test_installed_aiohttp_meets_patched_floor(self) -> None:
        import aiohttp
        from packaging.version import Version

        self.assertGreaterEqual(Version(aiohttp.__version__), Version("3.14.4"))
        self.assertLess(Version(aiohttp.__version__), Version("4.0.0"))

    def _run_server_smoke(self, use_ssl: bool) -> None:
        import aiohttp
        import numpy as np
        import sphn

        async def exercise() -> None:
            port = _get_free_port()
            with tempfile.TemporaryDirectory() as tmpdir:
                runner_path = os.path.join(tmpdir, "runner.py")
                static_dir = os.path.join(tmpdir, "static")
                voices_dir = os.path.join(tmpdir, "voices")
                os.makedirs(static_dir)
                os.makedirs(voices_dir)
                with open(runner_path, "w", encoding="utf-8") as f:
                    f.write(SERVER_HARNESS)
                with open(os.path.join(static_dir, "index.html"), "w", encoding="utf-8") as f:
                    f.write("<html><body>PersonaPlex Smoke</body></html>")
                with open(os.path.join(static_dir, "asset.txt"), "w", encoding="utf-8") as f:
                    f.write("static-ok")
                with open(os.path.join(voices_dir, "NATF2.pt"), "wb") as f:
                    f.write(b"fake-pt")

                cmd = [
                    sys.executable,
                    "-W",
                    "default",
                    runner_path,
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--static",
                    static_dir,
                    "--voice-prompt-dir",
                    voices_dir,
                    "--device",
                    "cpu",
                    "--tokenizer",
                    "/tmp/fake.model",
                    "--mimi-weight",
                    "/tmp/fake.mimi",
                    "--moshi-weight",
                    "/tmp/fake.moshi",
                ]

                ssl_arg: ssl.SSLContext | bool = True
                if use_ssl:
                    ssl_dir = os.path.join(tmpdir, "ssl")
                    os.makedirs(ssl_dir)
                    subprocess.check_call(
                        [
                            "openssl",
                            "req",
                            "-x509",
                            "-newkey",
                            "rsa:2048",
                            "-keyout",
                            os.path.join(ssl_dir, "key.pem"),
                            "-out",
                            os.path.join(ssl_dir, "cert.pem"),
                            "-days",
                            "1",
                            "-nodes",
                            "-subj",
                            "/CN=127.0.0.1",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    cmd += ["--ssl", ssl_dir]
                    ctx = ssl.create_default_context()
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                    ssl_arg = ctx

                http_scheme = "https" if use_ssl else "http"
                ws_scheme = "wss" if use_ssl else "ws"
                base_url = f"{http_scheme}://127.0.0.1:{port}"
                ws_url = (
                    f"{ws_scheme}://127.0.0.1:{port}/api/chat"
                    "?voice_prompt=NATF2.pt&text_prompt=You+are+helpful&seed=42"
                )

                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                try:
                    deadline = time.monotonic() + 15.0
                    root_body = None
                    async with aiohttp.ClientSession() as session:
                        while time.monotonic() < deadline:
                            if proc.poll() is not None:
                                break
                            try:
                                async with session.get(f"{base_url}/", ssl=ssl_arg) as resp:
                                    if resp.status == 200:
                                        root_body = await resp.text()
                                        break
                            except aiohttp.ClientError:
                                await asyncio.sleep(0.1)

                        self.assertIsNotNone(root_body, "server did not serve GET / in time")
                        self.assertIn("PersonaPlex Smoke", root_body)

                        async with session.get(f"{base_url}/asset.txt", ssl=ssl_arg) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(await resp.text(), "static-ok")

                        for _ in range(2):
                            await self._run_ws_exchange(session, ws_url, ssl_arg, aiohttp, np, sphn)

                        async with session.ws_connect(ws_url, ssl=ssl_arg) as ws:
                            await asyncio.sleep(0.02)
                            await ws.close()

                        await self._run_ws_exchange(session, ws_url, ssl_arg, aiohttp, np, sphn)

                    proc.send_signal(signal.SIGTERM)
                    output, _ = proc.communicate(timeout=10)
                    self.assertEqual(proc.returncode, 0, output)
                    self.assertNotIn("Traceback", output)
                    self.assertNotIn("Unclosed", output)
                    self.assertNotIn("DeprecationWarning", output)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

        asyncio.run(exercise())

    async def _run_ws_exchange(self, session, ws_url, ssl_arg, aiohttp, np, sphn) -> None:
        sample_rate = 24000
        opus_writer = sphn.OpusStreamWriter(sample_rate)
        opus_reader = sphn.OpusStreamReader(sample_rate)
        text_pieces: list[str] = []
        audio_frames = 0

        async with session.ws_connect(ws_url, ssl=ssl_arg) as ws:
            handshake = await asyncio.wait_for(ws.receive(), timeout=5.0)
            self.assertEqual(handshake.type, aiohttp.WSMsgType.BINARY)
            self.assertEqual(handshake.data, b"\x00")

            t = np.linspace(0, 0.5, int(sample_rate * 0.5), endpoint=False, dtype=np.float32)
            pcm_in = (0.2 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
            for offset in range(0, len(pcm_in), 1920):
                opus_writer.append_pcm(pcm_in[offset : offset + 1920])
                encoded = opus_writer.read_bytes()
                if encoded:
                    await ws.send_bytes(b"\x01" + encoded)
            for _ in range(5):
                encoded = opus_writer.read_bytes()
                if encoded:
                    await ws.send_bytes(b"\x01" + encoded)
                await asyncio.sleep(0.02)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (len(text_pieces) < 2 or audio_frames < 2):
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                self.assertEqual(msg.type, aiohttp.WSMsgType.BINARY)
                if msg.data[0] == 1:
                    audio_frames += 1
                    opus_reader.append_bytes(msg.data[1:])
                elif msg.data[0] == 2:
                    text_pieces.append(msg.data[1:].decode("utf-8"))

            await ws.close()

        decoded = opus_reader.read_pcm()
        self.assertGreaterEqual(len(text_pieces), 2)
        self.assertGreaterEqual(audio_frames, 2)
        self.assertGreater(decoded.shape[-1], 0)

    def test_http_websocket_voice_session(self) -> None:
        self._run_server_smoke(use_ssl=False)

    def test_https_websocket_voice_session(self) -> None:
        self._run_server_smoke(use_ssl=True)


if __name__ == "__main__":
    unittest.main()
