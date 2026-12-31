<img width="313" height="532" alt="v1 4 0" src="https://github.com/user-attachments/assets/3267fb8d-3737-41d8-9f0f-7deef2f0b6d8" />
# BitCraft Contribution Tracker

DOWNLOAD WINDOWS FILE AT [DOWNLOAD HERE](https://github.com/dadazaza/Live-dungeon-Contribution/releases "Title")


A small in-game overlay for **BitCraft Online** that shows your live damage
contribution against a monster, how far you are from the top loot tier, the
enemy's remaining health, and every player's ranking (yours highlighted).

> **Unofficial fan tool.** Not affiliated with or endorsed by Clockwork Labs or
> BitCraft. It only *reads* public game data through a community relay; it does
> not touch the game client. Use at your own risk and check the game's rules.

#OVERLAY 88 OPACITY

<img width="313" height="532" alt="v1 4 0" src="https://github.com/user-attachments/assets/cec7b9c9-7903-46b1-900f-e130a4fe29da" />


#INITIAL SETTINGS

<img width="344" height="661" alt="image" src="https://github.com/user-attachments/assets/b7e2a607-e55e-46e4-8557-90ac5107bc64" />


## Features

- Live contribution number with a progress bar and a marker for each loot tier
- "N more for top tier" readout, turning green when you reach it
- Enemy HP as totals, plus total damage dealt by everyone
- Live ranking of all players on the monster, your row highlighted
- Player health bars in the ranking: green above 50%, amber below 50%, red at 10% or less,
  and a purple **DEAD** label, so you can see who is going down
- Full final ranking after a kill
- **ATTACK NOW** banner (blue, with a countdown) while the enemy has an armor-reduction buff, and a
  flashing red **RUN!** banner (with a beep) the moment a dangerous combat action such as a ground slam starts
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
   **Lock** makes the overlay click-through; the button turns into a gold **Unlock** button that you click
   to unlock (resting the pointer on it for a second also works).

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

## Enemy alerts (ATTACK NOW / RUN)

<img width="331" height="428" alt="attsks" src="https://github.com/user-attachments/assets/1e4980ce-adf7-4a15-bc74-1d6764f2e0da" />
<img width="1348" height="695" alt="attack" src="https://github.com/user-attachments/assets/1e657995-8e9c-4136-904c-e08d94aa5e2d" />




The tool finds the game's buff and combat-action tables by their structure and shows armor-reduction
buffs and dangerous attacks for the monster you are fighting. What counts is listed in
`%APPDATA%\BitCraftTracker\effects.json` (created on first run, safe to edit):

- `run_actions` - combat actions (ids or names) that trigger the RUN alert
- `run_buffs` - buffs that trigger RUN when they appear on the enemy
- `armor_hints` - buffs / actions known to change armor, as a percentage, for when a description doesn't say
- `names` - id -> name, for buffs/actions whose name the game's tables don't supply
- `run_seconds`, `action_armor_seconds` - how long the banners stay up

The alerts sit in a reserved strip under the enemy health, so the overlay never changes size when one
appears; the overlay turns fully opaque during an alert, and an optional big flashing **RUN!** appears in the
middle of the screen (clicks pass through it and it never takes focus from the game).

The strip lists the enemy's buffs and debuffs by name with seconds left, and shows which tables it is connected
to (for example `buffs: OK (3 rows)   actions: NOT FOUND`). A `fx_report.txt` is saved to the data folder each time
tracking starts (Setup > Open data folder): it lists what was detected and every table that might be the right one.

If alerts don't appear, tick **Log all enemy effects (discovery)** in Setup, fight a boss, and read the
`[fx]` lines in the log (also saved to `fx_capture.txt`): they show which tables were found and every row the enemy produced.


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
- Enemy alerts rely on tables that are detected by structure rather than documented names, and buff
  timers assume the game and your PC clocks roughly agree (otherwise the countdown starts when the
  buff is first seen). Treat the timers as approximate.
- Player health bars are a best effort: a player's maximum health is **estimated** as the
  highest health seen for them this session (so someone first seen already hurt can look
  healthier than they are), and "dead" means health at 0. If the relay has no health data
  for players, the bars show `--`. Untick *Player health bars* in Setup to turn them off.

#Bugs

-Window Resizing automatically
-Trouble Locking and unlocking overlay


## License

Standard MIT license
