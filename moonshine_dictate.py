#!/usr/bin/env python3
"""Moonshine push-to-talk dictation for Hyprland.

Hold Super+D: pill shows, mic records, waveform reacts to voice.
Release Super+D: audio is transcribed by Moonshine (medium-streaming, en)
and typed into the focused window with wtype (wl-copy fallback).

Usage (usually via the Hyprland binds calling `mdictate`):
    mdictate start | stop | cancel | status | quit
    mdictate --daemon                  run the resident daemon (auto-spawned)
    mdictate --transcribe-file WAV     debug: transcribe a wav, print text
"""
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

# --------------------------------------------------------------------------
# Config (edit here; no config file by design)
# --------------------------------------------------------------------------
PROJECT_DIR = Path.home() / ".local/share/moonshine-dictation"
MODEL_CACHE = PROJECT_DIR / "models"
STATE_DIR = Path.home() / ".local/state/moonshine-dictation"
LOG_FILE = STATE_DIR / "moonshine-dictate.log"
SOCKET_PATH = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "moonshine-dictate.sock"

LANGUAGE = "en"
MODEL_ARCH_NAME = "MEDIUM_STREAMING"  # english, 245M params
SAMPLE_RATE = 16000
BLOCKSIZE = 512            # 32 ms at 16 kHz
BAR_COUNT = 17
MIN_UTTERANCE_S = 0.25     # ignore shorter recordings (accidental taps)
MIN_PEAK_RMS = 0.02        # loudest 32 ms block must exceed this (silence gate)
MIN_SPEECH_S = 0.15        # at least this much audio above the speech level
HEAD_TRIM_S = 0.35         # discard this long after mic open (open-pop transient)
FAILSAFE_SILENCE_S = 6.0   # auto-stop if no voice-level audio for this long
FAILSAFE_MAX_S = 90.0      # hard cap on a single utterance
TRANSCRIBE_WATCHDOG_S = 20.0  # force-hide if finalisation ever hangs
MIN_TRANSCRIBE_DISPLAY_S = 0.7  # keep amber "Transcribing" visible at least this long
MIC_ICON = "\uf130"        # nerd-font microphone (JetBrainsMono Nerd Font)

os.environ.setdefault("MOONSHINE_VOICE_CACHE", str(MODEL_CACHE))

log = logging.getLogger("mdictate")


def setup_logging():
    # Only stderr: the auto-spawned daemon already redirects stderr to the
    # log file, and adding a FileHandler too would duplicate every line.
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stderr)]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def resample(samples, src_rate, dst_rate=SAMPLE_RATE):
    """Linear-interpolation resample of a float32 numpy array (fallback path)."""
    import numpy as np

    if src_rate == dst_rate or len(samples) == 0:
        return samples
    n_out = max(1, int(round(len(samples) * dst_rate / src_rate)))
    xp = np.linspace(0.0, 1.0, n_out) * (len(samples) - 1)
    return np.interp(xp, np.arange(len(samples)), samples).astype(np.float32)


# --------------------------------------------------------------------------
# Client side (fast path: no GTK / moonshine imports)
# --------------------------------------------------------------------------
def send_command(cmd, timeout=3.0):
    """Send one command to the daemon; return its one-line reply or None."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(SOCKET_PATH))
            s.sendall((cmd + "\n").encode())
            data = b""
            while not data.endswith(b"\n") and len(data) < 512:
                chunk = s.recv(512)
                if not chunk:
                    break
                data += chunk
            return data.decode(errors="ignore").strip() or None
    except OSError:
        return None


def ensure_daemon(wait_s=10.0):
    """Spawn the daemon if it isn't answering, then wait until it does."""
    if send_command("status", timeout=1.0) is not None:
        return True
    # Stale socket left by a crashed daemon: clear it before respawn.
    try:
        SOCKET_PATH.unlink()
    except OSError:
        pass
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(LOG_FILE, "ab")
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--daemon"],
        stdin=subprocess.DEVNULL,
        stdout=logf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if send_command("status", timeout=1.0) is not None:
            return True
        time.sleep(0.2)
    return False


