#!/usr/bin/env python3
"""
bitcraft_discover.py  -  step 1 of the BitCraft monster-contribution tracker.

Subcommands (schema, watch, tiers, track):

  schema  Download the table schema for your region from the relay and list
          every table (and its columns) that looks related to damage /
          contribution / enemies / loot. Also saves the full schema to disk
          and tells you whether each table is Public or Private.

  watch   Subscribe to specific tables and print live row changes, so you can
          fight a monster and see which table's numbers move.

Usage:
  python bitcraft_discover.py schema                      # region 14 default
  python bitcraft_discover.py schema --all                # list every table name
  python bitcraft_discover.py schema --keywords boss dungeon
  python bitcraft_discover.py watch --tables enemy_state threat_state

  python bitcraft_discover.py tiers --item "greaves"       # which monsters/tiers drop it
  python bitcraft_discover.py track --name YOURNAME        # live overlay while you fight

Requires: Python 3.9+.   For `watch` only:  pip install websockets

Be kind to the relay: it asks for at most 30 websocket handshakes per minute
per IP, so `watch` opens ONE connection and does not auto-reconnect.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.request
from collections import Counter

__version__ = "1.0.0"

HOST = "relay.bitcraftsync.app"
DEFAULT_REGION = 14  # Evara
DEFAULT_KEYWORDS = [
    "contribution", "damage", "threat", "enemy", "loot",
    "dungeon", "combat", "boss", "health", "attack", "buff",
]


def app_data_dir():
    """Per-user folder for settings and the schema cache. A packaged .exe unpacks
    itself to a temporary folder on every launch, so nothing can live next to it."""
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, "BitCraftTracker")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        path = os.getcwd()
    return path


def region_port(region: int) -> int:
    return 3000 + region


def region_db(region: int) -> str:
    return f"idc-{region}"


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------
def _name(x):
    """SATS-JSON wraps optional names as {"some": "name"}; handle both."""
    if isinstance(x, dict):
        return x.get("some")
    return x


def _type_str(t):
    """Render an algebraic type compactly, e.g. {"U64": []} -> U64."""
    if not isinstance(t, dict) or not t:
        return "?"
    key = next(iter(t))
    val = t[key]
    if key == "Ref":
        return f"ref#{val}"
    if key == "Array":
        return f"Array<{_type_str(val)}>"
    return key


def fetch_schema(region: int) -> dict:
    url = (f"https://{HOST}:{region_port(region)}/v1/database/"
           f"{region_db(region)}/schema?version=9")
    print(f"Fetching {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "bitcraft-contrib-tracker/0.1"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def table_columns(schema: dict, table: dict):
    types = schema.get("typespace", {}).get("types", [])
    ref = table.get("product_type_ref")
    try:
        elements = types[ref]["Product"]["elements"]
    except (TypeError, IndexError, KeyError):
        return []
    return [(_name(e.get("name")) or "?", _type_str(e.get("algebraic_type"))) for e in elements]


def table_access(table: dict) -> str:
    acc = table.get("table_access")
    if isinstance(acc, dict) and acc:
        return next(iter(acc))
    return str(acc) if acc else "?"


def cmd_schema(args):
    schema = fetch_schema(args.region)
    out = schema_path(args.region)
    with open(out, "w") as f:
        json.dump(schema, f)
    print(f"Saved full schema to {out}\n")

    tables = schema.get("tables", [])
    print(f"{len(tables)} tables in {region_db(args.region)}\n")

    if args.all:
        for t in sorted(tables, key=lambda t: t["name"]):
            print(f"  {t['name']:<45} [{table_access(t)}]")
        return

    kws = [k.lower() for k in (args.keywords or DEFAULT_KEYWORDS)]
    hits = []
    for t in tables:
        cols = table_columns(schema, t)
        name_hit = any(k in t["name"].lower() for k in kws)
        col_hit = any(k in c.lower() for c, _ in cols for k in kws)
        if name_hit or col_hit:
            hits.append((t, cols, name_hit))

    hits.sort(key=lambda h: (not h[2], h[0]["name"]))
    print(f"{len(hits)} tables match {kws}\n")
    for t, cols, name_hit in hits:
        marker = "" if name_hit else "  (matched on a column name)"
        print(f"== {t['name']}  [{table_access(t)}]{marker}")
        for cname, ctype in cols:
            print(f"     {cname:<35} {ctype}")
        print()
    print("Tip: 'Private' tables can't be subscribed to from outside the game "
          "client. If the contribution table is Private, we need another approach.")


# --------------------------------------------------------------------------
# watch (experimental: uses SpacetimeDB's JSON websocket protocol)
# --------------------------------------------------------------------------
def _parse_row(row):
    """Rows arrive as JSON text inside the JSON; decode them."""
    if isinstance(row, str):
        try:
            return json.loads(row)
        except ValueError:
            return row
    return row


def _label(row, cols):
    """Turn a positional row into {column: value} when the schema matches."""
    if isinstance(row, list) and cols and len(row) == len(cols):
        return dict(zip(cols, row))
    return row


def _short(v, n=160):
    s = json.dumps(v)
    return s if len(s) <= n else s[:n] + "..."


def _summarise_updates(msg: dict, max_rows: int, colmap: dict, only_player=None):
    """Print named, de-duplicated changes per table."""
    if "InitialSubscription" in msg:
        db_update = msg["InitialSubscription"].get("database_update")
        label = "INITIAL"
    elif "TransactionUpdate" in msg:
        status = msg["TransactionUpdate"].get("status", {})
        db_update = status.get("Committed") or status.get("committed")
        label = "UPDATE "
    else:
        return False
    if not db_update:
        return True

    for tbl in db_update.get("tables", []):
        name = tbl.get("table_name")
        cols = colmap.get(name)
        ins = [_label(_parse_row(r), cols) for u in tbl.get("updates", []) for r in u.get("inserts", [])]
        dele = [_label(_parse_row(r), cols) for u in tbl.get("updates", []) for r in u.get("deletes", [])]
        if only_player is not None:
            def mine(r):
                return (not isinstance(r, dict) or "player_entity_id" not in r
                        or str(r["player_entity_id"]) == str(only_player))
            ins = [r for r in ins if mine(r)]
            dele = [r for r in dele if mine(r)]
        if not (ins or dele):
            continue
        print(f"[{label}] {name}: +{len(ins)} -{len(dele)}")

        key = "entity_id" if cols and "entity_id" in cols else None
        shown = 0
        if key:
            old = {r[key]: r for r in dele if isinstance(r, dict)}
            new = {r[key]: r for r in ins if isinstance(r, dict)}
            for k, n in new.items():
                if shown >= max_rows:
                    break
                if k in old:  # an in-place update: show only what changed
                    diff = {c: f"{_short(old[k][c], 60)} -> {_short(n[c], 60)}"
                            for c in n if n[c] != old[k][c]}
                    print(f"      ~ {key}={k} changed: {diff}")
                else:
                    print(f"      + {_short(n)}")
                shown += 1
            for k, o in old.items():
                if k not in new and shown < max_rows:
                    print(f"      - {_short(o)}")
                    shown += 1
        else:
            for sign, rows in (("+", ins), ("-", dele)):
                for r in rows[:max_rows]:
                    print(f"      {sign} {_short(r)}")
    return True


HP_MAX_PLAYERS = 20     # players whose health bars we request (you + top contributors)
HP_NAMES_WAIT = 3.0     # seconds to let name lookups finish before asking for health
SCHEMA_MAX_AGE = 6 * 3600  # seconds; the game can change tables when it patches


def schema_path(region: int) -> str:
    return os.path.join(app_data_dir(), f"schema_{region_db(region)}.json")


def load_schema(region: int, max_age: float = SCHEMA_MAX_AGE, log=print) -> dict:
    """Saved schema if it is recent, otherwise download a fresh one. If the download
    fails but an older copy exists, use that rather than failing."""
    path = schema_path(region)
    cached, fresh = None, False
    try:
        with open(path) as f:
            cached = json.load(f)
        fresh = (time.time() - os.path.getmtime(path)) < max_age
    except (OSError, ValueError):
        pass
    if cached is not None and fresh:
        return cached
    try:
        schema = fetch_schema(region)
    except Exception as e:
        if cached is not None:
            log(f"[note] could not refresh the game schema ({type(e).__name__}); using the saved copy")
            return cached
        raise
    try:
        with open(path, "w") as f:
            json.dump(schema, f)
    except OSError:
        pass
    return schema


def load_colmap(region: int) -> dict:
    """table name -> [column names]."""
    schema = load_schema(region)
    return {t["name"]: [c for c, _ in table_columns(schema, t)]
            for t in schema.get("tables", [])}


async def cmd_watch_async(args):
    try:
        import websockets
    except ImportError:
        sys.exit("Run: pip install websockets")

    url = (f"wss://{HOST}:{region_port(args.region)}/v1/database/"
           f"{region_db(args.region)}/subscribe?compression=None")
    queries = [f"SELECT * FROM {t}" for t in args.tables]
    colmap = load_colmap(args.region)
    print(f"Connecting to {url}")
    print("Subscribing to:", ", ".join(args.tables))
    print("(Ctrl+C to stop)\n")

    async with websockets.connect(url, subprotocols=["v1.json.spacetimedb"],
                                  max_size=None) as ws:
        if ws.subprotocol != "v1.json.spacetimedb":
            print(f"Server picked subprotocol {ws.subprotocol!r}; JSON may not be supported.")
        await ws.send(json.dumps({"Subscribe": {"query_strings": queries, "request_id": 1}}))
        async for raw in ws:
            if isinstance(raw, bytes):
                print(f"Got a {len(raw)}-byte BINARY frame. The relay is probably "
                      "BSATN-only; JSON mode won't work. Tell Claude and we'll "
                      "switch to a BSATN decoder.")
                return
            msg = json.loads(raw)
            if not _summarise_updates(msg, args.max_rows, colmap, args.player):
                if "IdentityToken" not in msg:  # credential; never print it
                    keys = ", ".join(msg.keys())
                    print(f"[other message] {keys}: {raw[:200]}")


def cmd_watch(args):
    try:
        asyncio.run(cmd_watch_async(args))
    except KeyboardInterrupt:
        print("\nStopped.")


# --------------------------------------------------------------------------
# tiers: which monster drops what at which contribution threshold
# --------------------------------------------------------------------------
def make_decoder(schema):
    """Build decode_row(table, raw_row) that turns SATS-JSON positional arrays
    into named dicts, following the schema's type definitions."""
    types = schema.get("typespace", {}).get("types", [])

    def dec(v, t):
        if not isinstance(t, dict) or not t:
            return v
        kind = next(iter(t))
        a = t[kind]
        if kind == "Ref":
            return dec(v, types[a])
        if kind == "Product":
            els = a.get("elements", [])
            if isinstance(v, list) and len(v) == len(els):
                return {(_name(e.get("name")) or f"f{i}"): dec(x, e.get("algebraic_type"))
                        for i, (x, e) in enumerate(zip(v, els))}
            return v
        if kind == "Sum":
            variants = a.get("variants", [])
            if (isinstance(v, list) and len(v) == 2 and isinstance(v[0], int)
                    and 0 <= v[0] < len(variants)):
                var = variants[v[0]]
                nm = _name(var.get("name")) or str(v[0])
                payload = dec(v[1], var.get("algebraic_type"))
                if payload == {} or payload == [] or payload is None:
                    return nm
                return {nm: payload}
            return v
        if kind == "Array":
            return [dec(x, a) for x in v] if isinstance(v, list) else v
        return v

    def decode_row(table, raw):
        return dec(_parse_row(raw), {"Ref": table["product_type_ref"]})

    return decode_row


def _find_items(obj):
    """Yield every dict that has an 'item_id' key, however deeply nested."""
    if isinstance(obj, dict):
        if "item_id" in obj:
            yield obj
        for v in obj.values():
            yield from _find_items(v)
    elif isinstance(obj, list):
        for x in obj:
            yield from _find_items(x)


