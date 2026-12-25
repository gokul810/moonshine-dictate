#!/usr/bin/env bash
# Installer for Moonshine Hyprland Dictation (Arch/EndeavourOS + Hyprland).
#
#   ./install.sh                  full install (system deps, venv, model, binds)
#   ./install.sh --skip-system-deps   skip pacman step
#   ./install.sh --skip-model         skip model download (e.g. offline cache)
#   MODEL_ARCH=4 ./install.sh         install Small Streaming instead of Medium
#
# Idempotent: safe to re-run. Existing venv/model/binds are reused, and a
# timestamped backup of bindings.lua is made before any edit.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$HOME/.local/share/moonshine-dictation"
VENV_DIR="$PROJECT_DIR/venv"
MODEL_CACHE="$PROJECT_DIR/models"
BIN_DIR="$HOME/.local/bin"
MODEL_ARCH="${MODEL_ARCH:-5}"
SKIP_SYSTEM_DEPS=0
SKIP_MODEL=0

for arg in "$@"; do
    case "$arg" in
        --skip-system-deps) SKIP_SYSTEM_DEPS=1 ;;
        --skip-model)       SKIP_MODEL=1 ;;
        -h|--help)
            sed -n '2,9p' "${BASH_SOURCE[0]}"
            exit 0
            ;;
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

info() { printf '\033[1;31m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
info "Checking platform"
command -v pacman >/dev/null 2>&1 \
    || die "pacman not found: this installer targets Arch/EndeavourOS. See INSTALL.md for manual setup."
command -v hyprctl >/dev/null 2>&1 \
    || warn "hyprctl not found: Hyprland binds will be written but not reloaded."

# ---------------------------------------------------------------------------
if [ "$SKIP_SYSTEM_DEPS" = 0 ]; then
    info "System packages"
    PKGS=(gtk3 gtk-layer-shell python-gobject portaudio pipewire pipewire-pulse wtype wl-clipboard uv)
    missing=()
    for p in "${PKGS[@]}"; do
        pacman -Q "$p" >/dev/null 2>&1 || missing+=("$p")
    done
    if [ "${#missing[@]}" -eq 0 ]; then
        echo "    all present, nothing to do"
    else
        echo "    installing: ${missing[*]}"
        if [ "$EUID" = 0 ]; then
            pacman -S --needed --noconfirm "${missing[@]}"
        else
            sudo pacman -S --needed --noconfirm "${missing[@]}"
        fi
    fi
else
    info "Skipping system packages (--skip-system-deps)"
fi

# ---------------------------------------------------------------------------
info "Python environment: $VENV_DIR"
mkdir -p "$PROJECT_DIR" "$MODEL_CACHE" "$BIN_DIR"
if [ ! -x "$VENV_DIR/bin/python" ]; then
    # --system-site-packages: reuse Arch's GTK3/layer-shell bindings, so the
    # venv only adds the pip wheels (moonshine-voice, sounddevice).
    uv venv --system-site-packages "$VENV_DIR"
fi
uv pip install --python "$VENV_DIR/bin/python" \
    "moonshine-voice==0.1.6" "sounddevice==0.5.6"

# ---------------------------------------------------------------------------
if [ "$SKIP_MODEL" = 0 ]; then
    info "Speech model (arch $MODEL_ARCH, English) -> $MODEL_CACHE"
    MOONSHINE_VOICE_CACHE="$MODEL_CACHE" \
        "$VENV_DIR/bin/moonshine-voice" download \
        --stt --language en --model-arch "$MODEL_ARCH"
else
    info "Skipping model download (--skip-model)"
fi

# ---------------------------------------------------------------------------
info "Installing commands"
cp "$SCRIPT_DIR/moonshine_dictate.py" "$PROJECT_DIR/moonshine_dictate.py"
sed -i "1s|.*|#!${VENV_DIR}/bin/python|" "$PROJECT_DIR/moonshine_dictate.py"
chmod +x "$PROJECT_DIR/moonshine_dictate.py"
cp "$SCRIPT_DIR/md" "$BIN_DIR/md"
chmod +x "$BIN_DIR/md"
ln -sf "$PROJECT_DIR/moonshine_dictate.py" "$BIN_DIR/mdictate"

# ---------------------------------------------------------------------------
info "Hyprland keybinds (SUPER + D, push-to-talk)"
BINDINGS="${XDG_CONFIG_HOME:-$HOME/.config}/hypr/cfg/bindings.lua"
if [ -f "$BINDINGS" ]; then
    if grep -q "mdictate start" "$BINDINGS"; then
        echo "    already present, skipping"
    else
        backup="${BINDINGS}.bak-$(date +%Y%m%d-%H%M%S)"
        cp "$BINDINGS" "$backup"
        echo "    backup: $backup"
        cat >> "$BINDINGS" <<EOF

-- Moonshine dictation: hold SUPER + D to talk, release D to transcribe & type
hl.bind(mainMod .. " + D", hl.dsp.exec_cmd("$BIN_DIR/mdictate start"))
hl.bind(mainMod .. " + D", hl.dsp.exec_cmd("$BIN_DIR/mdictate stop"), { release = true })
EOF
        echo "    binds appended"
    fi
    if command -v hyprctl >/dev/null 2>&1 && [ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]; then
        hyprctl reload >/dev/null 2>&1 && echo "    Hyprland config reloaded" \
            || warn "hyprctl reload failed; reload manually (or restart Hyprland session)."
    fi
else
    warn "no bindings.lua at $BINDINGS - add the binds manually (see INSTALL.md)."
fi

# ---------------------------------------------------------------------------
info "Smoke test"
"$VENV_DIR/bin/python" -m py_compile "$PROJECT_DIR/moonshine_dictate.py" \
    && echo "    compile OK"
"$VENV_DIR/bin/python" - <<'PY'
import sounddevice as sd
import moonshine_voice
assert sd.query_devices(kind="input"), "no input device"
print(f"    moonshine_voice OK, default input: {sd.query_devices(kind='input')['name']}")
PY

info "Done. Usage:"
cat <<EOF
  Hold SUPER + D, speak, release D first (then SUPER) -> text is typed.
  md quit     stop daemon & unload model (~260 MB RAM)
  md start    start a listening session from the terminal
  md stop     finish & transcribe the current session
  md cancel   discard the current session
  md status   show daemon state
EOF
