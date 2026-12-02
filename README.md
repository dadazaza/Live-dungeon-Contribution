# BitCraft Contribution Tracker

A small in-game overlay for **BitCraft Online** that shows your live damage
contribution against a monster, how far you are from the top loot tier, the
enemy's remaining health, and every player's ranking (yours highlighted).

> **Unofficial fan tool.** Not affiliated with or endorsed by Clockwork Labs or
> BitCraft. It only *reads* public game data through a community relay; it does
> not touch the game client. Use at your own risk and check the game's rules.

#OVERLAY 88 OPACITY

<img width="331" height="311" alt="image" src="https://github.com/user-attachments/assets/d3b832c8-df4f-4774-ae68-2426f12e9868" />

#INITIAL SETTINGS

<img width="344" height="661" alt="image" src="https://github.com/user-attachments/assets/b7e2a607-e55e-46e4-8557-90ac5107bc64" />


## Features

- Live contribution number with a progress bar and a marker for each loot tier
- "N more for top tier" readout, turning green when you reach it
- Enemy HP as totals, plus total damage dealt by everyone
- Live ranking of all players on the monster, your row highlighted
- Full final ranking after a kill
- Pick any character by name; the region fills in automatically (and can be changed)
- Frameless, semi-transparent, always-on-top overlay: drag it anywhere, change
  opacity and text size, optional click-through "Lock" mode (Windows)

## Download and run

Grab `BitCraftTracker.exe` from the [Releases](../../releases) page and run it.

- Windows may show "Windows protected your PC" because the exe is not
  code-signed: click **More info** then **Run anyway**. The full source is in this
  repository if you would rather read it or run it yourself.
- Run the game in **borderless / windowed** mode. Overlays cannot draw on top of
  true exclusive fullscreen.

## How to use

1. Type a character name and press **Find** (or just press **Start**).
2. Pick your character from the list. Its region fills in; change it if needed.
3. Press **Start**. The window turns into the overlay.
4. Go fight. Right-click the overlay or press **Setup** to come back to settings.
   **Lock** makes the overlay click-through; rest the mouse on its header for
   about a second to unlock it.

Settings are saved in `%APPDATA%\BitCraftTracker\settings.json`.

## Run from source

Requires Python 3.9+ (with tkinter, included in the python.org Windows installer).

```
pip install -r requirements.txt
python bitcraft_overlay.py
```

## Build the exe yourself

Double-click `build.bat` (it installs PyInstaller and builds `dist\BitCraftTracker.exe`).
Pushing a tag such as `v1.0.0` also builds and publishes it automatically through
GitHub Actions (`.github/workflows/release.yml`).

## Command-line tools

`bitcraft_discover.py` is the engine behind the overlay and has a few extra commands:

```
python bitcraft_discover.py schema                  # list tables related to contribution/loot
python bitcraft_discover.py tiers --item "name"     # which monsters/tiers can drop an item
python bitcraft_discover.py track --name YOURNAME   # live tracking in the terminal
python bitcraft_discover.py track --player player_id
debug mode
python bitcraft_discover.py track --name YOURNAME --debug
```

## How it works
<img width="322" height="523" alt="image" src="https://github.com/user-attachments/assets/f1b84257-1e1e-426a-ae2a-f70e2337d861" />
<img width="320" height="294" alt="image" src="https://github.com/user-attachments/assets/79fc0c5b-b47f-415b-8351-7ec684599db9" />

## How it works

The tool connects to the community-run [BitCraft relay](https://relay.bitcraftsync.app/)
(a read-only SpacetimeDB mirror) and subscribes to a handful of public tables:
`contribution_state` (live contribution), `enemy_state` / `enemy_desc` (which
monster), `health_state` (enemy health), `contribution_loot_desc` / `item_list_desc`
(loot tiers and drops) and `player_username_state` (names). It makes one
connection per region and reconnects on its own if it drops. Thanks to the relay's
maintainers for making this data available.

## Known limits

- Depends on the third-party relay being online and on the game's table layout;
  a game update can break it until the tool is updated.
- Loot-list probabilities are shown as each entry's share of its list; the game's
  exact roll rules have not been verified.
- Click-through (Lock) works on Windows only.

## License

Standard MIT license
