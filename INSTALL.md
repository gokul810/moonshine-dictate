# Installation & Setup

Automated (recommended): `./install.sh` — see [Automatic installation](#automatic-installation).
Manual steps are documented below for any Arch-based Hyprland system.

## Requirements

| Component | Why it's needed |
|---|---|
| Hyprland (Lua config used here) | Compositor; `SUPER+D` push-to-talk binds, layer-shell overlay |
| PipeWire + pipewire-pulse | Microphone routing (PortAudio reaches it via ALSA/Pulse plugins) |
| GTK 3 + gtk-layer-shell + python-gobject | The pill window (layer-shell = overlay that never steals focus). Note: Arch's `gtk-layer-shell` targets GTK3, so the pill is GTK3 — not GTK4 |
| PortAudio | Audio capture backend for `sounddevice` |
| `wtype` | Types the transcript via Wayland virtual-keyboard protocol |
| `wl-clipboard` | Fallback: copies transcript if an app rejects synthetic keys |
| `uv` | Creates the Python venv and installs wheels (system Python is externally managed; also gives us Python-version handling) |
| Nerd Font (any) | The mic glyph in the pill (developed with JetBrainsMono Nerd Font, U+F130) |

## Automatic installation

```bash
./install.sh                 # full install
./install.sh --skip-system-deps
./install.sh --skip-model
MODEL_ARCH=4 ./install.sh    # Small Streaming model instead of Medium
```

The script is idempotent: present packages/venv/model/binds are reused, and `bindings.lua` is backed up (timestamped) before editing.

## Manual installation

### 1. System packages

```bash
sudo pacman -S gtk3 gtk-layer-shell python-gobject portaudio \
  pipewire pipewire-pulse wtype wl-clipboard uv
```

### 2. Python environment

The daemon needs PyPI wheels (`moonshine-voice`, `sounddevice`) that must not go into system Python, plus Arch's GTK bindings — hence a uv venv with `--system-site-packages`:

```bash
mkdir -p ~/.local/share/moonshine-dictation/models
uv venv --system-site-packages ~/.local/share/moonshine-dictation/venv
uv pip install --python ~/.local/share/moonshine-dictation/venv/bin/python \
  moonshine-voice==0.1.6 sounddevice==0.5.6
```

### 3. Install the script

```bash
cp moonshine_dictate.py ~/.local/share/moonshine-dictation/moonshine_dictate.py
# Point the shebang at the venv python (system python lacks the wheels):
sed -i "1s|.*|#!$HOME/.local/share/moonshine-dictation/venv/bin/python|" \
  ~/.local/share/moonshine-dictation/moonshine_dictate.py
chmod +x ~/.local/share/moonshine-dictation/moonshine_dictate.py
ln -sf ~/.local/share/moonshine-dictation/moonshine_dictate.py ~/.local/bin/mdictate
cp md ~/.local/bin/md && chmod +x ~/.local/bin/md
```

### 4. Download the speech model

English streaming models (quantized ONNX, fetched from Moonshine's CDN into the cache below):

| Arch | Model | Params | Download | Notes |
|---|---|---|---|---|
| 5 | Medium Streaming | 245M | ~257 MB | default here, best accuracy |
| 4 | Small Streaming | 123M | ~136 MB | faster, a bit less accurate |
| 2 | Tiny Streaming | 34M | ~35 MB | fastest, most errors |

```bash
MOONSHINE_VOICE_CACHE=~/.local/share/moonshine-dictation/models \
  ~/.local/share/moonshine-dictation/venv/bin/moonshine-voice download \
  --stt --language en --model-arch 5
```

Files land under `models/download.moonshine.ai/model/medium-streaming-en/…`. Pinning the cache inside the project dir prevents cache cleaners from deleting the model. To switch models later: re-download with the other arch number and change `MODEL_ARCH_NAME` in `moonshine_dictate.py` (`"MEDIUM_STREAMING"` / `"SMALL_STREAMING"` / `"TINY_STREAMING"`), then `md quit` and press Super+D again.

### 5. Hyprland keybinds

Append to your `bindings.lua` (requires a `mainMod` variable, as in the default template — otherwise replace it with `SUPER`):

```lua
-- Moonshine dictation: hold SUPER + D to talk, release D to transcribe & type
hl.bind(mainMod .. " + D", hl.dsp.exec_cmd("~/.local/bin/mdictate start"))
hl.bind(mainMod .. " + D", hl.dsp.exec_cmd("~/.local/bin/mdictate stop"), { release = true })
```

Notes learned the hard way:

- The flag is **`release = true`** (not `released`) in Hyprland's Lua API; a wrong name is silently ignored.
- **Release order matters:** release **D first**, then Super. Releasing Super first may miss the combo-release bind.
- Do **not** add a `SUPER_L` release bind — modifier-only binds interfere with Super+D combo matching on Hyprland 0.57. Missed-release recovery is handled by daemon failsafes instead (below).
- Check for conflicts first: `hyprctl binds -j` and grep your config for existing `+ D` binds.

Reload with `hyprctl reload`.

## Usage

- **Dictate:** focus a text field → hold `Super+D` → speak → release `D` → pill shows *Transcribing* → text is typed at the cursor.
- `md quit` stops the daemon and unloads the model from RAM. Next Super+D relaunches it (~2 s load, pill shows "Loading…").
- `md start` begins a listening session from a terminal (end with `md stop`); `md cancel` discards; `md status` shows state.
- Logs: `~/.local/state/moonshine-dictation/moonshine-dictate.log`

## How it works

One Python process is daemon + UI + audio:

1. `mdictate start` (key press) spawns/uses the resident daemon over a Unix socket (`$XDG_RUNTIME_DIR/moonshine-dictate.sock`); the pill (GTK3 layer-shell, bottom-center, keyboard-none so it never steals focus) appears.
2. A sacrificial throwaway mic stream absorbs the device-activation pop, then the real stream opens at 16 kHz. Audio is DC-blocked, RMS-metered for the waveform, and fed live to Moonshine's streaming transcriber.
3. Key release (`mdictate stop`) closes the mic immediately, finalises the transcript (silence-gated so room tone doesn't hallucinate words), hides the pill, and types via `wtype` (fallback `wl-copy`).
4. Failsafes: a stop during model load cancels the pending start; 6 s without voice-level audio auto-stops; 90 s hard cap per utterance; a 20 s watchdog force-hides the pill if finalisation ever hangs.

## Troubleshooting

- **Pill stuck on screen:** wait ~6 s (silence failsafe), tap Super+D, or run `md cancel`. Check the log.
- **Nothing typed:** check the log for `wtype` failures — some apps (password fields, secure inputs) reject virtual-keyboard typing by design; the text is copied to the clipboard instead.
- **Garbled first word:** speak after the pill turns red (mic icon) — the first ~0.4 s after keypress is sacrificial-open + trim time that eats the activation pop.
- **Quiet voice not detected / blocks swallowed:** the silence gate thresholds (`MIN_PEAK_RMS`, `MIN_SPEECH_S`) are constants at the top of `moonshine_dictate.py`; lower them for quiet mics, raise them in noisy rooms.
- **Wrong microphone:** the app uses the PortAudio/PipeWire default input. Set your default source first (`wpctl set-default <id>`, check with `wpctl status`).
- **GTK4 ideas:** Arch's layer-shell typelib is GTK3-only; don't mix Gtk 4.0 and GtkLayerShell in one process (it errors). GTK3 is sufficient for the pill.

## Uninstall

```bash
md quit
rm -f ~/.local/bin/mdictate ~/.local/bin/md
rm -rf ~/.local/share/moonshine-dictation ~/.local/state/moonshine-dictation
# remove the two SUPER + D lines from bindings.lua (or restore its timestamped backup)
```
