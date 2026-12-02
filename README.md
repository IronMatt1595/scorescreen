# Score Screen

A touch-screen scoreboard for Mom: Michigan State and Big Ten games, times and TV channels.
Runs on a Raspberry Pi 5 with the 10.1" Touch Display 2.

- `index.html` – the app (shown full screen in Chromium)
- `server.py` – small helper on the Pi: serves the app, passes score requests to ESPN, Wi-Fi settings, updates
- `setup.sh` – installer
- `version.json` – the current version number and notes

## Install on the Pi
```
curl -fsSL https://raw.githubusercontent.com/IronMatt1595/scorescreen/main/setup.sh -o setup.sh && bash setup.sh
sudo reboot
```

## Updating
Push new files here and change the `version` in `version.json`. The screen picks it up from
**Settings → Updates** (or by itself overnight, if that's turned on). The previous version is kept,
and **Go back to the previous version** restores it.
