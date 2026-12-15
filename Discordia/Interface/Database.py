"""
SQLite persistence for a Discordia server.

The map is *not* stored: a World is fully reproducible from its seed, so the world table holds the seed and the
generation parameters and `load()` re-generates an identical map. Only the state that can't be re-derived --
characters, where they're standing, what they're carrying, each Discord server's settings -- gets rows.

The NPCs roaming the map are saved (who, where, how hurt, what they're doing and carrying); the ones inside wilds
events aren't, since the events themselves restock on a square's next visit.
"""

from __future__ import annotations

import json
import logging
import pydoc
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from Discordia.GameLogic import Actors, Behavior, GameSpace
from Discordia.GameLogic.Items import Ammo, Equipment, EquipmentSet
from Discordia.GameLogic.Procedural import WorldGenerationParameters
from Discordia.Interface.WorldAdapter import GuildSettings, WorldAdapter

LOG = logging.getLogger("Discordia.Interface.Database")

DEFAULT_PATH = Path("./discordia.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS world (
    id          INTEGER PRIMARY KEY CHECK (id = 0),  -- one world per database
    name        TEXT    NOT NULL,
    width       INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    seed        INTEGER NOT NULL,
    gen_params  TEXT    NOT NULL,  -- JSON dump of WorldGenerationParameters
    ticks       INTEGER NOT NULL DEFAULT 0,  -- World.ticks, so hideouts keep their pay day
    saved_at    REAL  -- unix time of the save, to pay hideouts for the downtime; NULL in older saves
);