def _raw_stacks(obj, prob=None):
    """Fallback for when schema decoding didn't name the fields: spot item stacks
    by their shape [item_id:int, quantity:int, [0|1, []], ...]."""
    if isinstance(obj, list):
        if (len(obj) >= 3 and all(isinstance(x, int) and not isinstance(x, bool) for x in obj[:2])
                and isinstance(obj[2], list) and len(obj[2]) == 2
                and obj[2][0] in (0, 1) and obj[2][1] == []):
            yield obj[0], obj[1], ("Item" if obj[2][0] == 0 else "Cargo"), prob
            return
        p = obj[0] if obj and isinstance(obj[0], float) else prob
        for x in obj:
            yield from _raw_stacks(x, p)
    elif isinstance(obj, dict):
        for x in obj.values():
            yield from _raw_stacks(x, prob)


def _fmt_prob(p):
    if isinstance(p, float) and 0 <= p <= 1:
        return f"{p:.0%}"
    return str(p)


STATIC_TABLES = ["contribution_loot_desc", "enemy_desc", "item_list_desc", "item_desc"]


class StaticData:
    """Lookup helpers over the downloaded static game tables."""

    MAX_DEPTH = 3

    def __init__(self, data: dict):
        self.items = {r["id"]: r for r in data["item_desc"]}
        self.cargo = {r["id"]: r for r in data.get("cargo_desc", [])}
        self.lists = {r["id"]: r for r in data["item_list_desc"]}
        self.enemies = {r["enemy_type"]: r for r in data["enemy_desc"]}
        self.by_enemy = {}
        for r in data["contribution_loot_desc"]:
            self.by_enemy.setdefault(r["enemy_type_id"], []).append(r)
        for rows in self.by_enemy.values():
            rows.sort(key=lambda r: r["minimum_contribution"])

    def enemy_name(self, etype):
        e = self.enemies.get(etype)
        return e["name"] if e else f"enemy type {etype}"

    def _stack_name(self, iid, kind):
        row = (self.cargo if kind == "Cargo" else self.items).get(iid)
        return row.get("name", f"{kind} #{iid}") if row else f"{kind} #{iid}"

    def drops(self, list_id, depth=0):
        """-> (found, note). found = [(name, qty, share, children)].
        share = the entry's weight as a fraction of the list's total weight.
        children = contents of container-style items (items whose item_list_id
        points at another list), so the real gear shows up."""
        lst = self.lists.get(list_id)
        if not lst:
            return [], f"(item list {list_id} not in snapshot)"
        groups = []  # (weight, [(item_id, qty, kind)])
        for poss in lst.get("possibilities", []):
            weight = None
            if isinstance(poss, dict):
                weight = next((v for k, v in poss.items()
                               if "prob" in k.lower() or "chance" in k.lower()), None)
            elif (isinstance(poss, list) and poss and isinstance(poss[0], (int, float))
                  and not isinstance(poss[0], bool)):
                weight = poss[0]
            stacks = []
            for it in _find_items(poss):
                kind = it.get("item_type")
                stacks.append((it.get("item_id"), it.get("quantity"),
                               kind if isinstance(kind, str) else "Item"))
            if not stacks:  # schema decoding didn't name the fields; spot stacks by shape
                stacks = [(i, q, k) for i, q, k, _ in _raw_stacks(poss)]
            groups.append((weight, stacks))
        total = sum(w for w, _ in groups if isinstance(w, (int, float)))
        found = []
        for weight, stacks in groups:
            share = weight / total if isinstance(weight, (int, float)) and total > 0 else None
            for iid, qty, kind in stacks:
                children = []
                if kind == "Item" and depth < self.MAX_DEPTH:
                    sub = self.items.get(iid, {}).get("item_list_id")
                    if sub and sub in self.lists and sub != list_id:
                        children, _ = self.drops(sub, depth + 1)
                found.append((self._stack_name(iid, kind), qty, share, children))
        if not found:
            return [], "raw: " + _short(lst.get("possibilities"), 200)
        return found, lst.get("name")

    def _names(self, found):
        for name, _, _, children in found:
            yield name
            yield from self._names(children)

    def has_item(self, list_id, needle):
        found, _ = self.drops(list_id)
        return any(needle.lower() in n.lower() for n in self._names(found))

    @staticmethod
    def _fmt_share(share):
        return "" if share is None else f" ({share * 100:.3g}%)"

    def _join(self, found, max_items, expand, highlight):
        def hit(entry):
            return bool(highlight) and any(highlight.lower() in n.lower()
                                           for n in self._names([entry]))
        if highlight:
            found = sorted(found, key=lambda e: not hit(e))
        parts = []
        for entry in found[:max_items]:
            name, qty, share, children = entry
            text = f"{qty}x {name}" if qty not in (None, 1) else name
            text += self._fmt_share(share)
            if hit(entry):
                text = "* " + text
            if expand and children:
                text += " -> [" + self._join(children, max_items, expand, highlight) + "]"
            parts.append(text)
        if len(found) > max_items:
            parts.append(f"...+{len(found) - max_items} more")
        return ", ".join(parts)

    def drops_text(self, list_id, max_items=8, expand=False, highlight=None):
        found, note = self.drops(list_id)
        if not found:
            return note
        return self._join(found, max_items, expand, highlight)


def print_tiers(data: dict, enemy_filter=None, item_filter=None, max_items=8, expand=True):
    sd = StaticData(data)
    shown = 0
    order = sorted(sd.by_enemy, key=lambda e: (sd.enemies.get(e, {}).get("tier", 0), e))
    for etype in order:
        ename = sd.enemy_name(etype)
        if enemy_filter and enemy_filter.lower() not in ename.lower():
            continue
        lines = []
        for r in sd.by_enemy[etype]:
            if item_filter and not sd.has_item(r["item_list_id"], item_filter):
                continue
            kind = "weighted" if r["weighted"] else "fixed"
            lines.append(f"   >= {r['minimum_contribution']:<5} [{kind:<8}] "
                         f"{sd.drops_text(r['item_list_id'], max_items, expand, item_filter)}")
        if lines:
            shown += 1
            tier = sd.enemies.get(etype, {}).get("tier", "?")
            print(f"== {ename}  (type {etype}, tier {tier})")
            print("\n".join(lines))
            print()
    if not shown:
        print("Nothing matched your filters.")


async def download_static(region: int, schema: dict, tables: dict, decode_row, log=print,
                          extra=()) -> dict:
    """One snapshot of the static tables over a short-lived connection."""
    try:
        import websockets
    except ImportError:
        sys.exit("Run: pip install websockets")
    missing = [w for w in STATIC_TABLES if w not in tables]
    if missing:
        sys.exit(f"Tables missing from schema: {missing}")
    url = (f"wss://{HOST}:{region_port(region)}/v1/database/"
           f"{region_db(region)}/subscribe?compression=None")
    wanted = (STATIC_TABLES + (["cargo_desc"] if "cargo_desc" in tables else [])
              + [t for t in extra if t and t in tables])
    data = {w: [] for w in wanted}
    log("Downloading static game data (one snapshot, then disconnecting)...")
    async with websockets.connect(url, subprotocols=["v1.json.spacetimedb"],
                                  max_size=None) as ws:
        await ws.send(json.dumps({"Subscribe": {
            "query_strings": [f"SELECT * FROM {w}" for w in wanted],
            "request_id": 1}}))
        async for raw in ws:
            if isinstance(raw, bytes):
                sys.exit("Got a binary frame; JSON mode not supported here.")
            msg = json.loads(raw)
            if "InitialSubscription" in msg:
                dbu = msg["InitialSubscription"].get("database_update") or {}
                for tbl in dbu.get("tables", []):
                    name = tbl.get("table_name")
                    if name in data:
                        for u in tbl.get("updates", []):
                            for r in u.get("inserts", []):
                                data[name].append(decode_row(tables[name], r))
                break
    log(str({k: len(v) for k, v in data.items()}) + "\n")
    return data


async def cmd_tiers_async(args):
    schema = load_schema(args.region)
    tables = {t["name"]: t for t in schema.get("tables", [])}
    decode_row = make_decoder(schema)
    data = await download_static(args.region, schema, tables, decode_row)
    print_tiers(data, args.enemy, args.item, args.max_items, expand=not args.no_expand)


def cmd_tiers(args):
    try:
        asyncio.run(cmd_tiers_async(args))
    except KeyboardInterrupt:
        print("\nStopped.")


# --------------------------------------------------------------------------
# track: live contribution for YOUR player, with tiers and drops
# --------------------------------------------------------------------------
def find_stat_index(schema):
    """Where is max health inside character_stats_state.values? Look for the stat-type
    enum in the schema (e.g. CharacterStatType); a variant's position is its index.
    -> (index of the max-health stat or None, [all stat names found])."""
    types = schema.get("typespace", {}).get("types", [])
    best_names = []
    for t in schema.get("types", []) or []:
        nm = t.get("name", {})
        name = nm.get("name") if isinstance(nm, dict) else str(nm)
        low = (name or "").lower().replace("_", "")
        if not all(word in low for word in ("character", "stat", "type")):
            continue
        try:
            variants = types[t["ty"]]["Sum"]["variants"]
        except (KeyError, IndexError, TypeError):
            continue
        names = [_name(v.get("name")) or f"#{i}" for i, v in enumerate(variants)]
        best_names = best_names or names
        for i, vname in enumerate(names):
            if vname.lower().replace("_", "") == "maxhealth":
                return i, names
    return None, best_names


# --------------------------------------------------------------------------
# enemy effects: armor-reduction buffs and dangerous combat actions
# --------------------------------------------------------------------------
FX_DEFAULTS = {
    "version": 2,
    # Only these buffs are shown and can raise an alert (set "only_tracked" to false to see them all).
    # "alert" is "attack" (green ATTACK! banner: the boss is exposed) or "run" (red RUN! banner).
    # RUN wins when both are active. "text" is just what is displayed. Add "duration" (seconds) to use
    # your own timer instead of the game's.
    "only_tracked": True,
    "tracked_buffs": {
        "1996470085": {"name": "Defenseless", "alert": "attack", "text": "Armor -100%"},
        "522138642": {"name": "Reckless Rage", "alert": "attack", "text": "Armor -50%  Strength +100%"},
        "712226850": {"name": "Ground Smash", "alert": "run", "text": "Strength -50%  Move -50%"},
    },
    "alert_sound": True,
    "loot_wait_seconds": 10,   # how long after a kill to keep watching your inventory for loot
    # advanced / older options (empty by default): alerts from combat actions, extra names, armor hints
    "run_actions": [], "run_buffs": [], "armor_hints": {}, "names": {},
    "run_seconds": 6, "action_armor_seconds": 8,
}


def load_fx_config():
    """effects.json in the data folder. Created with the defaults on first run so you can edit it. A
    file from an older version is kept as effects.json.bak and replaced with the new defaults."""
    cfg = dict(FX_DEFAULTS)
    path = os.path.join(app_data_dir(), "effects.json")
    loaded, exists = None, os.path.exists(path)
    if exists:
        try:
            with open(path) as f:
                loaded = json.load(f)
        except (OSError, ValueError):
            loaded = None
    if isinstance(loaded, dict) and loaded.get("version") == FX_DEFAULTS["version"]:
        cfg.update(loaded)
        return cfg
    try:
        if exists:
            os.replace(path, path + ".bak")
        with open(path, "w") as f:
            json.dump(FX_DEFAULTS, f, indent=2)
    except OSError:
        pass
    return cfg


def _elements(types, ty):
    """Product elements of an algebraic type (following a Ref), or None."""
    if isinstance(ty, dict) and "Ref" in ty:
        try:
            ty = types[ty["Ref"]]
        except (IndexError, TypeError):
            return None
    if isinstance(ty, dict) and "Product" in ty:
        return ty["Product"].get("elements", [])
    return None


FX_ENTITY_COLS = ("entity_id", "owner_entity_id", "attacker_entity_id", "source_entity_id",
                  "caster_entity_id", "enemy_entity_id")
FX_KEYWORDS = ("buff", "combat", "attack", "action", "ability", "status", "effect", "threat", "stun",
               "cast", "skill")


