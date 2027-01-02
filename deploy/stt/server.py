#!/usr/bin/env python3
"""Speech to text on our own processor: Telegram's TinyASR behind the same HTTP call Groq has.

POST /v1/audio/transcriptions  multipart: file, language (uk|ru|en, optional), response_format (json|text|verbose_json)
GET  /health
It is the last step of the cascades (Groq, Cloudflare, then this): weaker than large Whisper, but it has no quota, costs
about 0.2 processor seconds per second of sound on S2 and 120 MB of memory, and the sound does not leave the server.
`server.py --file voice.ogg [lang]` prints one transcript without the server.
"""
import ctypes as C
import email.parser
import email.policy
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LIB = os.environ.get("TINYASR_LIB", "/opt/tinyasr/libtinyasr.so")
MODELS = os.environ.get("TINYASR_MODELS", "/opt/tinyasr/models")
LANGS = os.environ.get("TINYASR_LANGS", "uk,ru,en")
THREADS = int(os.environ.get("TINYASR_THREADS", "4"))
PARALLEL = int(os.environ.get("TINYASR_PARALLEL", "2"))      # recordings at once, the others wait
WAIT_S = int(os.environ.get("TINYASR_WAIT_S", "60"))         # shorter than any caller waits: no work for one who has left
MAX_BYTES = int(os.environ.get("TINYASR_MAX_MB", "200")) * 1024 * 1024
MAX_S = int(os.environ.get("TINYASR_MAX_S", "3600"))         # an hour is 230 MB of samples: longer sound comes in pieces
FORMATS = "ogg,mp3,mov,wav,flac,matroska,webm,aac,amr,caf,aiff"
RATE = 16000
STEP_S = 30                                                  # seconds of sound handed over at a time
PAUSE_S = 0.9                                                # a pause that ends a segment
SEGMENT_S = 20
LANGUAGE_S = 180                                             # seconds heard to tell the language
SURE = 0.2                                                   # our speech scores 0.58 and more, Spanish or Polish under 0.02: no text beats a made-up one


class BadSound(ValueError):
    """The file has no sound we can read, or speech in a language this model has not."""


class Engine:
    def __init__(self):
        lib = self.lib = C.CDLL(LIB)
        floats, err = C.POINTER(C.c_float), (C.c_char_p, C.c_size_t)
        for name, result, args in (
                ("tinyasr_version", C.c_uint32, ()),
                ("tinyasr_load_file", C.c_void_p, (C.c_char_p, C.c_char_p, *err)),
                ("tinyasr_set_threads", None, (C.c_void_p, C.c_uint32)),
                ("tinyasr_file_new", C.c_void_p, (C.c_void_p, C.c_char_p, C.c_uint32, *err)),
                ("tinyasr_file_push", None, (C.c_void_p, floats, C.c_size_t)),
                ("tinyasr_file_finish", None, (C.c_void_p,)),
                ("tinyasr_file_next", C.c_char_p, (C.c_void_p,)),
                ("tinyasr_file_free", None, (C.c_void_p,)),
                ("tinylid_load", C.c_void_p, (C.c_char_p, C.c_size_t)),
                ("tinylid_set_vad", C.c_int32, (C.c_void_p, C.c_char_p, C.c_size_t)),
                ("tinylid_detect", C.c_int32, (C.c_void_p, floats, C.c_size_t, C.c_char_p, C.c_char_p, C.c_size_t, floats))):
            call = getattr(lib, name)
            call.restype, call.argtypes = result, args
        why = C.create_string_buffer(512)
        vad = f"{MODELS}/silero_vad.onnx"
        self.model = lib.tinyasr_load_file(f"{MODELS}/en-ru-uk.tzf".encode(), vad.encode(), why, 512)
        if not self.model:
            raise RuntimeError(f"TinyASR did not load: {why.value.decode()}")
        lib.tinyasr_set_threads(self.model, THREADS)
        with open(f"{MODELS}/tinylid.bin", "rb") as lid, open(vad, "rb") as ear:
            lid, ear = lid.read(), ear.read()
        self.lid = lib.tinylid_load(lid, len(lid))
        if not self.lid or lib.tinylid_set_vad(self.lid, ear, len(ear)) != 0:
            raise RuntimeError("TinyASR language detector did not load")

    def language(self, sound):
        """(code, probability); ("", 0) when nobody speaks."""
        code, sure = C.create_string_buffer(32), C.c_float()
        heard = self.lib.tinylid_detect(self.lid, sound, len(sound), LANGS.encode(), code, 32, C.byref(sure))
        return (code.value.decode(), round(sure.value, 3)) if heard == 1 else ("", 0.0)

    def words(self, sound, language):
        why = C.create_string_buffer(512)
        task = self.lib.tinyasr_file_new(self.model, language.encode(), 0, why, 512)
        if not task:
            raise ValueError(why.value.decode())
        found = []
        try:
            def drain():
                while (ready := self.lib.tinyasr_file_next(task)) is not None:
                    found.extend(json.loads(ready))
            step = STEP_S * RATE
            for start in range(0, len(sound), step):
                piece = (C.c_float * min(step, len(sound) - start)).from_buffer(sound, start * 4)
                self.lib.tinyasr_file_push(task, piece, len(piece))
                drain()
            self.lib.tinyasr_file_finish(task)
            drain()
        finally:
            self.lib.tinyasr_file_free(task)
        return [w for w in found if w["text"].strip()]