CREATE TABLE IF NOT EXISTS character (
    discord_id      INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL,
    class_path      TEXT    NOT NULL,
    hit_points      REAL    NOT NULL,
    hit_points_max  INTEGER NOT NULL,
    currency        INTEGER NOT NULL,
    experience      INTEGER NOT NULL DEFAULT 0,
    stash_currency  INTEGER NOT NULL DEFAULT 0,
    hideout_level   INTEGER NOT NULL DEFAULT 0,
    prestige        INTEGER NOT NULL DEFAULT 0,
    side            TEXT,  -- PlayerCharacter.side: "East", "West" or NULL
    raid_home_at    INTEGER,  -- PlayerCharacter.auto_raid's World.ticks to head home at; NULL when none is on
    raid_depth      INTEGER,  -- and its depth
    camping         INTEGER NOT NULL DEFAULT 0,
    work_until      INTEGER,  -- PlayerCharacter.work_until: the World.ticks a /town work or /gather shift ends at
    kills           INTEGER NOT NULL DEFAULT 0,
    extractions     INTEGER NOT NULL DEFAULT 0,
    achievements    TEXT    NOT NULL DEFAULT '[]',  -- JSON list of Actors.ACHIEVEMENTS keys earned
    best_haul       INTEGER NOT NULL DEFAULT 0,
    pet_name        TEXT,  -- PlayerCharacter.pet_name: their pet's, or NULL
    pet_kind        TEXT    NOT NULL DEFAULT 'goat',  -- one of Actors.PET_KINDS
    pet_fed_until   INTEGER NOT NULL DEFAULT 0,  -- the World.ticks it's fed until
    pet_care        INTEGER NOT NULL DEFAULT 0,  -- and the on-time feeds running
    x               INTEGER NOT NULL,
    y               INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS item (
    id          INTEGER PRIMARY KEY,
    discord_id  INTEGER NOT NULL REFERENCES character (discord_id) ON DELETE CASCADE,
    class_path  TEXT    NOT NULL,
    slot        TEXT,  -- an EquipmentSet slot name, STASH, POUCH, or NULL for "in the backpack"
    state       TEXT  -- JSON of what changes in play (see _item_state), or NULL
);

CREATE TABLE IF NOT EXISTS npc (
    id              INTEGER PRIMARY KEY,
    class_path      TEXT    NOT NULL,  -- Raider, Animal...
    body_path       TEXT    NOT NULL,  -- its BodyType
    name            TEXT    NOT NULL,
    hit_points      REAL    NOT NULL,
    hit_points_max  INTEGER NOT NULL,
    currency        INTEGER NOT NULL,
    x               INTEGER NOT NULL,
    y               INTEGER NOT NULL,
    brain           TEXT,  -- JSON from _npc_brain; NULL in rows from before brains were saved, which load fresh
    items           TEXT    NOT NULL DEFAULT '[]'  -- its kit, JSON like a store row's items
);

CREATE TABLE IF NOT EXISTS store (
    x           INTEGER NOT NULL,  -- the town's square
    y           INTEGER NOT NULL,
    items       TEXT    NOT NULL,  -- JSON list of [class path, _item_state] in shelf order (the # a player buys
                                   -- by); a bare class path in saves from before the state
    PRIMARY KEY (x, y)
);

CREATE TABLE IF NOT EXISTS guild (
    guild_id    INTEGER PRIMARY KEY,  -- a Discord server
    settings    TEXT    NOT NULL  -- JSON dump of GuildSettings
);
"""

# Classes may only be restored from these modules. The database is ours, but `pydoc.locate` imports whatever it's
# handed, and a corrupted or hand-edited file shouldn't get to pick the module.
_ALLOWED_MODULES = frozenset(
    {
        "Discordia.GameLogic.Actors",
        "Discordia.GameLogic.Armor",
        "Discordia.GameLogic.Items",
        "Discordia.GameLogic.Weapons",
    }
)


STASH = "stash"  # item.slot for what's banked in town rather than carried
POUCH = "pouch"  # item.slot for the one carried item a death leaves alone


# What an item changes in play, as it's set on the instance: rounds loaded, a jam, a pinged clip, a belt's ramp.
# The rest comes back from the item's stat block.
ITEM_STATE = ("_current_capacity", "_jammed", "_pinged", "_consecutive_fires")


def _item_state(item: Equipment, worn: str | None = None) -> str | None:
    """`worn`: the slot a backpack item is also equipped in. It's one item, so it gets one row."""
    state = {key: value for key, value in vars(item).items() if key in ITEM_STATE}
    if isinstance(item, Ammo):
        state["quantity"] = item.quantity
    if worn is not None:
        state["worn"] = worn
    return json.dumps(state) if state else None


def _restore_item(class_path: str, state: str | None) -> Equipment:
    item = _resolve(class_path, Equipment)()
    for key, value in json.loads(state or "{}").items():
        if (
            key == "quantity"
        ):  # drained through take(), which prices a part-used box down too
            item.take(max(0, item.quantity - value))  # type: ignore[attr-defined]
        elif key in ITEM_STATE:
            setattr(item, key, value)
    return item


# NPC.brain as saved. Bump BRAIN_VERSION when the shape changes: a brain saved under another version (or none, from
# before brains were saved) loads fresh, as a new NPC's would. A new key that loads fine when missing needs no bump.
# `action` is brain.action: a FiniteStateMachine's state (_BRAIN_STATES), or the name of the Behavior.UtilityBrain
# action a raider last took. A raider's also has `traits` [aggression, greed, caution], `retreating`, and `grudge`
# {player: discord id, tick}.
BRAIN_VERSION = 1
_BRAIN_STATES = {"Aggressive": Behavior.Aggressive, "Fleeing": Behavior.Fleeing}


def _npc_brain(npc: Actors.NPC, discord_ids: dict[int, int]) -> str:
    """`discord_ids`: id() of each registered character -> its discord id, since a saved quarry has to outlive
    the PlayerCharacter object it pointed at."""
    brain = npc.brain
    saved = {
        "version": BRAIN_VERSION,
        "action": brain.action,
        "quarry": discord_ids.get(id(npc.quarry)),
    }
    if isinstance(brain, Behavior.UtilityBrain):
        saved["traits"] = [brain.aggression, brain.greed, brain.caution]
        saved["retreating"] = brain.retreating
        if (grudge := discord_ids.get(id(brain.grudge))) is not None:
            saved["grudge"] = {"player": grudge, "tick": brain.grudge_tick}
    return json.dumps(saved)


def _restore_brain(
    npc: Actors.NPC, saved: str | None, players: dict[int, Actors.PlayerCharacter]
):
    """Put back what `npc` was doing and who it was after, so a restart doesn't turn a fleeing raider back on
    you or have a hunting one warn you a second time. `players`: discord id -> character.
    """
    brain = json.loads(saved or "null")
    if not isinstance(brain, dict) or brain.get("version") != BRAIN_VERSION:
        return  # older or missing: a fresh brain, as generated
    action = brain.get("action")
    if isinstance(npc.brain, Behavior.UtilityBrain):
        # It rescores every tick, so this is only the label until then. A raider saved by the state machine
        # ("Aggressive", "Fleeing") rescores the same from its hit points.
        if action in {type(a).__name__ for a in npc.brain.ACTIONS}:
            npc.brain.action = action
        traits = brain.get("traits")
        if (
            isinstance(traits, list)
            and len(traits) == 3
            and all(isinstance(t, (int, float)) and 0 <= t <= 1 for t in traits)
        ):  # else keep the ones it was just rolled: saved before traits, or garbled
            npc.brain.aggression, npc.brain.greed, npc.brain.caution = traits
        npc.brain.retreating = brain.get("retreating") is True
        grudge = brain.get("grudge")
        if isinstance(grudge, dict) and grudge.get("player") in players:
            npc.brain.grudge = players[grudge["player"]]
            tick = grudge.get("tick")
            npc.brain.grudge_tick = tick if isinstance(tick, int) else None
    elif (state := _BRAIN_STATES.get(action)) is not None and not isinstance(
        npc.brain.current_state, state
    ):  # already in it, keep the one it has: a Warlord's Aggressive is tuned never to flee
        npc.brain.change_state(state())
    npc.quarry = players.get(brain.get("quarry"))


def _class_path(obj) -> str:
    return f"{type(obj).__module__}.{type(obj).__name__}"


def _resolve(class_path: str, expected: type) -> type:
    module, _, _ = class_path.rpartition(".")
    if module not in _ALLOWED_MODULES:
        raise ValueError(
            f"Refusing to load {class_path!r}: {module!r} is not a game-logic module"
        )
    located = pydoc.locate(class_path)
    if not (isinstance(located, type) and issubclass(located, expected)):
        raise ValueError(f"{class_path!r} is not a {expected.__name__} subclass")
    return located


def _add_missing_columns(connection: sqlite3.Connection):
    """Before numbered steps, a column-presence check on every start added these, so a file from then has any
    subset of them."""
    added = [
        ("character", "experience", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "stash_currency", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "hideout_level", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "prestige", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "side", "TEXT"),
        ("character", "raid_home_at", "INTEGER"),
        ("character", "raid_depth", "INTEGER"),
        ("character", "camping", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "kills", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "extractions", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "achievements", "TEXT NOT NULL DEFAULT '[]'"),
        ("character", "best_haul", "INTEGER NOT NULL DEFAULT 0"),
        ("character", "work_until", "INTEGER"),
        ("item", "state", "TEXT"),
        ("world", "ticks", "INTEGER NOT NULL DEFAULT 0"),
        ("world", "saved_at", "REAL"),
    ]
    for table, column, declaration in added:
        if column not in {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})")
        }:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _add_pets(connection: sqlite3.Connection):
    connection.execute("ALTER TABLE character ADD COLUMN pet_name TEXT")
    connection.execute(
        "ALTER TABLE character ADD COLUMN pet_fed_until INTEGER NOT NULL DEFAULT 0"
    )