def find_effect_tables(schema):
    """Find the tables that describe enemy buffs and combat actions BY STRUCTURE, since
    their names aren't documented. -> {"live_buffs", "live_action", "buff_desc",
    "action_desc", "candidates"} (None where nothing matched)."""
    types = schema.get("typespace", {}).get("types", [])
    found = {"live_buffs": None, "live_action": None, "live_actions": [], "buff_desc": None,
             "action_desc": None,
             "candidates": [], "buff_tables": []}
    rank = {"buff_desc": 99, "action_desc": 99}   # lower is a better match

    def consider(kind, name, score):
        if score < rank[kind]:
            rank[kind], found[kind] = score, name

    for t in schema.get("tables", []):
        name = t["name"]
        low = name.lower()
        if low.startswith("staged_") or table_access(t) == "Private":
            continue
        els = _elements(types, {"Ref": t.get("product_type_ref")})
        if not els:
            continue
        cols = {_name(e.get("name")): e.get("algebraic_type") for e in els}
        if "buff" in low:
            found["buff_tables"].append(name)
        has_id_name = "id" in cols and any(isinstance(v, dict) and "String" in v for v in cols.values())
        if has_id_name:
            if low == "buff_desc":
                consider("buff_desc", name, 0)
            elif low.endswith("buff_desc") or low.startswith("buff_desc"):
                consider("buff_desc", name, 1)
            elif "buff" in low and "desc" in low and "type" not in low:
                consider("buff_desc", name, 2)
            if low == "combat_action_desc":
                consider("action_desc", name, 0)
            elif low.startswith("combat_action_desc") or low.endswith("combat_action_desc"):
                consider("action_desc", name, 1)
            elif "combat_action" in low and "desc" in low:
                consider("action_desc", name, 2)
        if "desc" in low:
            continue
        ent = next((c for c in FX_ENTITY_COLS if c in cols), None)
        if ent:
            in_name = any(k in low for k in FX_KEYWORDS)
            in_cols = any(k in (c or "").lower() for c in cols for k in FX_KEYWORDS)
            if in_name or in_cols:
                found["candidates"].append((name, ent, 0 if in_name else 1))
        if "entity_id" in cols and not found["live_buffs"]:
            for cname, aty in cols.items():  # one row per entity holding a list of buffs
                inner = _elements(types, aty.get("Array")) if isinstance(aty, dict) else None
                if inner and any(_name(e.get("name")) == "buff_id" for e in inner):
                    names = [_name(e.get("name")) or "" for e in inner]
                    found["live_buffs"] = {
                        "table": name, "mode": "array", "col": cname,
                        "start": next((n for n in names if "start" in n), None),
                        "duration": next((n for n in names if "duration" in n), None)}
                    break
            if not found["live_buffs"] and "buff_id" in cols:  # or one row per buff
                found["live_buffs"] = {
                    "table": name, "mode": "rows", "col": None,
                    "start": next((n for n in cols if n and "start" in n), None),
                    "duration": next((n for n in cols if n and "duration" in n), None)}
        act = next((c for c in cols if c and "combat_action" in c), None)
        if act and ent and "buff" not in low:
            found["live_actions"].append({"table": name, "entity": ent, "action": act})
    # attack timers come first: they appear when an attack STARTS; attack_event reports the hit
    found["live_actions"].sort(key=lambda a: (0 if "timer" in a["table"] and "migrated" not in a["table"]
                                              else 1 if "timer" in a["table"] else 2))
    del found["live_actions"][4:]
    found["live_action"] = found["live_actions"][0] if found["live_actions"] else None
    found["candidates"].sort(key=lambda c: (c[2], c[0]))
    found["candidates"] = [(n, e) for n, e, _ in found["candidates"]]
    return found


