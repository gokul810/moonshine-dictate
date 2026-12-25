# Moonshine Hyprland Dictation

Push-to-talk speech dictation for **Hyprland** using [Moonshine Voice](https://github.com/moonshine-ai/moonshine) (on-device, English, streaming). Hold a key, speak, release — a small animated pill shows your voice level, then the transcript is typed into the focused window.

![Dictation pill while listening](screenshot.png)

- **Model:** Moonshine Medium Streaming (English, 245M params, ~257 MB download) — runs real-time on CPU
- **Pill UI:** compact AMOLED-black capsule (GTK3 + layer-shell) with blood-red waveform that reacts to your voice; deep-red pulsing while transcribing
- **Typing:** via `wtype` (Wayland virtual keyboard), `wl-copy` fallback — focus is never stolen by the pill
- **Safety:** mic is open only while the key is held; silence gate, loading-race fix, and auto-stop failsafes mean the pill can never get stuck on screen

## Quick install (EndeavourOS / Arch + Hyprland)

```bash
git clone <your-repo-url> moonshine-hyprland-dictation
cd moonshine-hyprland-dictation
./install.sh
```

Then hold **Super+D**, speak, release **D** (then Super). Full details: [INSTALL.md](INSTALL.md).

## Usage

| Action | How |
|---|---|
| Dictate | Hold `Super+D`, speak, release `D` first |
| Stop daemon / unload model | `md quit` |
| Start from terminal | `md start` (listening session; end with `md stop`) |
| Cancel current utterance | `md cancel` |
| Status | `md status` |

`md` is a short alias for `mdictate`; both support `start | stop | cancel | status | quit`.

First press after boot/reload shows "Loading…" for ~2 s while the model loads into RAM; after that the daemon stays resident (mic closed) until `md quit`.

## License

MIT (see [LICENSE](LICENSE)). Moonshine English models are MIT-licensed by Moonshine AI.