def _reroll_terrain(connection: sqlite3.Connection):
    """Terrain moved from pnoise3 to tcod's Simplex noise (2026-11-05), so an old save's map re-rolls under it;
    decided: a wipe is fine. The thresholds move to the ones tuned for the new noise (as they stood then: later
    defaults are a new step), stores and NPCs tied to the old squares go, and every character's square becomes
    -1, -1, which load() reads as the starting town, rather than waking up in what's a canal now.
    """
    for world_id, params in connection.execute(
        "SELECT id, gen_params FROM world"
    ).fetchall():
        tuned = {**json.loads(params), "water": 0.22, "grass": 0.59, "mountains": 0.79}
        connection.execute(
            "UPDATE world SET gen_params = ? WHERE id = ?",
            (json.dumps(tuned), world_id),
        )
    connection.execute("DELETE FROM npc")
    connection.execute("DELETE FROM store")
    connection.execute(
        "UPDATE character SET x = -1, y = -1, camping = 0, work_until = NULL"
    )


def _add_npc_brains(connection: sqlite3.Connection):
    """Roaming NPCs keep what they're doing and carrying (2026-12-15). Rows from before get a NULL brain, so they
    load fresh, and no kit."""
    connection.execute("ALTER TABLE npc ADD COLUMN brain TEXT")
    connection.execute("ALTER TABLE npc ADD COLUMN items TEXT NOT NULL DEFAULT '[]'")