def _scalar(v):
    """The number inside a value that may be wrapped as a one-field struct (timestamps)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dict) and len(v) == 1:
        return _scalar(next(iter(v.values())))
    if isinstance(v, list) and len(v) == 1:
        return _scalar(v[0])
    return None


def _to_seconds(raw, is_duration=False):
    """Timestamp/duration -> seconds. Wrapped values say their unit; bare numbers are
    guessed from their size (timestamps) or taken as seconds (durations)."""
    n = _scalar(raw)
    if n is None:
        return None
    unit = next(iter(raw)).lower() if isinstance(raw, dict) and len(raw) == 1 else ""
    if "micros" in unit:
        return n / 1e6
    if "millis" in unit:
        return n / 1e3
    if not is_duration:
        if n > 1e14:
            return n / 1e6
        if n > 1e11:
            return n / 1e3
    return n


_MOD = re.compile(r"(armor|strength)(?:\s+(?:by|of|to))?\W{0,12}?([+-]?\d+(?:\.\d+)?)\s*%"
                  r"|([+-]?\d+(?:\.\d+)?)\s*%\s*(armor|strength)", re.I)


def parse_modifiers(text):
    """'Armor -100%' / 'reduces armor by 50%' / '-50% Armor, Strength 100%' -> {'armor': -50.0, ...}"""
    found = {}
    for m in _MOD.finditer(text or ""):
        stat = (m.group(1) or m.group(4)).lower()
        found.setdefault(stat, float(m.group(2) or m.group(3)))
    for stat, val in list(found.items()):
        if val > 0 and re.search(r"(reduc|decreas|lower|drop|minus)\w*\W+(?:\w+\W+){0,3}?" + stat,
                                 text, re.I):
            found[stat] = -val
    return found


def scan_stats(obj, stat_names, found=None):
    """Structured fallback: find {stat type, value} pairs anywhere inside a decoded row.
    Values like -1.0 / -0.5 are multipliers, so |v| <= 5 is shown as a percentage."""
    found = {} if found is None else found
    wanted = {n.lower() for n in (stat_names or ())} or {"armor", "strength"}
    if isinstance(obj, dict):
        stat = next((v for v in obj.values() if isinstance(v, str) and v.lower() in wanted), None)
        if stat:
            num = obj.get("value")
            if not isinstance(num, (int, float)) or isinstance(num, bool):
                num = next((v for k, v in obj.items() if isinstance(v, (int, float))
                            and not isinstance(v, bool) and k != "id"), None)
            if num is not None:
                found.setdefault(stat.lower(), num * 100 if abs(num) <= 5 else num)
        for v in obj.values():
            scan_stats(v, stat_names, found)
    elif isinstance(obj, list):
        for v in obj:
            scan_stats(v, stat_names, found)
    return found


def _fx_match(entries, ident, name):
    """Is this id/name on a user list (ids or name fragments)?"""
    for e in entries or ():
        if str(e).lstrip("-").isdigit():
            if ident is not None and int(e) == ident:
                return True
        elif name and str(e).lower() in name.lower():
            return True
    return False


class Effects:
    """Follows enemy buffs and combat actions: armor-reduction windows (ATTACK NOW) and
    dangerous attacks (RUN). Pure data handling, so it can be tested offline."""

    def __init__(self, found, tables, decode_row, cfg, out=print, probe=False, stat_names=()):
        self.found, self.tables, self.decode_row = found, tables, decode_row
        self.cfg, self.out, self.probe, self.stat_names = cfg, out, probe, stat_names
        self.only_tracked = bool(cfg.get("only_tracked", True))
        self.tracked = {str(k): v for k, v in (cfg.get("tracked_buffs") or {}).items()
                        if isinstance(v, dict)}
        self._run_event = {}    # (enemy id, buff id) -> number of the RUN alert it started
        self.live_actions = list(found.get("live_actions")
                                 or ([found["live_action"]] if found.get("live_action") else []))
        self.action_info = {}   # combat action id -> {lead_in, buffs: [(buff id, seconds)]}
        self.alias = {}         # buff id -> tracked id of the combat action that puts it on the enemy
        self.alias_seconds = {} # buff id -> how long that action says it lasts
        self.windows = {}       # (enemy id, tracked id) -> alert opened by a combat action
        self.buff_static = {}   # buff id -> {name, text, armor, strength, duration}
        self.action_name = {}   # combat action id -> name
        self.active = {}        # enemy id -> {buff id: {"expires_at", "first_seen"}}
        self.run = {}           # enemy id -> {"name", "id", "event", "expires_at"}
        self.action_armor = {}  # enemy id -> {"pct", "name", "expires_at"}
        self._seen = set()
        self._events = 0
        self.n_buff_rows = 0     # buff entries / rows received for enemies (diagnostics)
        self.n_action_rows = 0   # combat-action rows received for enemies
        self.capture_path = None # discovery mode appends every row it sees to this file

    @staticmethod
    def _row_name(r):
        """The display name inside a decoded description row, whatever the column is called."""
        for key in ("name", "display_name", "title", "label"):
            if isinstance(r.get(key), str) and r[key].strip():
                return r[key].strip()
        desc = r.get("description")   # buff_desc keeps its display name here (it has no name column)
        if isinstance(desc, str) and 0 < len(desc.strip()) <= 60 and "\n" not in desc:
            return desc.strip()
        skip = ("desc", "icon", "asset", "prefab", "address", "tag", "model")
        for key, v in r.items():
            if isinstance(v, str) and v.strip() and not any(w in key.lower() for w in skip):
                return v.strip()
        return None

    def load_static(self, data):
        for kind, table in (("buff", self.found["buff_desc"]), ("action", self.found["action_desc"])):
            if not table:
                if kind == "buff":
                    self.out("[fx] no buff description table found, so buff names can't be looked up; "
                             "tables with 'buff' in the name: "
                             + (", ".join(self.found.get("buff_tables", [])) or "none"))
                continue
            rows = data.get(table, [])
            readable = 0
            for r in rows:
                if not isinstance(r, dict) or "id" not in r:
                    continue
                readable += 1
                name = self._row_name(r)
                if kind == "buff":
                    text = " ".join(v for v in r.values() if isinstance(v, str))
                    mods = parse_modifiers(text) or scan_stats(r, self.stat_names)
                    dur = r.get("duration")
                    self.buff_static[r["id"]] = {
                        "name": name or f"buff {r['id']}", "text": text,
                        "armor": mods.get("armor"), "strength": mods.get("strength"),
                        "duration": dur if isinstance(dur, (int, float)) and not isinstance(dur, bool)
                        and dur > 0 else None}   # seconds; -1 means permanent
                else:
                    self.action_name[r["id"]] = name or f"action {r['id']}"
                    self.action_info[r["id"]] = r
            self.out(f"[fx] {table}: {len(rows)} rows downloaded, {readable} readable"
                     + (f"; first row: {json.dumps(rows[0])[:200]}" if rows and not readable else ""))
        self._link_tracked()

    def _link_tracked(self):
        """For tracked ids that are combat actions: read the wind-up time and the buffs the action
        puts on the enemy (self_buffs), so those buffs count as the same tracked thing."""
        parsed = {aid: self._parse_action(row) for aid, row in self.action_info.items()}
        self.action_info = parsed
        used_elsewhere = {b for aid, info in parsed.items() if str(aid) not in self.tracked
                          for b, _ in info["buffs"]}
        for key, t in self.tracked.items():
            if not key.isdigit():
                continue
            ident = int(key)
            if ident in parsed:
                info = parsed[ident]
                for bid, seconds in info["buffs"]:
                    if bid not in used_elsewhere:     # a buff other attacks also use can't name this one
                        self.alias[bid] = key
                        self.alias_seconds[bid] = seconds
                names = ", ".join((self.buff_static.get(b) or {}).get("name") or str(b)
                                  for b, _ in info["buffs"]) or "none"
                self.out(f"[fx] watching combat action {t.get('name')}: wind-up {info['lead_in']:.1f}s, "
                         f"puts on the enemy: {names}")
            elif ident in self.buff_static:
                self.out(f"[fx] watching buff {t.get('name')}")
            elif self.action_info or self.buff_static:
                self.out(f"[fx] tracked id {key} ({t.get('name')}) is in neither combat_action_desc nor buff_desc")

    def _parse_action(self, row):
        lead = row.get("lead_in_time")
        lead = float(lead) if isinstance(lead, (int, float)) and not isinstance(lead, bool) else 0.0
        if lead > 60:            # milliseconds
            lead /= 1000.0
        buffs = []
        for entry in row.get("self_buffs") or []:
            bid, seconds = None, None
            if isinstance(entry, int):
                bid = entry
            elif isinstance(entry, dict):
                for k, v in entry.items():
                    if "duration" in k.lower():
                        seconds = _scalar(v)
                    elif "buff" in k.lower() and isinstance(_scalar(v), float):
                        bid = int(_scalar(v))
            if bid is None:      # unknown field names: any number that is a known buff id
                stack = [entry]
                while stack and bid is None:
                    item = stack.pop()
                    if isinstance(item, dict):
                        stack.extend(item.values())
                    elif isinstance(item, list):
                        stack.extend(item)
                    elif isinstance(item, int) and item in self.buff_static:
                        bid = item
            if bid is not None:
                if not seconds or seconds <= 0:
                    seconds = (self.buff_static.get(bid) or {}).get("duration")
                buffs.append((bid, seconds))
        return {"lead_in": lead, "buffs": buffs}

    def drop_a_source(self):
        """The relay rejected a subscription: stop watching one extra attack table (keep at least one)."""
        if len(self.live_actions) <= 1:
            return None
        for word in ("migrated", "timer"):
            for la in self.live_actions:
                if word in la["table"]:
                    self.live_actions.remove(la)
                    return la["table"]
        return self.live_actions.pop(0)["table"]

    def _known_name(self, ident):
        return (self.cfg.get("names") or {}).get(str(ident))

    def clear(self):
        for d in (self.active, self.run, self.action_armor, self._run_event, self.windows):
            d.clear()
        self._seen.clear()

    def queries(self, enemy_ids):
        q = []
        for en in enemy_ids:
            lb = self.found["live_buffs"]
            if lb:
                q.append(f"SELECT * FROM {lb['table']} WHERE entity_id = {en}")
            for la in self.live_actions:
                q.append(f"SELECT * FROM {la['table']} WHERE {la['entity']} = {en}")
            if self.probe:
                have = {lb["table"] if lb else None} | {a["table"] for a in self.live_actions}
                q += [f"SELECT * FROM {t} WHERE {c} = {en}" for t, c in self.found["candidates"][:40]
                      if t not in have]
        return q

    # -- what a buff means --------------------------------------------------------
    def buff_info(self, bid):
        """Name, effect text, alert type and duration of a buff. Tracked buffs come from effects.json."""
        key = str(bid) if str(bid) in self.tracked else self.alias.get(bid)
        t = self.tracked.get(key)
        static = self.buff_static.get(bid) or {}
        if t:
            mods = parse_modifiers(t.get("text", ""))
            return {"name": t.get("name") or static.get("name") or f"buff {bid}",
                    "text": t.get("text", ""), "armor": mods.get("armor"),
                    "strength": mods.get("strength"), "alert": t.get("alert"),
                    "duration": (t.get("duration") or self.alias_seconds.get(bid)
                                 or static.get("duration")),
                    "tracked": True, "key": key}
        info = dict(static or {"name": self._known_name(bid) or f"buff {bid}", "text": "",
                              "armor": None, "strength": None})
        for key, pct in self.cfg.get("armor_hints", {}).items():
            if _fx_match([key], bid, info["name"]):
                info["armor"] = float(pct)
                break
        info.update(alert=None, tracked=False)
        info.setdefault("duration", None)
        return info

    # -- live rows ---------------------------------------------------------------------
    def handle(self, tabs, now=None):
        now = time.time() if now is None else now
        lb = self.found["live_buffs"]
        for la in self.live_actions:           # actions first, so a matching buff joins the same alert
            if la["table"] in tabs:
                self._on_actions(la, tabs[la["table"]][0], now)
        if lb and lb["table"] in tabs:
            self._on_buffs(lb, *tabs[lb["table"]], now)
        if self.probe:
            for table, _ in self.found["candidates"]:
                if table in tabs and table in self.tables:
                    for r in tabs[table][0]:
                        d = self.decode_row(self.tables[table], r)
                        self.out(f"[fx] {table}: {json.dumps(d)[:220]}")
                        self._capture(table, d)

    def _capture(self, table, row):
        if not self.capture_path:
            return
        try:
            with open(self.capture_path, "a") as f:
                f.write(f"{time.strftime('%H:%M:%S')}  {table}  {json.dumps(row)}\n")
        except OSError:
            pass

    def _expiry(self, entry, lb, now, static_dur=None):
        start = _to_seconds(entry.get(lb["start"])) if lb.get("start") else None
        dur = _to_seconds(entry.get(lb["duration"]), True) if lb.get("duration") else None
        if (dur is None or dur <= 0) and isinstance(static_dur, (int, float)) and static_dur > 0:
            dur = float(static_dur)                  # the live row has no timer: use the buff's own duration
        if dur is None or dur <= 0 or dur > 6 * 3600:
            return None, True                        # no timer (or a permanent aura)
        if start is not None and abs(start - now) < 600:
            return start + dur, True                 # server time agrees with this PC's clock
        return now + dur, False                      # otherwise count from when we first saw it

    def _on_buffs(self, lb, ins, dele, now):
        rows = [self.decode_row(self.tables[lb["table"]], r) for r in ins]
        gone = [self.decode_row(self.tables[lb["table"]], r) for r in dele]
        self.n_buff_rows += sum(1 for d in rows if isinstance(d, dict))
        seen_now = set()
        for d in rows:
            if not isinstance(d, dict) or "entity_id" not in d:
                continue
            en = d["entity_id"]
            seen_now.add(en)
            entries = d.get(lb["col"]) if lb["mode"] == "array" else [d]
            fresh = {}
            for e in entries or []:
                if isinstance(e, dict) and isinstance(e.get("buff_id"), int):
                    old = self.active.get(en, {}).get(e["buff_id"])
                    exp, trusted = self._expiry(e, lb, now, self.buff_info(e["buff_id"]).get("duration"))
                    if old and not trusted and old["expires_at"] is not None:
                        exp = old["expires_at"]   # keep counting from the first sighting
                    fresh[e["buff_id"]] = {"first_seen": old["first_seen"] if old else now,
                                           "expires_at": exp}
                    if not old:
                        self._buff_appeared(en, e["buff_id"], now)
            if lb["mode"] == "array":
                self.active[en] = fresh
                for k in [k for k in self._run_event if k[0] == en and k[1] not in fresh]:
                    del self._run_event[k]       # that buff has ended
            else:
                self.active.setdefault(en, {}).update(fresh)
        for d in gone:
            if not isinstance(d, dict) or "entity_id" not in d:
                continue
            en = d["entity_id"]
            if lb["mode"] == "array":
                if en not in seen_now:
                    self.active.pop(en, None)
            elif isinstance(d.get("buff_id"), int):
                self.active.get(en, {}).pop(d["buff_id"], None)

    def _buff_appeared(self, en, bid, now):
        info = self.buff_info(bid)
        if self.only_tracked and not info["tracked"]:
            return                                    # not one of the buffs you asked about
        if info["tracked"]:
            self.out(f"[fx] tracked buff: {info['name']} ({info['alert'] or 'info'})")
            if info["alert"] == "run":
                cast = self.windows.get((en, info["key"]))
                if cast and now < cast["dedup_until"]:
                    self._run_event[(en, bid)] = cast["event"]     # same cast we already announced
                else:
                    self._events += 1
                    self._run_event[(en, bid)] = self._events
                    self.out(f"[fx] RUN! {info['name']}")
        else:
            note = f"armor {info['armor']:+g}%" if info["armor"] is not None else "no armor info"
            self.out(f"[fx] enemy buff: {info['name']} (id {bid}), {note}")
            if bid not in self.buff_static and not self._known_name(bid) and ("buff", bid) not in self._seen:
                self._seen.add(("buff", bid))
                self.out(f"[fx] buff id {bid} is not in {self.found['buff_desc'] or 'any description table'}; "
                         f"add it under \"names\" in effects.json to give it a name")
        if _fx_match(self.cfg.get("run_buffs"), bid, info["name"]):
            self._trigger_run(en, bid, info["name"], now)

    def _on_actions(self, la, ins, now):
        for r in ins:
            d = self.decode_row(self.tables[la["table"]], r)
            if not isinstance(d, dict) or la["entity"] not in d:
                continue
            en, aid = d[la["entity"]], d.get(la["action"])
            if not isinstance(aid, int):
                continue
            self.n_action_rows += 1
            name = self.action_name.get(aid) or self._known_name(aid) or f"action {aid}"
            if (en, aid, la["table"]) not in self._seen:
                self._seen.add((en, aid, la["table"]))
                self.out(f"[fx] enemy combat action: {name} (id {aid}) via {la['table']}")
            if str(aid) in self.tracked:
                self._action_alert(en, aid, la["table"], now)
                continue
            if _fx_match(self.cfg.get("run_actions"), aid, name):
                self._trigger_run(en, aid, name, now)
            for key, pct in self.cfg.get("armor_hints", {}).items():
                if _fx_match([key], aid, name) and pct < 0:
                    live = self.action_armor.get(en)
                    if not (live and live["name"] == name and live["expires_at"] > now):
                        self.action_armor[en] = {"pct": float(pct), "name": name,
                                                 "expires_at": now + float(self.cfg["action_armor_seconds"])}
                    break

    def _action_alert(self, en, aid, table, now):
        """A tracked combat action appeared: open its RUN! or ATTACK! window (once per cast)."""
        key = str(aid)
        t = self.tracked[key]
        info = self.action_info.get(aid) or {"lead_in": 0.0, "buffs": []}
        live = self.windows.get((en, key))
        if live and now < live["dedup_until"]:
            return    # the same cast again: another table, the hit itself, or another player being hit
        lead = info["lead_in"]
        if t.get("alert") == "run":
            seconds = t.get("duration") or max(3.0, lead + 1.0)        # until the hit lands
        else:
            timed = [sec for _, sec in info["buffs"] if sec]
            seconds = t.get("duration") or (max(timed) if timed else self.cfg["action_armor_seconds"])
        self._events += 1
        self.windows[(en, key)] = {"aid": aid, "expires_at": now + float(seconds), "event": self._events,
                                   "dedup_until": now + max(4.0, lead + 1.5)}
        self.out(f"[fx] {'RUN!' if t.get('alert') == 'run' else 'ATTACK!'} {t.get('name')} "
                 f"(seen via {table}, {float(seconds):.0f}s)")

    def _trigger_run(self, en, ident, name, now):
        live = self.run.get(en)
        if live and live["id"] == ident and live["expires_at"] > now:
            return  # same attack, still showing
        self._events += 1
        self.run[en] = {"name": name, "id": ident, "event": self._events,
                        "expires_at": now + float(self.cfg.get("run_seconds", 6))}
        self.out(f"[fx] RUN! {name}")

    # -- what the window shows ------------------------------------------------------------
    def snapshot(self, en, now=None):
        now = time.time() if now is None else now
        buffs, attack, runs = [], [], []
        tracked = {}   # tracked id -> {info, exps (from buffs on the enemy), bid}
        for bid, st in self.active.get(en, {}).items():
            exp = st["expires_at"]
            if exp is not None and exp < now - 1:
                continue
            info = self.buff_info(bid)
            if info["tracked"]:
                g = tracked.setdefault(info["key"], {"info": info, "exps": [], "bid": bid})
                g["exps"].append(exp)
            elif not self.only_tracked:
                buffs.append({"id": bid, "name": info["name"], "armor": info["armor"],
                              "strength": info["strength"], "text": info["text"],
                              "alert": None, "expires_at": exp})
                if info["armor"] is not None and info["armor"] < 0:     # older, untracked mode
                    attack.append((info["name"], f"Armor {info['armor']:+g}%", info["armor"], exp))
        for (enemy, key), w in self.windows.items():
            if enemy == en and w["expires_at"] > now and key not in tracked:
                t = self.tracked[key]
                mods = parse_modifiers(t.get("text", ""))
                tracked[key] = {"exps": [], "bid": None, "info": {
                    "name": t.get("name") or key, "text": t.get("text", ""), "alert": t.get("alert"),
                    "armor": mods.get("armor"), "strength": mods.get("strength")}}

        def window(exps):   # a shared countdown only if every one of them has a timer
            return None if any(e is None for e in exps) else max(exps)

        for key, g in tracked.items():
            info, w = g["info"], self.windows.get((en, key))
            buff_exp = window(g["exps"]) if g["exps"] else None
            live = bool(w and w["expires_at"] > now)
            if info["alert"] == "run":
                # RUN! follows the cast (it ends when the hit lands), not a debuff that lingers
                if w is not None:
                    exp = w["expires_at"] if live else buff_exp
                    if live:
                        runs.append((info["name"], key, exp, w["event"]))
                else:
                    exp = buff_exp
                    runs.append((info["name"], key, exp, self._run_event.get((en, g["bid"]), 0)))
            else:
                exp = buff_exp if g["exps"] else w["expires_at"]        # the buff's own timer is best
                if info["alert"] == "attack":
                    attack.append((info["name"], info["text"], info["armor"], exp))
            buffs.append({"id": int(key) if key.isdigit() else key, "name": info["name"],
                          "armor": info["armor"], "strength": info["strength"], "text": info["text"],
                          "alert": info["alert"], "expires_at": exp})

        act = self.action_armor.get(en)
        if act and act["expires_at"] > now:
            attack.append((act["name"], f"Armor {act['pct']:+g}%", act["pct"], act["expires_at"]))
        armor = None
        if attack:
            pcts = [a[2] for a in attack if a[2] is not None]
            armor = {"pct": min(pcts) if pcts else None, "names": [a[0] for a in attack],
                     "text": "  |  ".join(a[1] for a in attack if a[1]),
                     "expires_at": window([a[3] for a in attack])}
        if runs:
            run = {"name": " + ".join(r[0] for r in runs), "id": runs[0][1],
                   "event": max(r[3] for r in runs), "expires_at": window([r[2] for r in runs])}
        else:
            old = self.run.get(en)
            run = dict(old) if old and old["expires_at"] > now else None
        lb = self.found["live_buffs"]
        return {"buffs": buffs, "armor": armor, "run": run,
                "status": {"buffs": lb["table"] if lb else None, "buff_rows": self.n_buff_rows,
                           "actions": self.live_actions[0]["table"] if self.live_actions else None,
                           "action_rows": self.n_action_rows}}


def build_fx_report(schema, found, effects, cfg, static=None, inv=None):
    """A text report of what the enemy-effects detection found, plus every table that might be the
    right one, with its columns. Saved automatically so it can be sent when alerts don't work."""
    lines = ["BitCraft Tracker - enemy effects report", "", "Detection (None = not found):"]
    for key in ("live_buffs", "live_action", "buff_desc", "action_desc"):
        lines.append(f"  {key}: {found.get(key)}")
    lines.append(f"  tables with 'buff' in the name: {found.get('buff_tables')}")
    lines += ["", "Tables that might be related (name or a column mentions "
              + "/".join(FX_KEYWORDS) + "):"]
    rows = []
    for t in schema.get("tables", []):
        name = t["name"]
        if name.lower().startswith("staged_") or table_access(t) == "Private":
            continue
        cols = table_columns(schema, t)
        hay = name.lower() + " " + " ".join(c.lower() for c, _ in cols)
        if any(k in hay for k in FX_KEYWORDS):
            rows.append((0 if any(k in name.lower() for k in FX_KEYWORDS) else 1, name, cols))
    for _, name, cols in sorted(rows)[:90]:
        lines.append(f"  {name}: " + ", ".join(f"{c}:{ty}" for c, ty in cols))
    lines += ["", f"Inventory table used for loot: {inv}", "Tables that might hold loot or inventories ("
              + "/".join(LOOT_KEYWORDS) + "):"]
    loot_rows = []
    for t in schema.get("tables", []):
        name = t["name"]
        if name.lower().startswith("staged_") or table_access(t) == "Private":
            continue
        if any(k in name.lower() for k in LOOT_KEYWORDS):
            loot_rows.append((name, table_columns(schema, t)))
    for name, cols in sorted(loot_rows)[:60]:
        lines.append(f"  {name}: " + ", ".join(f"{c}:{ty}" for c, ty in cols))
    lines += ["", "Ids from effects.json and what the description tables call them:"]
    ids = set()
    for k in (list((cfg.get("names") or {})) + [str(x) for x in cfg.get("run_actions", [])]
              + list(cfg.get("armor_hints", {})) + list(cfg.get("tracked_buffs") or {})):
        if str(k).lstrip("-").isdigit():
            ids.add(int(k))
    for i in sorted(ids):
        b = (effects.buff_static.get(i) or {}).get("name") if effects else None
        a = effects.action_name.get(i) if effects else None
        lines.append(f"  {i}: buff_desc -> {b!r}   combat_action_desc -> {a!r}")
    lines += ["", "Full rows for tracked ids:"]
    for i in sorted(int(k) for k in (cfg.get("tracked_buffs") or {}) if str(k).isdigit()):
        for key in ("action_desc", "buff_desc"):
            for r in (static or {}).get(found.get(key), []) if found.get(key) else []:
                if isinstance(r, dict) and r.get("id") == i:
                    lines.append(f"  {found[key]} {i}: {json.dumps(r)[:1500]}")
    for key in ("buff_desc", "action_desc"):
        table = found.get(key)
        sample = (static or {}).get(table, [])[:2] if table else []
        lines += ["", f"First rows of {table or key + ' (not found)'}:"] + [f"  {json.dumps(r)[:300]}" for r in sample]
    return "\n".join(lines) + "\n"