def decode(path):
    """16 kHz mono floats of any file ffmpeg reads. The file comes from strangers: sound containers only, never a playlist or an address."""
    done = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe", "-format_whitelist", FORMATS,
                           "-i", path, "-vn", "-t", str(MAX_S + 1), "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"], capture_output=True, timeout=600)
    if done.returncode < 0:                                  # killed halfway: half a recording must not pass for the whole one
        raise RuntimeError(f"ffmpeg was stopped by signal {-done.returncode}")
    raw = bytearray(done.stdout[:len(done.stdout) // 4 * 4])
    if not raw:
        raise BadSound(done.stderr.decode(errors="replace").strip()[-200:] or "no sound in the file")
    if len(raw) > MAX_S * RATE * 4:
        raise BadSound(f"longer than {MAX_S} seconds: send it in pieces")
    return (C.c_float * (len(raw) // 4)).from_buffer(raw)


def joined(words):
    text = ""
    for word in words:
        text += word["text"] if word.get("join") or not text else " " + word["text"]
    return re.sub(r"[ \t]+", " ", text).strip()


def segments(words):
    """Lines of speech: a sentence, or what lies between two pauses."""
    rows, now = [], []
    for word in words:
        if now and (word["start"] - now[-1]["end"] > PAUSE_S or word["end"] - now[0]["start"] > SEGMENT_S
                    or (now[-1]["text"][-1] in ".!?…" and now[-1]["end"] - now[0]["start"] > 2)):
            rows.append(now)
            now = []
        now.append(word)
    if now:
        rows.append(now)
    return [{"id": i, "start": r[0]["start"], "end": r[-1]["end"], "text": joined(r)} for i, r in enumerate(rows)]


def transcribe(engine, path, language=""):
    began = time.time()
    sound = decode(path)
    sure = 1.0
    if language not in LANGS.split(","):                     # a language this model has not, or none: listen for it
        language, sure = engine.language((C.c_float * min(len(sound), LANGUAGE_S * RATE)).from_buffer(sound))
        if language and sure < SURE:
            raise BadSound(f"speech in another language, this model knows {LANGS}")
    words = engine.words(sound, language) if language else []
    rows = segments(words)
    return {"task": "transcribe", "model": "tinyasr", "language": language, "language_probability": sure,
            "duration": round(len(sound) / RATE, 2), "text": " ".join(r["text"] for r in rows), "segments": rows,
            "words": [{"word": w["text"], "start": w["start"], "end": w["end"]} for w in words], "took": round(time.time() - began, 2)}


class Handler(BaseHTTPRequestHandler):
    engine, gate, protocol_version = None, threading.BoundedSemaphore(PARALLEL), "HTTP/1.1"

    def answer(self, status, body, kind="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if status != 200:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def fail(self, status, why):
        self.answer(status, {"error": {"message": why}})

    def do_GET(self):
        if self.path == "/health":
            return self.answer(200, {"ok": True, "model": "tinyasr", "version": self.engine.lib.tinyasr_version(), "languages": LANGS.split(",")})
        self.fail(404, "no such page")

    def do_POST(self):
        if self.path.split("?")[0] != "/v1/audio/transcriptions":
            return self.fail(404, "no such page")
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_BYTES:
            return self.fail(413 if size else 411, f"send 1 to {MAX_BYTES} bytes with Content-Length")
        head = f"Content-Type: {self.headers.get('Content-Type', '')}\r\n\r\n".encode()
        form = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + self.rfile.read(size))
        fields = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in form.iter_parts()} if form.is_multipart() else {}
        if not fields.get("file"):
            return self.fail(400, "multipart field `file` is empty")
        said = {k: v.decode(errors="replace").strip() for k, v in fields.items() if k in ("language", "response_format")}
        if not self.gate.acquire(timeout=WAIT_S):
            return self.fail(503, "busy")
        try:
            with tempfile.NamedTemporaryFile() as sound:
                sound.write(fields["file"])
                sound.flush()
                got = transcribe(self.engine, sound.name, said.get("language", "").lower())
        except BadSound as error:                            # asking again will not help
            return self.fail(400, str(error))
        except Exception as error:  # noqa: BLE001 - our own trouble: the caller may ask again
            print(json.dumps({"failed": f"{type(error).__name__}: {error}"[:300]}), flush=True)
            return self.fail(500, type(error).__name__)
        finally:
            self.gate.release()
        print(json.dumps({k: got[k] for k in ("duration", "language", "language_probability", "took")}), flush=True)  # never the text
        kind = said.get("response_format") or "json"
        if kind == "text":
            return self.answer(200, got["text"], "text/plain")
        self.answer(200, got if kind == "verbose_json" else {"text": got["text"]})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    if sys.argv[1:2] == ["--file"]:
        print(json.dumps(transcribe(Engine(), sys.argv[2], (sys.argv[3:] or [""])[0]), ensure_ascii=False))
    else:
        signal.signal(signal.SIGTERM, lambda *_: os._exit(0))  # process 1 has no default handler: `docker stop` waited 10 s
        Handler.engine = Engine()
        ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8000"))), Handler).serve_forever()