# How a save file catches up with SCHEMA: MIGRATIONS[n] takes a file at PRAGMA user_version n to n + 1. CREATE TABLE
# IF NOT EXISTS leaves an existing table alone, so a schema change goes in SCHEMA (for new files, which start at
# the last version) and as a new step at the end of this list (for old ones). A step may rewrite data too.
MIGRATIONS = [
    _add_missing_columns,
    _add_pets,
    lambda connection: connection.execute(
        "ALTER TABLE character ADD COLUMN pet_care INTEGER NOT NULL DEFAULT 0"
    ),
    lambda connection: connection.execute(
        "ALTER TABLE character ADD COLUMN pet_kind TEXT NOT NULL DEFAULT 'goat'"
    ),
    _reroll_terrain,
    _add_npc_brains,
]


class Database:
    """Loads and saves the whole server. Cheap enough to call save() on a timer; see main.py."""

    def __init__(self, path: Path | str = DEFAULT_PATH):
        # check_same_thread=False: the periodic autosave runs on the bot's event loop and the shutdown save
        # doesn't, so the same connection gets used from more than one thread. sqlite serializes them for us.
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        fresh = (
            self.connection.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
            == 0
        )
        self.connection.executescript(SCHEMA)
        if fresh:  # SCHEMA is already the latest version
            self.connection.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
        self._migrate()

    def _migrate(self):
        """Run the MIGRATIONS steps this file hasn't had, each in one transaction with its version bump."""
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        for step in range(version, len(MIGRATIONS)):
            LOG.info(f"Migrating the save file to version {step + 1}")
            with self.connection:
                self.connection.execute("BEGIN")
                MIGRATIONS[step](self.connection)
                self.connection.execute(f"PRAGMA user_version = {step + 1}")

    def close(self):
        self.connection.close()

    def load(self, tick_seconds: float = 5.0) -> WorldAdapter | None:
        """Rebuild the server from disk, or None if this database has never been saved to. The world's clock
        then runs on for however long it sat on disk, at `tick_seconds` a tick, paying hideouts as it goes.
        """
        row = self.connection.execute("SELECT * FROM world WHERE id = 0").fetchone()
        if row is None:
            return None

        world = GameSpace.World(
            row["name"],
            row["width"],
            row["height"],
            WorldGenerationParameters(**json.loads(row["gen_params"])),
            seed=row["seed"],
        )
        world.ticks, saved_at = row["ticks"], row["saved_at"]
        adapter = WorldAdapter(world)
        for character_row in self.connection.execute("SELECT * FROM character"):
            self._load_character(adapter, character_row)
        players = dict(adapter.iter_registered())
        for npc_row in self.connection.execute("SELECT * FROM npc"):
            npc = _resolve(npc_row["class_path"], Actors.NPC)(
                None,
                npc_row["hit_points_max"],
                npc_row["name"],
                _resolve(npc_row["body_path"], Actors.BodyType)(),
            )
            npc.hit_points, npc.currency = npc_row["hit_points"], npc_row["currency"]
            npc.inventory.extend(
                _restore_item(*entry) for entry in json.loads(npc_row["items"])
            )
            world.add_actor(npc, world.space_at(npc_row["x"], npc_row["y"]))
            _restore_brain(npc, npc_row["brain"], players)
        for store_row in self.connection.execute("SELECT * FROM store"):
            town = world.space_at(store_row["x"], store_row["y"])
            if isinstance(
                town, GameSpace.Town
            ):  # always, unless the map generator changed under the save
                town.store.inventory = [
                    (
                        _restore_item(*entry)
                        if isinstance(entry, list)
                        else _restore_item(entry, None)
                    )
                    for entry in json.loads(store_row["items"])
                ]
                town.store.traded = True
        adapter.guild_settings = {
            row["guild_id"]: GuildSettings(**json.loads(row["settings"]))
            for row in self.connection.execute("SELECT * FROM guild")
        }
        if saved_at is not None:  # after the characters: it pays their hideouts
            world.advance(max(0, int((time.time() - saved_at) / tick_seconds)))
        LOG.info(
            f"Loaded world '{world.name}' (seed {world.seed}) with {len(world.players)} characters"
        )
        return adapter

    def _load_character(self, adapter: WorldAdapter, row: sqlite3.Row):
        discord_id = row["discord_id"]
        adapter.register_player(discord_id, row["name"])
        character = adapter.get_player(discord_id)

        # Experience first: setting the class reads the level to work out the hit point ceiling.
        character.experience = row["experience"]
        character.player_class = _resolve(
            row["class_path"], Actors.PlayerClass
        )()  # resets hit points to the max
        character.hit_points_max = row["hit_points_max"]
        character.hit_points = row["hit_points"]
        character.currency = row["currency"]
        character.stash_currency = row["stash_currency"]
        character.hideout_level = row["hideout_level"]
        character.prestige = row["prestige"]
        character.side = row["side"]
        # -1: the map re-rolled under the save (_reroll_terrain), so its square means nothing now.
        character.location = (
            adapter.world.starting_town
            if row["x"] < 0
            else adapter.world.space_at(row["x"], row["y"])
        )
        character.camping = bool(
            row["camping"]
        )  # World.advance heals it for the downtime
        character.work_until = row["work_until"]  # and pays the shift
        character.kills, character.extractions = row["kills"], row["extractions"]
        character.achievements = set(json.loads(row["achievements"]))
        character.best_haul = row["best_haul"]
        character.pet_name, character.pet_fed_until = (
            row["pet_name"],
            row["pet_fed_until"],
        )  # milks for the downtime
        character.pet_care, character.pet_kind = row["pet_care"], row["pet_kind"]
        if (
            row["raid_home_at"] is not None
        ):  # deaths aren't saved, so the raid counts them from here
            character.auto_raid = (
                row["raid_home_at"],
                character.deaths,
                row["raid_depth"],
            )

        for item_row in self.connection.execute(
            "SELECT * FROM item WHERE discord_id = ?", (discord_id,)
        ):
            item = _restore_item(item_row["class_path"], item_row["state"])
            if item_row["slot"] is None:
                character.inventory.append(item)
                if worn := json.loads(item_row["state"] or "{}").get(
                    "worn"
                ):  # equipped from the backpack
                    character.equip(item, EquipmentSet.SLOTS[worn])
            elif item_row["slot"] == STASH:
                character.stash.append(item)
            elif item_row["slot"] == POUCH:
                character.pouch = item
            else:
                character.equip(item, EquipmentSet.SLOTS[item_row["slot"]])
        if not isinstance(
            character.location, GameSpace.Town
        ):  # mid-raid: the haul counts from the restart
            character.raid_start = (
                character.currency,
                character.carried,
                character.experience,
            )
            character.raid_deepest = adapter.world.danger_at(character.location)

    def save(self, adapter: WorldAdapter):
        """Full rewrite of the mutable state, in one transaction."""
        # ponytail: rewrites every character each time. Fine for a Discord server's worth of players; if that ever
        # stops being true, save only the character whose command just ran.
        world = adapter.world
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO world (id, name, width, height, seed, gen_params, ticks, saved_at)"
                " VALUES (0, ?, ?, ?, ?, ?, ?, ?)",
                (
                    world.name,
                    world.width,
                    world.height,
                    world.seed,
                    json.dumps(asdict(world.gen_params)),
                    world.ticks,
                    time.time(),
                ),
            )
            self.connection.execute("DELETE FROM character")  # cascades to item
            for discord_id, character in adapter.iter_registered():
                self._save_character(discord_id, character)
            self.connection.execute("DELETE FROM npc")
            discord_ids = {
                id(character): discord_id
                for discord_id, character in adapter.iter_registered()
            }
            self.connection.executemany(
                "INSERT INTO npc (class_path, body_path, name, hit_points, hit_points_max, currency, x, y, brain,"
                " items) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        _class_path(npc),
                        _class_path(npc.body_type),
                        npc.name,
                        npc.hit_points,
                        npc.hit_points_max,
                        npc.currency,
                        npc.location.x,
                        npc.location.y,
                        _npc_brain(npc, discord_ids),
                        json.dumps(
                            [[_class_path(i), _item_state(i)] for i in npc.inventory]
                        ),
                    )
                    for npc in world.npcs
                    if not npc.is_dead  # a kill despawns it, but it stays listed until the next tick
                ],
            )
            self.connection.execute("DELETE FROM store")
            self.connection.executemany(
                "INSERT INTO store VALUES (?, ?, ?)",
                [
                    (
                        town.x,
                        town.y,
                        json.dumps(
                            [
                                [_class_path(i), _item_state(i)]
                                for i in town.store.inventory
                            ]
                        ),
                    )
                    for town in list(world.towns)
                    if town.store.traded
                ],
            )
            self.connection.execute("DELETE FROM guild")
            self.connection.executemany(
                "INSERT INTO guild VALUES (?, ?)",
                # list(): the website changes settings from its own thread.
                [
                    (guild_id, json.dumps(asdict(settings)))
                    for guild_id, settings in list(adapter.guild_settings.items())
                ],
            )

    def _save_character(self, discord_id: int, character: Actors.PlayerCharacter):
        # Columns named, not positional: a migrated column lands at the end of the table, wherever it
        # sits in SCHEMA.
        self.connection.execute(
            "INSERT INTO character (discord_id, name, class_path, hit_points, hit_points_max,"
            " currency, experience, stash_currency, hideout_level, prestige, side, raid_home_at, raid_depth, camping,"
            " kills, extractions, achievements, best_haul, work_until, pet_name, pet_fed_until, pet_care,"
            " pet_kind, x, y) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                discord_id,
                character.name,
                _class_path(character.player_class),
                character.hit_points,
                character.hit_points_max,
                character.currency,
                character.experience,
                character.stash_currency,
                character.hideout_level,
                character.prestige,
                character.side,
                *(
                    (character.auto_raid[0], character.auto_raid[2])
                    if character.auto_raid
                    else (None, None)
                ),
                character.camping,
                character.kills,
                character.extractions,
                json.dumps(sorted(character.achievements)),
                character.best_haul,
                character.work_until,
                character.pet_name,
                character.pet_fed_until,
                character.pet_care,
                character.pet_kind,
                character.location.x,
                character.location.y,
            ),
        )

        worn = {
            id(item): (item, slot)
            for slot in EquipmentSet.SLOTS
            for item in [getattr(character.equipment_set, slot)]
            if type(item)
            not in EquipmentSet.SLOTS.values()  # the bare base classes are empty slots
        }
        carried = {id(item) for item in character.inventory}
        # (item, slot, also worn in): one row per item. Worn from the backpack is a backpack row that says so,
        # worn but not carried (fists, say) is a slot row.
        rows = [
            (item, slot, None)
            for key, (item, slot) in worn.items()
            if key not in carried
        ]
        rows += [
            (item, None, worn[id(item)][1] if id(item) in worn else None)
            for item in character.inventory
        ]
        rows += [(item, STASH, None) for item in character.stash]
        rows += [(character.pouch, POUCH, None)] if character.pouch is not None else []
        self.connection.executemany(
            "INSERT INTO item (discord_id, class_path, slot, state) VALUES (?, ?, ?, ?)",
            [
                (discord_id, _class_path(item), slot, _item_state(item, also))
                for item, slot, also in rows
            ],
        )