LOOT_KEYWORDS = ("inventory", "loot", "chest", "drop", "reward", "pocket")


def find_inventory_table(schema):
    """The table holding players' inventories, found by structure: an 'inventory' table with
    an entity_id and an owner column. -> {"table", "owners": [column names]} or None."""
    types = schema.get("typespace", {}).get("types", [])
    best = None
    for t in schema.get("tables", []):
        name = t["name"]
        low = name.lower()
        if low.startswith("staged_") or table_access(t) == "Private" or "inventory" not in low:
            continue
        els = _elements(types, {"Ref": t.get("product_type_ref")})
        cols = {_name(e.get("name")) for e in els or []}
        owners = [c for c in ("player_owner_entity_id", "owner_entity_id") if c in cols]
        if "entity_id" not in cols or not owners:
            continue
        score = 0 if low == "inventory_state" else 1
        if best is None or score < best[0]:
            best = (score, {"table": name, "owners": owners})
    return best[1] if best else None


class Loot:
    """What you gained from a fight, worked out by comparing your inventory (all of it, summed)
    from the moment the fight started with what it holds up to `loot_wait_seconds` after the
    kill. Items you used or moved around don't count; only net gains do."""

    def __init__(self, inv, tables, decode_row, sd, cfg, out=print):
        self.inv, self.tables, self.decode_row, self.sd, self.out = inv, tables, decode_row, sd, out
        self.wait = float(cfg.get("loot_wait_seconds", 10))
        self.reset()

    def reset(self):
        self.rows = {}        # inventory entity id -> Counter of (item id, kind) -> quantity
        self.baseline = None  # your items when the fight started (None: we had no inventory data yet)
        self.until = None     # when the loot window closes (epoch seconds); None = no finished fight
        self.result = None    # the frozen result once the window has closed
        self.label = None

    def queries(self, player_id):
        return [f"SELECT * FROM {self.inv['table']} WHERE {col} = {player_id}"
                for col in self.inv["owners"]]

    def total(self):
        return sum(self.rows.values(), Counter())

    @staticmethod
    def _count(decoded, raw):
        counts = Counter()
        stacks = [(st.get("item_id"), st.get("item_type") if isinstance(st.get("item_type"), str)
                   else "Item", st.get("quantity")) for st in _find_items(decoded)]
        if not stacks:  # the schema didn't name the fields: spot stacks by shape
            stacks = [(i, k, q) for i, q, k, _ in _raw_stacks(_parse_row(raw))]
        for iid, kind, qty in stacks:
            if isinstance(iid, int) and isinstance(qty, (int, float)):
                counts[(iid, kind)] += int(qty)
        return counts

    def handle(self, tabs, now):
        self._freeze_if_due(now)
        table = self.inv["table"]
        if table not in tabs:
            return
        ins, dele = tabs[table]
        t = self.tables[table]
        new = {}
        for r in ins:
            d = self.decode_row(t, r)
            if isinstance(d, dict) and "entity_id" in d:
                new[d["entity_id"]] = self._count(d, r)
        for r in dele:
            d = self.decode_row(t, r)
            if isinstance(d, dict) and d.get("entity_id") not in new:
                self.rows.pop(d.get("entity_id"), None)
        self.rows.update(new)

    def begin(self, now):
        """A fight started: remember what you are carrying."""
        self.baseline = self.total() if self.rows else None
        self.until, self.result, self.label = None, None, None

    def end(self, now, label):
        """The kill: keep watching for loot for a short while."""
        self.until, self.result, self.label = now + self.wait, None, label

    def _delta(self):
        base, cur = self.baseline or Counter(), self.total()
        return {k: v - base.get(k, 0) for k, v in cur.items() if v - base.get(k, 0) > 0}

    def _freeze_if_due(self, now):
        if self.until is not None and self.result is None and now >= self.until:
            self.result = self._delta() if self.baseline is not None else {}
            if self.result:
                self.out("[loot] received: " + ", ".join(f"{q}x {n}" for n, q in self._named(self.result)))

    def _named(self, delta):
        named = [(self.sd._stack_name(iid, kind), qty) for (iid, kind), qty in delta.items()]
        return sorted(named, key=lambda nq: (-nq[1], nq[0]))

    def view(self, now):
        """What the window shows: None until a fight has finished."""
        self._freeze_if_due(now)
        if self.until is None:
            return None
        delta = self.result if self.result is not None else (
            self._delta() if self.baseline is not None else {})
        return {"items": self._named(delta), "until": self.until, "done": self.result is not None,
                "label": self.label,
                "note": None if self.baseline is not None else "no inventory data from before the fight"}


