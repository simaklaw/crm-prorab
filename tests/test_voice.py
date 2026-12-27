"""Тесты голосового движка (faster-whisper основной, whisper.cpp запасной).

Покрывает:
- статус без установленного пакета: движок не выбран, причины объясняют, что делать;
- статус с пакетом: available=True, engine="faster-whisper";
- живую расшифровку русской фразы (пропускается, если пакета нет);
- отказ без входа (401).

Запуск: python -B -m unittest tests.test_voice -v
Живая проверка требует: pip install faster-whisper, ffmpeg, сеть для первой загрузки модели.
"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HAS_FW = importlib.util.find_spec("faster_whisper") is not None
HAS_FFMPEG = subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0


def start_server(db, port):
    proc = subprocess.Popen(
        [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
         "--port", str(port), "--db", str(db)],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=1) as r:
                if r.status == 200:
                    return proc, base
        except Exception:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("сервер не поднялся")


class VoiceStatusUnitTest(unittest.TestCase):
    def test_status_shape(self):
        import server
        st = server.voice_status()
        for key in ("available", "engine", "faster_whisper_installed",
                    "faster_whisper_model", "whisper_cpp_available",
                    "ffmpeg_found", "reasons"):
            self.assertIn(key, st)
        if st["faster_whisper_installed"] and st["ffmpeg_found"]:
            self.assertTrue(st["available"])
            self.assertEqual(st["engine"], "faster-whisper")
        elif not st["available"]:
            self.assertTrue(st["reasons"], "без движка статус обязан объяснить причины")

    def test_check_whisper_cli(self):
        proc = subprocess.run([sys.executable, "-B", "server.py", "--check-whisper"],
                              cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertIn("Расшифровка", proc.stdout)
        if HAS_FW and HAS_FFMPEG:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        else:
            self.assertIn(proc.returncode, (0, 1))


@unittest.skipUnless(HAS_FW and HAS_FFMPEG, "нужны faster-whisper и ffmpeg")
class VoiceLiveTest(unittest.TestCase):
    """Живая расшифровка: синтез русской фразы -> webm -> HTTP -> текст."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_voice_")
        cls.db = Path(cls.tmp) / "voice.sqlite3"
        cls.proc, cls.base = start_server(cls.db, 8891)
        # Тестовое аудио: системный TTS может отсутствовать — тогда тест честно пропускаем.
        cls.audio = Path(cls.tmp) / "phrase.webm"
        cls._make_audio()

    @classmethod
    def _make_audio(cls):
        phrase = "Из пятидесяти сделали сорок пять, второй этаж готов."
        # edge-tts (если установлен)
        edge = subprocess.run([sys.executable, "-m", "edge_tts", "--version"],
                              capture_output=True)
        if edge.returncode == 0:
            mp3 = Path(cls.tmp) / "phrase.mp3"
            r = subprocess.run([sys.executable, "-m", "edge_tts", "--voice", "ru-RU-SvetlanaNeural",
                                "--text", phrase, "--write-media", str(mp3)],
                               capture_output=True, timeout=120)
            if r.returncode == 0 and mp3.is_file():
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(mp3),
                                "-c:a", "libopus", "-b:a", "32k", str(cls.audio)],
                               check=True, capture_output=True, timeout=60)
                return
        # espeak-ng как запасной вариант
        r = subprocess.run(["espeak-ng", "-v", "ru", "-w", str(Path(cls.tmp) / "phrase.wav"), phrase],
                           capture_output=True)
        if r.returncode == 0:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i",
                            str(Path(cls.tmp) / "phrase.wav"),
                            "-c:a", "libopus", "-b:a", "32k", str(cls.audio)],
                           check=True, capture_output=True, timeout=60)
            return
        raise unittest.SkipTest("нет TTS (edge-tts/espeak-ng) для тестового аудио")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    def _login_cookie(self):
        body = json.dumps({"username": "prorab", "password": "prorab123"}).encode()
        req = urllib.request.Request(self.base + "/api/login", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.headers["Set-Cookie"].split(";")[0]

    def test_live_transcription_russian(self):
        cookie = self._login_cookie()
        audio = self.audio.read_bytes()
        req = urllib.request.Request(self.base + "/api/transcribe", data=audio, method="POST",
                                     headers={"Content-Type": "application/octet-stream",
                                              "Cookie": cookie})
        with urllib.request.urlopen(req, timeout=300) as r:
            data = json.loads(r.read().decode())
        self.assertEqual(data["engine"], "faster-whisper")
        text = data["text"].lower()
        self.assertIn("45", text, f"ожидалось число 45 в расшифровке: {data['text']!r}")
        self.assertIn("этаж", text, f"ожидалось слово «этаж»: {data['text']!r}")

    def test_transcribe_requires_login(self):
        audio = self.audio.read_bytes()
        req = urllib.request.Request(self.base + "/api/transcribe", data=audio, method="POST",
                                     headers={"Content-Type": "application/octet-stream"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=30)
        self.assertEqual(cm.exception.code, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
