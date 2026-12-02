#!/bin/bash
# Score Screen installer for Raspberry Pi 5 + Touch Display 2
# Either put this file next to index.html, server.py and version.json and run:  bash setup.sh
# or run it straight from GitHub (it downloads the latest app itself):
#     curl -fsSL https://raw.githubusercontent.com/IronMatt1595/scorescreen/main/setup.sh -o setup.sh && bash setup.sh
# Safe to run again later to update the app.
set -e

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/scorescreen"

echo "== Score Screen setup =="
REPO="IronMatt1595/scorescreen"
if [ ! -f "$SRC/index.html" ] || [ ! -f "$SRC/server.py" ]; then
  echo "Downloading the latest app from GitHub..."
  SRC="$(mktemp -d)"
  for f in index.html server.py version.json; do
    curl -fsSL "https://raw.githubusercontent.com/$REPO/main/$f" -o "$SRC/$f" || { echo "Couldn't download $f. Check the internet connection."; exit 1; }
  done
fi

# 0. Make sure the Chromium browser is installed (some images ship only Firefox)
if ! command -v chromium >/dev/null && ! command -v chromium-browser >/dev/null; then
  echo "Installing the Chromium browser (a few minutes)..."
  sudo apt update && sudo apt install -y chromium
fi
# Colour emoji font, so the little icons on the buttons show up
if ! fc-list | grep -qi "Noto Color Emoji"; then
  echo "Installing the emoji font..."
  sudo apt install -y fonts-noto-color-emoji
fi

# 1. Copy the app
mkdir -p "$DEST"
cp "$SRC/index.html" "$SRC/server.py" "$DEST/"
[ -f "$SRC/version.json" ] && cp "$SRC/version.json" "$DEST/"
[ -d "$SRC/assets" ] && mkdir -p "$DEST/assets" && cp "$SRC"/assets/* "$DEST/assets/"
echo "App copied to $DEST"

# 2. Launcher: starts the helper, waits for it, then opens the browser full screen
cat > "$DEST/start.sh" <<'EOF'
#!/bin/bash
cd "$HOME/scorescreen"
# Easy updates: if a newer copy of the app was put on the SD card's boot
# partition (scorescreen folder), use it.
for f in index.html server.py version.json; do
  if [ -f "/boot/firmware/scorescreen/$f" ] && [ "/boot/firmware/scorescreen/$f" -nt "$HOME/scorescreen/$f" ]; then
    cp "/boot/firmware/scorescreen/$f" "$HOME/scorescreen/$f"
  fi
done
pkill -f "scorescreen/server.py" 2>/dev/null
python3 "$HOME/scorescreen/server.py" >"$HOME/scorescreen/server.log" 2>&1 &
for i in $(seq 1 30); do
  curl -s -o /dev/null http://localhost:8080 && break
  sleep 1
done
BROWSER=$(command -v chromium || command -v chromium-browser)
if [ -z "$BROWSER" ]; then
  echo "Chromium isn't installed. Run: sudo apt install -y chromium" >&2
  exit 1
fi
# Re-open the browser if it ever closes or crashes
while true; do
  "$BROWSER" --kiosk --noerrdialogs --disable-infobars --no-first-run \
    --disable-session-crashed-bubble --password-store=basic \
    --check-for-update-interval=31536000 --overscroll-history-navigation=0 \
    --disable-pinch http://localhost:8080
  sleep 3
done
EOF
chmod +x "$DEST/start.sh"

# 3. Start it automatically when the desktop starts
mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/scorescreen.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Score Screen
Exec=$DEST/start.sh
X-GNOME-Autostart-enabled=true
EOF
echo "Set to start automatically at power-on"

# 4. Keep the screen from going blank (the app has its own idle mode)
if command -v raspi-config >/dev/null; then
  sudo raspi-config nonint do_blanking 1 || true
  echo "Screen blanking turned off"
fi

# 5. Make sure the Pi's firmware is current (needed for the 10.1\" display)
sudo rpi-eeprom-update -a || true

echo
echo "All set. Restart now with:   sudo reboot"
echo "From now on, updates come over Wi-Fi: Settings > Updates on the screen."
echo "To leave the score screen later: plug in a keyboard, press Ctrl+Alt+T for a terminal,"
echo "then type:   pkill -f start.sh; pkill chromium"
