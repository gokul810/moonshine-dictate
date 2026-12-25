# Moonshine Hyprland Dictation

Push-to-talk dictation for Hyprland using Moonshine Voice. It runs offline on your CPU.

Hold Super+D and speak. Release D and the text is typed into the focused window. A small pill at the bottom shows your voice while you talk.

![Dictation pill while listening](screenshot.png)

<video src="recording.mp4" controls muted loop playsinline width="720"></video>

## Features

- Medium Streaming English model. Fast on CPU.
- Small black pill with a red waveform.
- The pill never steals focus.
- Microphone is only open while you hold the key.
- Works offline. No account or API key needed.

## Install

```bash
git clone <your-repo-url> moonshine-hyprland-dictation
cd moonshine-hyprland-dictation
./install.sh
```

Then hold **Super+D**, speak, and release **D** first. Full details are in [INSTALL.md](INSTALL.md).

## Commands

- `md quit`: stop the daemon and unload the model
- `md start`: start listening from a terminal
- `md stop`: finish and transcribe
- `md cancel`: cancel current speech
- `md status`: show daemon state

`md` is short for `mdictate`.

First use after a reboot takes about 2 seconds to load the model. Later uses are instant.

## License

MIT. See [LICENSE](LICENSE). Moonshine English models are MIT licensed by Moonshine AI.