class Tracker:
    """Pure message handler (no network) so it can be tested offline."""

    def __init__(self, sd, tables, decode_row, enemy_state_cols, player_id,
                 item_filter=None, out=print, use_health=True, use_rivals=True,
                 my_name=None, use_names=True, use_player_hp=True,
                 use_stats=True, stat_max_idx=None, effects=None, loot=None):
        self.sd = sd
        self.loot = loot           # what you received from a fight (or None)
        self.effects = effects     # enemy buff / combat action tracking (or None)
        self.tables = tables
        self.decode_row = decode_row
        self.es_cols = enemy_state_cols
        self.player_id = str(player_id)
        self.item_filter = item_filter
        self.out = out
        self.use_health = use_health and "health_state" in tables
        self.use_rivals = use_rivals
        self.use_names = use_names and "player_username_state" in tables
        self.use_player_hp = use_player_hp  # player health bars (needs health_state)
        self.use_stats = use_stats and "character_stats_state" in tables
        self.stat_max_idx = stat_max_idx    # index of the max-health stat in the stats values
        self.stats = {}            # entity id -> list of stat values
        self.stats_health = {}     # entity id -> current health, if the stats table has such a column
        self.stats_seen = set()    # entity ids we received a stats row for
        self.requested_stats = set()
        self._stats_sent = []
        self._stats_offset = 0
        self._stats_reported = None
        self._stats_sampled = False
        self.requested_hp = set()  # player ids whose health we already asked for
        self._hp_sent = []         # player ids (in query order) of the most recent subscription
        self._hp_reported = None   # what the last coverage note said
        self._names_asked_at = 0.0
        self._names_gave_up = set()  # players whose name never came back; stop asking
        self._subs_sent = 0        # subscriptions sent / replies seen (to match replies to requests)
        self._replies_seen = 0
        self._nq = 0
        self._hp_offset = 0        # queries that come before the player-health ones
        self.names = {}        # player id (str) -> username
        self.requested = set() # player ids whose names we already asked for
        if my_name:
            self.names[self.player_id] = my_name
        self.fights = {}       # my contribution row id -> {"enemy": id, "value": float}
        self.enemy_type = {}   # enemy_entity_id -> enemy type (int) or None
        self.health = {}       # enemy_entity_id -> current health
        self.peak_hp = {}      # enemy_entity_id -> highest health seen
        self.rivals = {}       # enemy_entity_id -> {player id (str): contribution}
        self.last_report = {}  # contribution row id -> (value, hp) at the last printed line
        self.drop_level = 0    # 0 = everything, 1 = no player health, 2 = no player names,
                               # 3 = monster identification only
        self.need_resub = False
        self.warned = set()
        self.last_finished = None  # summary of the most recent finished fight (for a GUI)

    @property
    def extras_ok(self):
        return self.drop_level < 3

    def _enemies(self):
        return {f["enemy"] for f in self.fights.values()}

    def _top_rivals(self, en, n=30):
        others = self.rivals.get(en, {})
        return [pid for pid, _ in sorted(others.items(), key=lambda kv: -kv[1])[:n]]

    def _unnamed(self):
        found = set()
        for en in self._enemies():
            found.update(p for p in self._top_rivals(en)
                         if p not in self.names and p not in self._names_gave_up)
        return sorted(found)

    def _request_names(self):
        """True if there are new players whose names we should ask for."""
        if not (self.use_names and self.drop_level < 2):
            return False
        new = [p for p in self._unnamed() if p not in self.requested]
        self.requested.update(new)
        if new:
            self._names_asked_at = time.monotonic()
        return bool(new)

    def _hp_wanted(self):
        return self.use_health and self.use_player_hp and self.drop_level == 0

    def _hp_targets(self):
        """Players whose health bars we show: you first, then the top contributors
        in rank order (so if anything gets cut off it is the lowest-ranked players)."""
        if not self._enemies():
            return []
        order = [self.player_id]
        for en in sorted(self._enemies()):
            for pid in self._top_rivals(en, HP_MAX_PLAYERS):
                if pid not in order:
                    order.append(pid)
        return order[:HP_MAX_PLAYERS]

    def _stats_wanted(self):
        return self.use_stats and self.use_player_hp and self.drop_level == 0

    def _request_stats(self):
        """Ask for character stats for the players we already ask health for, one reply
        later, so each subscription stays small."""
        if not self._stats_wanted() or self._replies_seen < self._subs_sent:
            return False
        new = [p for p in self._hp_targets()
               if p in self.requested_hp and p not in self.requested_stats]
        self.requested_stats.update(new)
        return bool(new)

    def _request_hp(self):
        """True if there are new players whose health we should ask for."""
        if not self._hp_wanted():
            return False
        unnamed = self._unnamed() if (self.use_names and self.drop_level < 2) else []
        if unnamed:
            if time.monotonic() - self._names_asked_at < HP_NAMES_WAIT:
                return False  # let the name lookups finish first; keeps each subscription small
            self._names_gave_up.update(unnamed)  # don't spend query slots on names that never came
        new = [p for p in self._hp_targets() if p not in self.requested_hp]
        self.requested_hp.update(new)
        return bool(new)

    def queries(self):
        q = [f"SELECT * FROM contribution_state WHERE player_entity_id = {self.player_id}"]
        if self.loot and self.extras_ok:
            q.extend(self.loot.queries(self.player_id))   # always on, so we know what you carry before a fight
        for en in sorted(self._enemies()):
            q.append(f"SELECT * FROM enemy_state WHERE entity_id = {en}")
            # extras only once the monster is identified, so naming it never depends on them
            if self.extras_ok and en in self.enemy_type:
                if self.use_health:
                    q.append(f"SELECT * FROM health_state WHERE entity_id = {en}")
                if self.use_rivals:
                    q.append(f"SELECT * FROM contribution_state WHERE enemy_entity_id = {en}")
                if self.effects:
                    q.extend(self.effects.queries([en]))
        self._hp_sent = []
        self._hp_offset = len(q)
        if self._hp_wanted():
            for pid in self._hp_targets():
                if pid in self.requested_hp:
                    q.append(f"SELECT * FROM health_state WHERE entity_id = {pid}")
                    self._hp_sent.append(pid)
        self._stats_sent = []
        self._stats_offset = len(q)
        if self._stats_wanted():
            for pid in self._hp_targets():
                if pid in self.requested_stats:
                    q.append(f"SELECT * FROM character_stats_state WHERE entity_id = {pid}")
                    self._stats_sent.append(pid)
        if self.use_names and self.drop_level < 2:
            for pid in self._unnamed():
                q.append(f"SELECT * FROM player_username_state WHERE entity_id = {pid}")
        self._nq = len(q)
        self._subs_sent += 1
        return q

    def degrade(self) -> bool:
        """Called when the relay rejects our subscription: drop optional queries one
        group at a time (player health, then names, then enemy health and rank)."""
        if self.effects and self.drop_level == 0:
            table = self.effects.drop_a_source()
            if table:
                self.out(f"[note] subscription rejected; retrying without the {table} table")
                return True
        steps = {1: ("player health and stats", self.use_health and self.use_player_hp),
                 2: ("player names", self.use_names),
                 3: ("enemy health, rank and effects (monster identification only)",
                     self.use_health or self.use_rivals)}
        while self.drop_level < 3:
            self.drop_level += 1
            label, active = steps[self.drop_level]
            if active:
                self.out(f"[note] subscription rejected; retrying without {label}")
                return True
        return False

    def handle(self, msg) -> bool:
        """Process one server message. True => a NEW enemy appeared, so the caller
        should re-send the subscription with queries()."""
        if "InitialSubscription" in msg:
            dbu = msg["InitialSubscription"].get("database_update")
        elif "TransactionUpdate" in msg:
            st = msg["TransactionUpdate"].get("status", {})
            if "Failed" in st:
                self.out(f"[transaction failed] {st['Failed']}")
                return False
            dbu = st.get("Committed") or st.get("committed")
        else:
            return False
        if not dbu:
            return False
        before = self._enemies()
        tabs = {}
        for tbl in dbu.get("tables", []):
            ins, dele = tabs.setdefault(tbl.get("table_name"), ([], []))
            for u in tbl.get("updates", []):
                ins += u.get("inserts", [])
                dele += u.get("deletes", [])
        if "player_username_state" in tabs:
            self._on_names(tabs["player_username_state"][0])
        # health first, so a line printed for a hit shows the health after that hit
        if "health_state" in tabs and self.use_health:
            self._on_health(tabs["health_state"][0])
        if "character_stats_state" in tabs and self.use_stats:
            self._on_stats(tabs["character_stats_state"][0])
        if self.effects and self.extras_ok:
            self.effects.handle(tabs)
        if self.loot and self.extras_ok:
            self.loot.handle(tabs, time.time())
        changed = []
        if "enemy_state" in tabs:
            changed += self._on_enemy(tabs["enemy_state"][0])
        if "contribution_state" in tabs:
            changed += self._on_contribution(*tabs["contribution_state"])
        done = set()
        for rid in changed:
            if rid in self.fights and rid not in done:
                done.add(rid)
                self.report(rid)
        if "InitialSubscription" in msg:
            for en in sorted(self._enemies()):
                if en not in self.enemy_type and en not in self.warned:
                    self.warned.add(en)
                    self.out(f"[note] enemy_state returned no row for enemy {en}; cannot "
                             "name this monster (it may not be stored in enemy_state).")
            self._replies_seen += 1
            self._report_hp_coverage()
            self._report_stats_coverage()
        new_names, new_hp = self._request_names(), self._request_hp()  # evaluate all of them
        new_stats = self._request_stats()
        resub = (bool(self._enemies() - before) or self.need_resub
                 or new_names or new_hp or new_stats)
        self.need_resub = False
        return resub

    def sub_failed(self):
        """The relay rejected a subscription: count it as answered."""
        self._replies_seen += 1

    def _report_hp_coverage(self):
        """After the reply to a subscription that asked for player health, say which
        players we have data for. Positions are the query order, so a cut-off at some
        position (a limit on queries) shows up as a run of missing players."""
        if not self._hp_sent or self._replies_seen < self._subs_sent:
            return  # nothing asked, or this reply belongs to an older subscription
        missing = [(self._hp_offset + i, p) for i, p in enumerate(self._hp_sent, 1)
                   if not (p.isdigit() and int(p) in self.health)]
        signature = (len(self._hp_sent), tuple(p for _, p in missing))
        if signature == self._hp_reported:
            return
        self._hp_reported = signature
        have = len(self._hp_sent) - len(missing)
        if not missing:
            self.out(f"[note] player health: data for all {have} tracked players")
            return
        who = ", ".join(f"{self._display(p)} (query #{i})" for i, p in missing[:8])
        if len(missing) > 8:
            who += ", ..."
        self.out(f"[note] player health: data for {have} of {len(self._hp_sent)} tracked players "
                 f"(subscription had {self._nq} queries). No data for: {who}")

    def _on_stats(self, ins):
        t = self.tables["character_stats_state"]
        for r in ins:
            d = self.decode_row(t, r)
            if not isinstance(d, dict) or "entity_id" not in d:
                continue
            eid = d["entity_id"]
            self.stats_seen.add(eid)
            if not self._stats_sampled:  # show the real shape once, for troubleshooting
                self._stats_sampled = True
                self.out("[note] character_stats_state row sample: " + json.dumps(d)[:240])
            values = next((v for v in d.values() if isinstance(v, list) and v
                           and all(isinstance(x, (int, float)) for x in v)), None)
            if values is not None:
                self.stats[eid] = [float(x) for x in values]
            if isinstance(d.get("health"), (int, float)):
                self.stats_health[eid] = float(d["health"])

    def _stat_max(self, eid):
        """Max health from the stats table, or None if we can't tell."""
        values, idx = self.stats.get(eid), self.stat_max_idx
        if values and idx is not None and idx < len(values) and values[idx] > 0:
            return values[idx]
        return None

    def _report_stats_coverage(self):
        if not self._stats_sent or self._replies_seen < self._subs_sent:
            return
        missing = [p for p in self._stats_sent if not (p.isdigit() and int(p) in self.stats_seen)]
        signature = (len(self._stats_sent), len(missing))
        if signature == self._stats_reported:
            return
        self._stats_reported = signature
        have = len(self._stats_sent) - len(missing)
        how = (f"max health = stat #{self.stat_max_idx}" if self.stat_max_idx is not None
               else "max-health stat not identified, so max health is still estimated")
        self.out(f"[note] character stats: data for {have} of {len(self._stats_sent)} "
                 f"tracked players ({how})")

    # -- player_username_state ---------------------------------------------
    def _on_names(self, ins):
        t = self.tables["player_username_state"]
        for r in ins:
            d = self.decode_row(t, r)
            if isinstance(d, dict) and d.get("username"):
                self.names[str(d["entity_id"])] = d["username"]

    def _display(self, pid):
        return self.names.get(pid) or f"player ...{pid[-6:]}"

    # -- health_state ------------------------------------------------------
    def _on_health(self, ins):
        t = self.tables["health_state"]
        for r in ins:
            d = self.decode_row(t, r)
            if isinstance(d, dict) and isinstance(d.get("health"), (int, float)):
                eid = d["entity_id"]
                self.health[eid] = float(d["health"])
                self.peak_hp[eid] = max(self.peak_hp.get(eid, 0.0), float(d["health"]))

    # -- contribution_state ------------------------------------------------
    def _on_contribution(self, ins, dele):
        t = self.tables["contribution_state"]
        new = {d["entity_id"]: d for d in (self.decode_row(t, r) for r in ins)
               if isinstance(d, dict)}
        old = {d["entity_id"]: d for d in (self.decode_row(t, r) for r in dele)
               if isinstance(d, dict)}
        changed = []
        for rid, d in new.items():
            pid, en, val = str(d["player_entity_id"]), d["enemy_entity_id"], float(d["contribution"])
            if pid != self.player_id:
                self.rivals.setdefault(en, {})[pid] = val
                continue
            prev = self.fights.get(rid)
            if prev and prev["value"] == val:
                continue
            if prev is None and not self.fights and self.loot:
                self.loot.begin(time.time())   # a fight starts: remember what you are carrying
            self.fights[rid] = {"enemy": en, "value": val}
            changed.append(rid)
        # a deleted row carries that player's FINAL contribution; record rivals first,
        # then finish my own fight so the summary sees everyone's final numbers
        mine_done = []
        for rid, d in old.items():
            if rid in new:
                continue
            if str(d["player_entity_id"]) != self.player_id:
                self.rivals.setdefault(d["enemy_entity_id"], {})[str(d["player_entity_id"])] = \
                    float(d["contribution"])
            elif rid in self.fights:
                self.fights[rid]["value"] = float(d["contribution"])  # my final value too
                mine_done.append(rid)
        for rid in mine_done:
            self.finish(rid)
        return changed

    # -- enemy_state -------------------------------------------------------
    def _on_enemy(self, ins):
        t = self.tables["enemy_state"]
        changed = []
        for r in ins:
            raw = _parse_row(r)
            dec = self.decode_row(t, r)
            if not (isinstance(raw, list) and isinstance(dec, dict)):
                continue
            eid = dec["entity_id"]
            rv = raw[self.es_cols.index("enemy_type")] if "enemy_type" in self.es_cols else None
            etype = None
            if isinstance(rv, int):
                etype = rv
            elif isinstance(rv, list) and rv and isinstance(rv[0], int):
                etype = rv[0]
            if eid in self.enemy_type and self.enemy_type[eid] == etype:
                continue  # enemy_state rows update constantly; announce only once
            self.enemy_type[eid] = etype
            info = self.sd.enemies.get(etype, {})
            extra = f", max health {info['max_health']}" if "max_health" in info else ""
            if "tier" in info:
                extra += f", monster tier {info['tier']}"
            self.out(f"[identified] enemy {eid}: raw enemy_type={_short(rv, 60)} "
                     f"-> type {etype} = {self.sd.enemy_name(etype)}{extra}")
            self.announce(etype)
            if self.extras_ok and (self.use_health or self.use_rivals):
                self.need_resub = True  # now ask for health / rank too
            changed += [rid for rid, f in self.fights.items() if f["enemy"] == eid]
        return changed

    def announce(self, etype):
        tiers = self.sd.by_enemy.get(etype, [])
        if not tiers:
            self.out("   (no contribution-loot tiers for this enemy type)")
            return
        for r in tiers:
            star = ""
            if self.item_filter and self.sd.has_item(r["item_list_id"], self.item_filter):
                star = f"  <== '{self.item_filter}' can drop here"
            kind = "weighted" if r["weighted"] else "fixed"
            self.out(f"   >= {r['minimum_contribution']:<5} [{kind:<8}] "
                     f"{self.sd.drops_text(r['item_list_id'], 4)}{star}")

    def report(self, rid):
        f = self.fights[rid]
        en, val = f["enemy"], f["value"]
        etype = self.enemy_type.get(en)
        info = self.sd.enemies.get(etype, {}) if etype is not None else {}
        name = self.sd.enemy_name(etype) if etype is not None else f"enemy {en}"
        label = f"{name} (T{info['tier']})" if "tier" in info else name
        tiers = self.sd.by_enemy.get(etype, []) if etype is not None else []
        fixed = [r for r in tiers if not r["weighted"]]
        reached = [r for r in fixed if val >= r["minimum_contribution"]]
        last = self.last_report.get(rid)

        hit = f" ({val - last[0]:+g})" if last and val != last[0] else ""
        parts = [label, f"you {val:g}{hit}"]
        if fixed:
            top = fixed[-1]["minimum_contribution"]
            parts.append(f"tiers {len(reached)}/{len(fixed)}")
            parts.append("TOP TIER REACHED" if val >= top
                         else f"top tier @{top}: need {top - val:g} more")
        if any(r["weighted"] for r in tiers):
            parts.append("weighted loot also applies")

        hp = self.health.get(en)
        if hp is not None:
            mx = max(info.get("max_health") or 0, self.peak_hp.get(en, 0.0))
            seg = f"enemy HP {hp:g}/{mx:g} ({mx - hp:g} dealt by all)" if mx else f"enemy HP {hp:g}"
            if last and last[1] is not None and hp != last[1]:
                seg += f" [HP {hp - last[1]:+g} since last line]"
            parts.append(seg)

        others = self.rivals.get(en, {})
        if others:
            top_pid, best = max(others.items(), key=lambda kv: kv[1])
            top_name = self._display(top_pid)
            rank = 1 + sum(1 for v in others.values() if v > val)
            who = (f"leading, next best {top_name} has {best:g}" if val >= best
                   else f"{top_name} has {best:g}")
            parts.append(f"rank {rank}/{len(others) + 1} ({who})")
        if etype is None:
            parts.append("(enemy not identified yet)")
        self.last_report[rid] = (val, hp)
        self.out(" | ".join(parts))

    def _hp_info(self, pid):
        """-> (fraction of max health, or None if unknown; dead?). Max health comes from
        character_stats_state when we can read it, otherwise it is ESTIMATED as the
        highest health seen for that player."""
        try:
            eid = int(pid)
        except ValueError:
            return None, False
        hp = self.health.get(eid)
        if hp is None:
            hp = self.stats_health.get(eid)  # a 'health' column in the stats table, if any
        if hp is None:
            return None, False
        if hp <= 0:
            return 0.0, True
        mx = self._stat_max(eid)
        if mx is None:
            mx = self.peak_hp.get(eid, 0.0)
        mx = max(mx, hp)
        return min(hp / mx, 1.0), False

    def _board_rows(self, board):
        """{player id: contribution} -> ranked rows
        [{rank, name, value, me, hp_pct, dead}]."""
        ranked = sorted(board.items(), key=lambda kv: -kv[1])
        show_hp = self.use_health and self.use_player_hp
        rows = []
        for pid, v in ranked:
            pct, dead = self._hp_info(pid) if show_hp else (None, False)
            rows.append({"rank": 1 + sum(1 for v2 in board.values() if v2 > v),
                         "name": self._display(pid), "value": v, "me": pid == self.player_id,
                         "hp_pct": pct, "dead": dead})
        return rows

    def finish(self, rid):
        f = self.fights.pop(rid)
        en, mine = f["enemy"], f["value"]
        etype = self.enemy_type.get(en)
        name = self.sd.enemy_name(etype) if etype is not None else f"enemy {en}"

        board = dict(self.rivals.get(en, {}))
        board[self.player_id] = mine
        rows = self._board_rows(board)
        my_rank = next(r["rank"] for r in rows if r["me"])

        self.out(f"== Fight over: {name}")
        width = min(24, max(len(r["name"]) for r in rows))
        for r in rows:
            you = r["me"]
            hp_txt = ("   DEAD" if r["dead"] else
                      f"   hp {r['hp_pct']:.0%}" if r["hp_pct"] is not None else "")
            self.out(f"  {'>>' if you else '  '} {r['rank']:>2}. {r['name']:<{width}}  {r['value']:g}"
                     f"{hp_txt}{'   <== YOU' if you else ''}")
        fixed = ([r["minimum_contribution"] for r in self.sd.by_enemy.get(etype, [])
                  if not r["weighted"]] if etype is not None else [])
        reached = sum(1 for m in fixed if mine >= m)
        top = fixed[-1] if fixed else None
        tier_txt = ""
        if fixed:
            tier_txt = (f" | tiers {reached}/{len(fixed)}, "
                        + ("top tier reached" if mine >= top else f"top tier @{top} NOT reached"))
        self.out(f"   Your contribution: {mine:g} (rank {my_rank} of {len(board)}){tier_txt}\n")
        self.last_finished = {"enemy": name, "value": mine, "my_rank": my_rank,
                              "players": len(board), "board": rows, "fixed": fixed,
                              "top": top, "reached": reached}
        self.last_report.pop(rid, None)
        self.rivals.pop(en, None)
        if not self.fights:  # final contribution deletion: stop following these players
            for d in (self.health, self.peak_hp, self.stats, self.stats_health):
                d.clear()
            self.stats_seen.clear()
            for d in (self.requested, self.requested_hp, self.requested_stats, self._names_gave_up):
                d.clear()
            self._hp_sent, self._stats_sent = [], []
            self._hp_reported = self._stats_reported = None
            if self.effects:
                self.effects.clear()
            if self.loot:
                self.loot.end(time.time(), name)   # keep watching your inventory for loot
            self.need_resub = True  # shrinks the subscription back to your contribution row (+ inventory)

    def reset_live(self):
        """After a reconnect: fights may have changed while offline, so forget live
        state (names and identified enemies are kept)."""
        for d in (self.fights, self.rivals, self.health, self.peak_hp, self.last_report,
                  self.stats, self.stats_health):
            d.clear()
        self.stats_seen.clear()
        self.requested.clear()
        self.requested_hp.clear()
        self.requested_stats.clear()
        self._hp_sent, self._stats_sent = [], []
        self._hp_reported = self._stats_reported = None
        self._subs_sent = self._replies_seen = 0
        self._names_gave_up.clear()
        if self.effects:
            self.effects.clear()
        if self.loot:
            self.loot.reset()

    def snapshot(self):
        """Plain-data view of the current state, safe to hand to a GUI thread."""
        snap = {"fight": None, "finished": self.last_finished,
                "loot": self.loot.view(time.time()) if self.loot else None,
                "loot_available": bool(self.loot)}
        if not self.fights:
            return snap
        rid = next(reversed(self.fights))  # most recently updated fight
        f = self.fights[rid]
        en, val = f["enemy"], f["value"]
        etype = self.enemy_type.get(en)
        info = self.sd.enemies.get(etype, {}) if etype is not None else {}
        tiers = self.sd.by_enemy.get(etype, []) if etype is not None else []
        fixed = [r["minimum_contribution"] for r in tiers if not r["weighted"]]
        hp = self.health.get(en)
        mx = max(info.get("max_health") or 0, self.peak_hp.get(en, 0.0)) if hp is not None else 0
        board = dict(self.rivals.get(en, {}))
        board[self.player_id] = val
        rows = self._board_rows(board)
        snap["fight"] = {
            "enemy": self.sd.enemy_name(etype) if etype is not None else f"enemy {en}",
            "identified": etype is not None, "tier": info.get("tier"),
            "value": val, "fixed": fixed, "top": fixed[-1] if fixed else None,
            "reached": sum(1 for m in fixed if val >= m),
            "weighted": any(r["weighted"] for r in tiers),
            "hp": hp, "max_hp": mx or None,
            "board": rows, "my_rank": next((r["rank"] for r in rows if r["me"]), None),
            "players": len(rows),
            "fx": self.effects.snapshot(en) if self.effects else None,
        }
        return snap