# --------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------
class Daemon:
    def __init__(self):
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GLib, Gtk, GtkLayerShell

        self.GLib, self.Gtk, self.GtkLayerShell = GLib, Gtk, GtkLayerShell
        try:
            import cairo

            self.cairo = cairo
        except ImportError:
            self.cairo = None

        self.lock = threading.Lock()
        self.state = "idle"  # idle | listening | transcribing
        self.generation = 0
        self.discarded_gen = -1
        self.recording = False
        self.chunks = []
        self.in_rate = SAMPLE_RATE
        self.stream = None
        self.feeder = None
        self.feed_done = threading.Event()
        self.feed_idx = 0
        self.worker = None
        self.stream_opened_at = 0.0
        self._hp_xp = 0.0  # DC-blocker state (reset per utterance)
        self._hp_yp = 0.0
        self._rec_started_at = 0.0
        self._last_voice_at = 0.0
        self._transcribe_started_at = 0.0
        self.level_queue = queue.Queue(maxsize=300)
        self.levels = deque([0.0] * BAR_COUNT, maxlen=BAR_COUNT)

        self.transcriber = None
        self.model_ready = threading.Event()
        self.model_error = None

        self.np = None
        self.sd = None

        self._build_ui()
        self.server_sock = None
        self.shutting_down = False

    # -- UI ---------------------------------------------------------------
    def _build_ui(self):
        Gtk, GtkLayerShell = self.Gtk, self.GtkLayerShell
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_decorated(False)
        win.set_app_paintable(True)
        win.set_resizable(False)
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.OVERLAY)
        for edge in (
            GtkLayerShell.Edge.BOTTOM,
            GtkLayerShell.Edge.LEFT,
            GtkLayerShell.Edge.RIGHT,
        ):
            GtkLayerShell.set_anchor(win, edge, True)
        GtkLayerShell.set_margin(win, GtkLayerShell.Edge.BOTTOM, 20)
        GtkLayerShell.set_exclusive_zone(win, 0)
        GtkLayerShell.set_namespace(win, "moonshine-pill")
        kb = getattr(GtkLayerShell.KeyboardMode, "NONE", 0)
        try:
            GtkLayerShell.set_keyboard_mode(win, kb)
        except Exception:
            pass
        win.connect("delete-event", lambda *_: True)  # never close via X

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
        box.set_halign(Gtk.Align.CENTER)
        box.get_style_context().add_class("pill")

        self.mic_label = Gtk.Label(label=MIC_ICON)
        self.mic_label.get_style_context().add_class("mic")

        self.drawing = Gtk.DrawingArea()
        self.drawing.set_size_request(132, 26)
        self.drawing.connect("draw", self._on_draw)

        self.status_label = Gtk.Label(label="")
        self.status_label.get_style_context().add_class("status")
        self.status_label.set_width_chars(11)

        box.pack_start(self.mic_label, False, False, 0)
        box.pack_start(self.drawing, False, False, 0)
        box.pack_start(self.status_label, False, False, 0)
        win.add(box)
        self.window = win

        # AMOLED theme: solid black pill (pixels off), blood-red accent.
        css = b"""
        window { background: transparent; }
        .pill {
            background: #000000;
            border: 1px solid rgba(138, 3, 3, 0.65);
            border-radius: 999px;
            padding: 6px 12px;
        }
        .mic {
            font-family: "JetBrainsMono Nerd Font";
            font-size: 14px;
            color: #cccccc;
        }
        .mic.listening { color: #e10600; }
        .mic.transcribing { color: #a31621; }
        .mic.done { color: #ff6b6b; }
        .mic.error { color: #ff0000; }
        .status { font-size: 10px; color: #d9d9d9; }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        Gtk.StyleContext.add_provider_for_screen(
            win.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.GLib.timeout_add(33, self._on_frame)

    def _ui(self, fn, *args):
        """Run fn(*args) on the GTK main thread."""
        self.GLib.idle_add(fn, *args)

    def _set_ui_state(self, state, text=""):
        """GTK thread only."""
        ctx = self.mic_label.get_style_context()
        for cls in ("listening", "transcribing", "done", "error"):
            ctx.remove_class(cls)
        if state in ("listening", "transcribing", "done", "error"):
            ctx.add_class(state)
        self.status_label.set_text(text)
        self.drawing.queue_draw()

    def _show(self, state, text):
        self._ui(self._show_main, state, text)

    def _show_main(self, state, text):
        self._set_ui_state(state, text)
        if not self.window.get_visible():
            self.window.show_all()
        return False

    def _hide(self):
        self._ui(self._hide_main)

    def _hide_main(self):
        self.window.hide()
        return False

    def _on_frame(self):
        """GTK timer: drain audio levels, redraw bars. Returns True to continue."""
        Gtk = self.Gtk
        latest = None
        try:
            while True:
                latest = self.level_queue.get_nowait()
        except queue.Empty:
            pass
        if latest is None:
            new = self.levels[-1] * 0.82 if self.levels else 0.0
        else:
            rms = latest
            new = 0.0 if rms < 0.003 else min(1.0, (rms ** 0.5 - 0.05) * 2.4)
            new = max(new, (self.levels[-1] * 0.75) if self.levels else 0.0)
        self.levels.append(new)
        # Failsafes: never leave the pill/mic stuck on from a missed
        # key-release event (or a hung finalisation).
        now = time.monotonic()
        if latest is not None and latest >= MIN_PEAK_RMS:
            self._last_voice_at = now
        if self.state == "listening" and self._rec_started_at:
            dur = now - self._rec_started_at
            if dur > FAILSAFE_MAX_S or (
                dur > 1.0 and now - self._last_voice_at > FAILSAFE_SILENCE_S
            ):
                log.warning(
                    "failsafe auto-stop after %.1fs (missed key release?)", dur
                )
                self.stop_recording()
        elif self.state == "transcribing" and self._transcribe_started_at:
            if now - self._transcribe_started_at > TRANSCRIBE_WATCHDOG_S:
                log.error("transcribe watchdog fired; forcing idle")
                with self.lock:
                    self.discarded_gen = self.generation
                    self.generation += 1
                    self.state = "idle"
                self._close_stream()
                self._hide()
        if self.window.get_visible():
            self.drawing.queue_draw()
        return True

    def _on_draw(self, _widget, cr):
        width = self.drawing.get_allocated_width()
        height = self.drawing.get_allocated_height()
        mid = height / 2.0
        spacing = width / BAR_COUNT
        t = time.monotonic()
        # Listening = bright blood red; idle/done = dim grey. Transcribing
        # is set per-bar below (mild blood red, pulsing).
        if self.state == "listening":
            cr.set_source_rgb(0.88, 0.02, 0.0)    # bright blood red
        elif self.state != "transcribing":
            cr.set_source_rgb(0.32, 0.32, 0.35)
        if self.cairo is not None:
            cr.set_line_cap(self.cairo.LINE_CAP_ROUND)
            cr.set_line_width(3.5)
        for i, level in enumerate(self.levels):
            if self.state == "transcribing":
                import math

                phase = 0.5 + 0.5 * math.sin(t * 9 - i * 0.7)
                level = 0.25 + 0.2 * phase
                brightness = 0.65 + 0.35 * phase
                # mild blood red, pulsing with the shimmer
                cr.set_source_rgb(0.64 * brightness, 0.03 * brightness, 0.09 * brightness)
            elif self.state != "listening":
                import math

                level = 0.08 + 0.03 * (0.5 + 0.5 * math.sin(t * 2 + i * 0.5))
            half = max(2.0, level * (mid - 3))
            x = spacing * i + spacing / 2.0
            cr.move_to(x, mid - half)
            cr.line_to(x, mid + half)
            cr.stroke()
        return False

    # -- model --------------------------------------------------------------
    def _load_model(self):
        try:
            from moonshine_voice import ModelArch, Transcriber, get_model_for_language

            arch = getattr(ModelArch, MODEL_ARCH_NAME)
            path, _ = get_model_for_language(
                wanted_language=LANGUAGE,
                wanted_model_arch=arch,
                cache_root=MODEL_CACHE,
            )
            self.transcriber = Transcriber(model_path=path, model_arch=arch)
            log.info("model loaded: %s", path)
        except Exception as exc:  # noqa: BLE001 - surface via UI/status
            self.model_error = str(exc)
            log.exception("model load failed")
        finally:
            self.model_ready.set()

    # -- audio ----------------------------------------------------------------
    def _audio_cb(self, indata, _frames, _time, _status):
        # Opening the mic produces a loud low-frequency pop decaying over
        # ~0.3 s; never let it reach the transcriber or the waveform.
        if time.monotonic() - self.stream_opened_at < HEAD_TRIM_S:
            return
        if not self.recording:
            return
        # DC-blocker (one-pole high-pass ~25 Hz): removes the mic-open
        # pop's DC/rumble tail that survives the head trim, without
        # touching speech frequencies. Applied to everything downstream
        # (transcriber chunks, waveform levels, silence gate).
        raw = indata[:, 0]
        data = self.np.empty_like(raw)
        xp, yp = self._hp_xp, self._hp_yp
        for i, xn in enumerate(raw):
            yn = float(xn) - xp + 0.99 * yp
            data[i] = yn
            xp, yp = float(xn), yn
        self._hp_xp, self._hp_yp = xp, yp
        self.chunks.append(data)
        if len(data):
            rms = float(self.np.sqrt(self.np.mean(data * data)))
        else:
            rms = 0.0
        try:
            self.level_queue.put_nowait(rms)
        except queue.Full:
            pass

    def _open_stream(self):
        sd = self.sd
        errors = []
        # Prefer the default input at 16 kHz (PipeWire/Pulse resamples for us).
        try:
            dev = sd.query_devices(kind="input")
            kwargs = dict(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                blocksize=BLOCKSIZE, callback=self._audio_cb, latency="low",
            )
            if dev is not None:
                kwargs["device"] = dev["index"]
            # Sacrificial open: the first stream after the device has been
            # idle produces a huge activation pop. Open a throwaway stream
            # with a null callback, let it absorb the pop, then open the
            # real one (whose remaining blip the head trim + DC-blocker
            # in the callback clean up).
            try:
                s0 = sd.InputStream(
                    samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                    blocksize=BLOCKSIZE, callback=lambda *a: None,
                    device=dev["index"] if dev else None,
                )
                s0.start()
                time.sleep(0.3)
                s0.stop()
                s0.close()
            except Exception:  # noqa: BLE001 - sacrificial step is best-effort
                pass
            stream = sd.InputStream(**kwargs)
            stream.start()
            self.in_rate = SAMPLE_RATE
            self.stream_opened_at = time.monotonic()
            return stream
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
        # Fallback: native rate of the default device, resampled later.
        info = sd.query_devices(kind="input")
        rate = int(info["default_samplerate"])
        stream = sd.InputStream(
            samplerate=rate, channels=1, dtype="float32",
            blocksize=max(64, int(rate * 0.032)),
            callback=self._audio_cb, latency="low",
            device=info["index"] if info else None,
        )
        stream.start()
        self.in_rate = rate
        self.stream_opened_at = time.monotonic()
        log.warning("16 kHz open failed (%s); using native %d Hz", errors, rate)
        return stream

    def _close_stream(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:  # noqa: BLE001
                pass
            self.stream = None

    def _feeder(self):
        """Feed recorded chunks to the streaming transcriber as they arrive."""
        while True:
            while self.feed_idx < len(self.chunks):
                chunk = self.chunks[self.feed_idx]
                self.feed_idx += 1
                try:
                    self.transcriber.add_audio(chunk.tolist(), SAMPLE_RATE)
                except Exception:  # noqa: BLE001
                    log.exception("add_audio failed")
            if self.feed_done.is_set():
                return
            time.sleep(0.02)

    # -- recording lifecycle ---------------------------------------------------
    def start_recording(self):
        with self.lock:
            if self.state != "idle":
                return f"busy:{self.state}"
            worker = self.worker
            # Claim "starting" immediately so a key-release during model
            # load cancels this start instead of being lost.
            self.state = "starting"
            self.generation += 1
            gen = self.generation
        if worker is not None and worker.is_alive():
            worker.join(timeout=10)  # previous utterance still finishing
        self._show("transcribing", "Loading…")
        if not self.model_ready.wait(timeout=30):
            with self.lock:
                if gen == self.generation:
                    self.state = "idle"
            self._hide()
            return "error:model loading timeout"
        with self.lock:
            stale = gen != self.generation
            if not stale:
                if self.model_error or self.transcriber is None:
                    self.state = "idle"
                else:
                    self.state = "listening"
                    self.recording = False
        if stale:
            self._hide()
            log.info("start cancelled while loading (gen %d)", gen)
            return "cancelled"
        if self.model_error or self.transcriber is None:
            self._show("error", "Model error")
            self._schedule_hide(-1, 1200)
            return f"error:{self.model_error}"
        self._rec_started_at = self._last_voice_at = time.monotonic()
        try:
            if self.np is None:
                import numpy as np

                self.np = np
            if self.sd is None:
                import sounddevice as sd

                self.sd = sd
            self.chunks = []
            self._hp_xp = self._hp_yp = 0.0
            self.feed_idx = 0
            self.feed_done.clear()
            # Feeder only makes sense when capturing straight at 16 kHz;
            # decided after _open_stream sets in_rate.
            self.transcriber.start()
            # Mic is opened per utterance and closed on stop/cancel:
            # it is only live while the key is held.
            if self.stream is None:
                self.stream = self._open_stream()
            self.recording = True
            if self.in_rate == SAMPLE_RATE:
                self.feeder = threading.Thread(target=self._feeder, daemon=True)
                self.feeder.start()
            else:
                self.feeder = None
            self.levels = deque([0.0] * BAR_COUNT, maxlen=BAR_COUNT)
            self._show("listening", "Listening")
            log.info("recording started (gen %d, rate %d)", gen, self.in_rate)
            return "recording"
        except Exception as exc:  # noqa: BLE001
            log.exception("start failed")
            self._close_stream()
            with self.lock:
                self.state = "idle"
                self.recording = False
            self._show("error", "Mic error")
            self._schedule_hide(-1, 1200)
            return f"error:{exc}"

    def stop_recording(self):
        cancel_start = False
        with self.lock:
            if self.state == "starting":
                # Key released while the model was still loading: abort
                # the pending start so recording never begins.
                self.discarded_gen = self.generation
                self.generation += 1
                self.state = "idle"
                cancel_start = True
                gen = self.generation
            elif self.state != "listening":
                return f"noop:{self.state}"
            else:
                self.state = "transcribing"
                gen = self.generation
        if cancel_start:
            self._hide()
            return "cancelled"
        self._transcribe_started_at = time.monotonic()
        self.recording = False
        self._close_stream()
        self._show("transcribing", "Transcribing")
        self.worker = threading.Thread(
            target=self._finish, args=(gen, False), daemon=True
        )
        self.worker.start()
        return "transcribing"

    def cancel_recording(self):
        with self.lock:
            if self.state == "idle":
                return "noop:idle"
            gen = self.generation
            self.generation += 1
            self.discarded_gen = gen
            was = self.state
            self.state = "idle"
        self.recording = False
        self._close_stream()
        self._hide()
        if was == "listening":
            self.worker = threading.Thread(
                target=self._finish, args=(gen, True), daemon=True
            )
            self.worker.start()
        log.info("recording cancelled (gen %d)", gen)
        return "cancelled"

    def _finish(self, gen, discard):
        """Drain feeder, finalise transcription, type the text. Worker thread."""
        text = ""
        duration_s = 0.0
        try:
            self.feed_done.set()
            if self.feeder is not None:
                self.feeder.join(timeout=30)
                self.feeder = None
            if self.in_rate != SAMPLE_RATE:
                import numpy as np

                raw = np.concatenate(self.chunks) if self.chunks else np.zeros(0, np.float32)
                audio16 = resample(raw, self.in_rate)
                for i in range(0, len(audio16), SAMPLE_RATE // 10):
                    self.transcriber.add_audio(audio16[i:i + SAMPLE_RATE // 10].tolist(), SAMPLE_RATE)
                duration_s = len(raw) / self.in_rate if self.in_rate else 0.0
            else:
                duration_s = sum(len(c) for c in self.chunks) / SAMPLE_RATE
            transcript = self.transcriber.stop()
            if transcript is not None:
                text = " ".join(
                    line.text.strip()
                    for line in transcript.lines
                    if line.text and line.text.strip()
                ).strip()
            # Silence gate: the streaming model hallucinates short words
            # ("Hello.") from room tone. Only type if the audio actually
            # contained voice-level sound.
            if self.np is not None and self.chunks:
                block_rms = [
                    float(self.np.sqrt(self.np.mean(c * c)))
                    for c in self.chunks if len(c)
                ]
                peak_rms = max(block_rms, default=0.0)
                speech_s = sum(
                    len(c) / self.in_rate
                    for c, r in zip(self.chunks, block_rms) if r >= MIN_PEAK_RMS
                )
                log.info("audio stats: peak_rms=%.4f speech=%.2fs", peak_rms, speech_s)
                if peak_rms < MIN_PEAK_RMS or speech_s < MIN_SPEECH_S:
                    text = ""
        except Exception:  # noqa: BLE001
            log.exception("transcription failed (gen %d)", gen)
        finally:
            self._close_stream()  # idempotent safety net
            self.chunks = []

        if discard or gen == self.discarded_gen:
            with self.lock:
                if self.state == "transcribing":
                    self.state = "idle"
            log.info("discarded transcription (gen %d)", gen)
            return
        # Hold the "Transcribing" state briefly even when decoding
        # finishes fast, otherwise the colour change is just a blink.
        elapsed = (
            time.monotonic() - self._transcribe_started_at
            if self._transcribe_started_at
            else 0.0
        )
        if elapsed < MIN_TRANSCRIBE_DISPLAY_S:
            time.sleep(MIN_TRANSCRIBE_DISPLAY_S - elapsed)
        with self.lock:
            if self.state == "transcribing":
                self.state = "idle"
        if duration_s < MIN_UTTERANCE_S or not text:
            log.info("empty/short utterance %.2fs -> %r", duration_s, text)
            self._hide()
            return
        log.info("transcript (%.2fs): %s", duration_s, text)
        self._show("done", "Done")
        self._schedule_hide(gen, 500)
        time.sleep(0.3)  # let the pill hide and focus settle before typing
        if gen == self.discarded_gen:
            return
        type_text(text)

    def _schedule_hide(self, gen, delay_ms):
        def _cb():
            with self.lock:
                stale = gen != -1 and gen != self.generation and self.state != "idle"
            if not stale:
                self.window.hide()
            return False

        self.GLib.timeout_add(delay_ms, _cb)

    # -- socket server ----------------------------------------------------------
    def _server(self):
        try:
            SOCKET_PATH.unlink()
        except OSError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(SOCKET_PATH))
        srv.listen(16)
        srv.settimeout(0.5)
        self.server_sock = srv
        log.info("listening on %s", SOCKET_PATH)
        while not self.shutting_down:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()
        srv.close()

    def _handle_conn(self, conn):
        try:
            conn.settimeout(35)
            data = conn.recv(1024).decode(errors="ignore").strip().lower()
            if data == "start":
                reply = self.start_recording()
            elif data == "stop":
                reply = self.stop_recording()
            elif data == "cancel":
                reply = self.cancel_recording()
            elif data == "status":
                model = "error" if self.model_error else ("ready" if self.model_ready.is_set() else "loading")
                reply = f"{self.state} model={model}"
            elif data == "quit":
                reply = "bye"
                conn.sendall((reply + "\n").encode())
                self._ui(self._quit_main)
                return
            else:
                reply = "unknown-command"
            conn.sendall((reply + "\n").encode())
        except OSError:
            pass
        finally:
            conn.close()

    def _quit_main(self):
        self.shutting_down = True
        self.Gtk.main_quit()
        return False

    def run(self):
        # Single-instance guard: if something answers on the socket, exit.
        if send_command("status", timeout=0.5) is not None:
            log.error("another mdictate daemon is already running")
            return 2
        threading.Thread(target=self._load_model, daemon=True).start()
        threading.Thread(target=self._server, daemon=True).start()
        try:
            self.Gtk.main()
        finally:
            self.shutting_down = True
            self._close_stream()
            try:
                if self.transcriber is not None:
                    self.transcriber.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                SOCKET_PATH.unlink()
            except OSError:
                pass
        return 0


# --------------------------------------------------------------------------
# Text injection
# --------------------------------------------------------------------------
def type_text(text):
    """Type text into the focused window via wtype; fall back to clipboard."""
    try:
        r = subprocess.run(
            ["wtype", "-"], input=text.encode(), timeout=15,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if r.returncode == 0:
            log.info("typed %d chars via wtype", len(text))
            return True
        log.warning("wtype exited %d; falling back to wl-copy", r.returncode)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("wtype failed (%s); falling back to wl-copy", exc)
    try:
        r = subprocess.run(
            ["wl-copy"], input=text.encode(), timeout=10,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if r.returncode == 0:
            log.info("copied %d chars via wl-copy", len(text))
            return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.error("wl-copy fallback failed: %s", exc)
    return False


# --------------------------------------------------------------------------
# Test mode: transcribe a wav file without daemon/GTK/mic
# --------------------------------------------------------------------------
def transcribe_file(path):
    from moonshine_voice import ModelArch, Transcriber, get_model_for_language, load_wav_file

    arch = getattr(ModelArch, MODEL_ARCH_NAME)
    model_path, _ = get_model_for_language(
        wanted_language=LANGUAGE, wanted_model_arch=arch, cache_root=MODEL_CACHE
    )
    audio, rate = load_wav_file(path)
    import numpy as np

    samples = resample(np.asarray(audio, dtype=np.float32), rate)
    transcriber = Transcriber(model_path=model_path, model_arch=arch)
    try:
        transcriber.start()
        for i in range(0, len(samples), SAMPLE_RATE // 10):
            transcriber.add_audio(samples[i:i + SAMPLE_RATE // 10].tolist(), SAMPLE_RATE)
        transcript = transcriber.stop()
        text = " ".join(
            line.text.strip()
            for line in transcript.lines
            if line.text and line.text.strip()
        ).strip() if transcript else ""
    finally:
        transcriber.close()
    # Second cycle on a fresh transcriber is implicit; also verify restartability
    # is exercised by the daemon path (start/stop per utterance).
    print(text)
    return 0 if text else 1


# --------------------------------------------------------------------------
def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):
        print(__doc__.split("Usage")[1].strip())
        return 0
    cmd = argv[1]
    setup_logging()

    if cmd == "--daemon":
        return Daemon().run()
    if cmd == "--transcribe-file":
        if len(argv) < 3:
            print("usage: mdictate --transcribe-file WAV", file=sys.stderr)
            return 2
        return transcribe_file(argv[2])
    if cmd in ("start", "stop", "cancel", "status", "quit"):
        if cmd == "start" and not ensure_daemon():
            print("mdictate: daemon failed to start (see log)", file=sys.stderr)
            return 1
        # stop/cancel never spawn a daemon: no daemon = nothing to stop.
        reply = send_command(cmd, timeout=35 if cmd == "start" else 5)
        if cmd == "status":
            print(reply if reply is not None else "not running")
            return 0 if reply is not None else 1
        if reply is None and cmd not in ("stop", "cancel"):
            print(f"mdictate: no reply for {cmd}", file=sys.stderr)
            return 1
        return 0
    print(f"mdictate: unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