def find_players(name, timeout=30):
    """Look characters up by name through the relay's /player endpoint.
    -> list of dicts (entity_id as str, username, region, signed_in, ...).
    Exact name matches first, then online players, then most recently active."""
    import urllib.parse
    url = f"https://{HOST}/player?name={urllib.parse.quote(name)}"
    req = urllib.request.Request(url, headers={"User-Agent": "bitcraft-contrib-tracker/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        players = json.load(resp)
    players = [p for p in players if isinstance(p, dict) and p.get("entity_id") and p.get("username")]
    for p in players:
        p["entity_id"] = str(p["entity_id"])
    want = name.lower()
    players.sort(key=lambda p: (p["username"].lower() != want,
                                not p.get("signed_in", False),
                                -(p.get("last_active_timestamp") or 0)))
    return players


def resolve_player(args, log=print):
    """-> (entity id as str, username or None)."""
    if args.player:
        if not str(args.player).isdigit():
            sys.exit("--player must be the numeric entity id")
        return str(args.player), (getattr(args, "name", None) or None)
    if not args.name:
        sys.exit("Give --name YOURNAME (or --player ENTITY_ID).")
    players = find_players(args.name)
    exact = [p for p in players if p.get("username", "").lower() == args.name.lower()]
    if len(exact) != 1:
        names = ", ".join(f"{p.get('username')}={p.get('entity_id')}" for p in players[:10])
        sys.exit(f"Could not pick exactly one player named {args.name!r}. Found: {names or 'none'}")
    log(f"Player {exact[0]['username']} = {exact[0]['entity_id']}")
    return str(exact[0]["entity_id"]), exact[0]["username"]


def _debug_summary(msg):
    """One-line summary of a server message. Never prints values from IdentityToken."""
    if "InitialSubscription" in msg:
        dbu, kind = msg["InitialSubscription"].get("database_update") or {}, "Initial"
    elif "TransactionUpdate" in msg:
        st = msg["TransactionUpdate"].get("status", {})
        dbu = st.get("Committed") or st.get("committed") or {}
        kind = "Transaction FAILED" if "Failed" in st else "Transaction"
    else:
        return ", ".join(msg)
    parts = []
    for tbl in dbu.get("tables", []):
        ins = sum(len(u.get("inserts", [])) for u in tbl.get("updates", []))
        dele = sum(len(u.get("deletes", [])) for u in tbl.get("updates", []))
        extra = ""
        if tbl.get("table_name") in ("health_state", "character_stats_state"):
            ids = []
            for u in tbl.get("updates", []):
                for r in u.get("inserts", []):
                    try:
                        row = json.loads(r) if isinstance(r, str) else r
                        ids.append(str(row[0])[-6:])
                    except Exception:
                        pass
            if ids:
                extra = "[" + ",".join(ids[:8]) + ("..." if len(ids) > 8 else "") + "]"
        parts.append(f"{tbl.get('table_name')}(+{ins}/-{dele}){extra}")
    return f"{kind}: " + (", ".join(parts) or "no tables")


async def run_tracker(args, out=print, on_update=None, on_status=None):
    """Follow one player's fights until cancelled.
    out(text) gets log lines; on_update(tracker) runs after every handled message;
    on_status(text) gets short connection states. Reconnects by itself if dropped."""
    status = on_status or (lambda text: None)
    try:
        import websockets
    except ImportError:
        sys.exit("Run: pip install websockets")
    debug = getattr(args, "debug", False)
    status("Loading schema...")
    schema = load_schema(args.region, log=out)
    tables = {t["name"]: t for t in schema.get("tables", [])}
    for need in ("contribution_state", "enemy_state"):
        if need not in tables:
            sys.exit(f"Table {need} missing from schema")
    decode_row = make_decoder(schema)
    status("Looking up your player...")
    player_id, my_name = resolve_player(args, out)
    status("Downloading game data...")
    fx_found = find_effect_tables(schema)
    inv = find_inventory_table(schema)   # where your inventory lives (for the loot box)
    fx_on = getattr(args, "fx", True) and not getattr(args, "no_fx", False)
    static = await download_static(
        args.region, schema, tables, decode_row, out,
        extra=[fx_found["buff_desc"], fx_found["action_desc"]] if fx_on else [])
    sd = StaticData(static)
    es_cols = [c for c, _ in table_columns(schema, tables["enemy_state"])]
    use_health = "health_state" in tables
    if use_health:
        hs_cols = [c for c, _ in table_columns(schema, tables["health_state"])]
        if "health" not in hs_cols:
            out(f"health_state has no 'health' column (columns: {hs_cols}); HP display off.")
            use_health = False
        elif table_access(tables["health_state"]) != "Public":
            out("health_state is not Public; HP display off.")
            use_health = False
    else:
        out("No health_state table in this schema; HP display off.")
    use_names = "player_username_state" in tables
    if use_names:
        un_cols = [c for c, _ in table_columns(schema, tables["player_username_state"])]
        if not {"entity_id", "username"} <= set(un_cols):
            out(f"player_username_state columns are {un_cols}; player names off.")
            use_names = False
        elif table_access(tables["player_username_state"]) != "Public":
            out("player_username_state is not Public; player names off.")
            use_names = False
    else:
        out("No player_username_state table; player names off.")
    stat_idx, stat_names = find_stat_index(schema)
    use_stats = "character_stats_state" in tables
    if use_stats:
        st_cols = [c for c, _ in table_columns(schema, tables["character_stats_state"])]
        if "entity_id" not in st_cols:
            out(f"character_stats_state columns are {st_cols}; stats off.")
            use_stats = False
        elif table_access(tables["character_stats_state"]) != "Public":
            out("character_stats_state is not Public; stats off.")
            use_stats = False
        else:
            out(f"character_stats_state columns: {st_cols}; max-health stat index: "
                f"{stat_idx if stat_idx is not None else 'not found'}")
            if stat_names:
                out("stat types: " + ", ".join(stat_names[:24]))
    else:
        out("No character_stats_state table; max health will be estimated.")
    effects = None
    if fx_on:
        probe = bool(getattr(args, "fx_probe", False))
        fx_cfg = load_fx_config()
        if fx_found["live_buffs"] or fx_found["live_action"] or probe:
            effects = Effects(fx_found, tables, decode_row, fx_cfg, out=out,
                              probe=probe, stat_names=stat_names)
            effects.load_static(static)
            if probe:
                effects.capture_path = os.path.join(app_data_dir(), "fx_capture.txt")
                out(f"[fx] discovery mode also saves every row to {effects.capture_path}")
            lb, la = fx_found["live_buffs"], fx_found["live_action"]
            out("[fx] live buffs: " + (f"{lb['table']} ({lb['mode']})" if lb else "not found")
                + " | live combat actions: "
                + (", ".join(a["table"] for a in effects.live_actions) if la else "not found")
                + f" | buff_desc: {fx_found['buff_desc'] or 'not found'}"
                + f" | combat_action_desc: {fx_found['action_desc'] or 'not found'}")
            if probe:
                out(f"[fx] discovery mode: watching {min(25, len(fx_found['candidates']))} "
                    "candidate tables for each enemy; every row will be logged")
        else:
            out("[fx] no live enemy buff or combat-action table recognised, so enemy alerts are "
                "off. Send me fx_report.txt from the data folder (Setup > Open data folder); "
                "discovery mode (--fx-probe / 'Log all enemy effects') also saves fx_capture.txt.")
    if fx_on:
        try:
            report = os.path.join(app_data_dir(), "fx_report.txt")
            with open(report, "w") as f:
                f.write(build_fx_report(schema, fx_found, effects, fx_cfg, static, inv))
            out(f"[fx] report saved: {report}")
        except OSError:
            pass
    loot = None
    if getattr(args, "loot", True) and not getattr(args, "no_loot", False):
        if inv:
            loot = Loot(inv, tables, decode_row, sd, load_fx_config(), out=out)
            out(f"[loot] watching {inv['table']} ({' / '.join(inv['owners'])}) to work out what you receive")
        else:
            out("[loot] no inventory table recognised, so the loot box can't be filled "
                "(see fx_report.txt in the data folder)")
    tracker = Tracker(sd, tables, decode_row, es_cols, player_id, args.item, out=out,
                      effects=effects, loot=loot, use_stats=use_stats, stat_max_idx=stat_idx,
                      use_health=use_health, use_rivals=not args.no_rivals,
                      my_name=my_name, use_names=use_names,
                      use_player_hp=(getattr(args, "player_hp", True)
                                     and not getattr(args, "no_player_hp", False)))

    url = (f"wss://{HOST}:{region_port(args.region)}/v1/database/"
           f"{region_db(args.region)}/subscribe?compression=None")
    out("Tracking live. Go hit a monster.")
    request_id = 10
    delay = 5
    first = True
    while True:
        try:
            async with websockets.connect(url, subprotocols=["v1.json.spacetimedb"],
                                          max_size=None) as ws:
                status("Connected - waiting for a fight")
                if not first:
                    tracker.reset_live()  # fights may have ended while we were offline
                first = False
                delay = 5

                async def subscribe():
                    nonlocal request_id
                    request_id += 1
                    queries = tracker.queries()  # build once: each call counts as one subscription
                    if debug:
                        out(f"[debug] subscribe ({len(queries)} queries): {queries}")
                    await ws.send(json.dumps({"Subscribe": {
                        "query_strings": queries, "request_id": request_id}}))

                await subscribe()
                if on_update:
                    on_update(tracker)
                async for raw in ws:
                    if isinstance(raw, bytes):
                        sys.exit("Got a binary frame; JSON mode not supported here.")
                    msg = json.loads(raw)
                    if debug:
                        out(f"[debug] recv: {_debug_summary(msg)}")
                    if "IdentityToken" in msg:
                        continue  # credential; never print it
                    if "InitialSubscription" not in msg and "TransactionUpdate" not in msg:
                        out(f"[other message] {', '.join(msg.keys())}: {raw[:600]}")
                        if any(("error" in k.lower() or "fail" in k.lower()) for k in msg):
                            tracker.sub_failed()
                            if tracker.degrade():
                                await subscribe()
                        continue
                    try:
                        resub = tracker.handle(msg)
                    except Exception as e:  # keep running and show what went wrong
                        out(f"[error] {type(e).__name__}: {e}")
                        resub = False
                    if resub:
                        await subscribe()
                    if on_update:
                        on_update(tracker)
            out("[note] connection closed by the server; reconnecting...")
        except (websockets.exceptions.WebSocketException, OSError, asyncio.TimeoutError) as e:
            out(f"[note] connection lost ({type(e).__name__}); retrying in {delay}s")
        status(f"Reconnecting in {delay}s...")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


async def cmd_track_async(args):
    await run_tracker(args)


def cmd_track(args):
    try:
        asyncio.run(cmd_track_async(args))
    except KeyboardInterrupt:
        print("\nStopped.")


# --------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("schema", help="list tables related to contribution/damage")
    s.add_argument("--region", type=int, default=DEFAULT_REGION)
    s.add_argument("--keywords", nargs="+")
    s.add_argument("--all", action="store_true", help="list every table name")
    s.set_defaults(fn=cmd_schema)

    w = sub.add_parser("watch", help="print live changes for chosen tables")
    w.add_argument("--region", type=int, default=DEFAULT_REGION)
    w.add_argument("--tables", nargs="+", required=True)
    w.add_argument("--max-rows", type=int, default=3)
    w.add_argument("--player", type=int, help="only show rows for this player_entity_id")
    w.set_defaults(fn=cmd_watch)

    t = sub.add_parser("tiers", help="monsters, contribution thresholds and drops")
    t.add_argument("--region", type=int, default=DEFAULT_REGION)
    t.add_argument("--enemy", help="only monsters whose name contains this")
    t.add_argument("--item", help="only tiers that can drop an item whose name contains this")
    t.add_argument("--max-items", type=int, default=8)
    t.add_argument("--no-expand", action="store_true",
                   help="don't open container items like 'Legendary Armor Drop'")
    t.set_defaults(fn=cmd_tiers)

    k = sub.add_parser("track", help="live contribution for your player, with tiers and drops")
    k.add_argument("--region", type=int, default=DEFAULT_REGION)
    k.add_argument("--name", help="your in-game name (looked up via the relay)")
    k.add_argument("--player", help="your numeric player entity id (alternative to --name)")
    k.add_argument("--item", help="flag tiers that can drop an item whose name contains this")
    k.add_argument("--no-loot", action="store_true",
                   help="don't work out what loot you received")
    k.add_argument("--no-fx", action="store_true",
                   help="turn off enemy buff / combat-action alerts")
    k.add_argument("--fx-probe", action="store_true",
                   help="discovery mode: log every row from likely buff/combat tables for the enemy")
    k.add_argument("--no-player-hp", action="store_true",
                   help="don't show other players' health in the ranking")
    k.add_argument("--no-rivals", action="store_true",
                   help="don't track other players' contribution on the same monster")
    k.add_argument("--debug", action="store_true",
                   help="print what is sent to / received from the relay")
    k.set_defaults(fn=cmd_track)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
