import io
import logging
import os
import random
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Iterator, List

from PIL import Image

from Discordia.GameLogic import Behavior, GameSpace, Actors, Weapons, Armor
from Discordia.GameLogic.Actors import PlayerCharacter, PlayerClass
from Discordia.GameLogic.GameSpace import MountainTerrain, PlayerActionResponse
from Discordia.GameLogic.Weapons import Jezail
from Discordia.Interface.Database import MIGRATIONS, Database
from Discordia.Interface.Rendering.Renderer import Renderer
from Discordia.Interface.WorldAdapter import GuildSettings, WorldAdapter
from Discordia.GameLogic.Items import Ammo, Equipment, EquipmentSet, OffHandEquipment

Armor.random()  # Keep Armor import; we need the namespace

LOG = logging.getLogger("Discordia.test")
logging.basicConfig(level=logging.INFO)


class TestGeneral(unittest.TestCase):
    WORLD_WIDTH = 100
    WORLD_HEIGHT = 100
    NUM_USERS = 25
    NUM_STEPS = 250

    random_seed = 0

    @classmethod
    def setUpClass(cls) -> None:
        assert cls.NUM_USERS > 0

        # Fixed by default so failures reproduce; set DISCORDIA_TEST_SEED to fuzz.
        cls.random_seed = int(os.environ.get("DISCORDIA_TEST_SEED", 0))

        LOG.info("Discordia server started")

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.world = GameSpace.World(
            "Test World", self.WORLD_WIDTH, self.WORLD_HEIGHT, seed=self.random_seed
        )
        self.adapter = WorldAdapter(self.world)
        self.display = Renderer(self.adapter)

        for idx in range(self.NUM_USERS):
            self.adapter.register_player(idx, player_name=f"User{idx}")

    def _move_randomly(self) -> Iterator[List[PlayerActionResponse]]:
        """
        All users move one step in a random direction, if they can
        """
        for idx in range(self.NUM_USERS):
            direction = random.choice(list(GameSpace.DIRECTION_VECTORS.values()))
            player = self.adapter.get_player(idx)
            yield player.attempt_move(direction)

    def test_hp(self):
        for u in [self.adapter.get_player(n) for n in range(self.NUM_USERS)]:
            self.assertEqual(u.hit_points, u.hit_points_max)
            self.assertEqual(u.hit_points_max, u.player_class.hit_points_max_base)

    def test_move_randomly(self):
        """
        Have actors move randomly about the map, triggering Events. Test `fail_count` to make sure they can move at
        least some of the time.
        """
        fail_count = 0
        for step in range(self.NUM_STEPS):
            for result in self._move_randomly():
                if len(result) == 1 and result[0].failed:
                    fail_count += 1

        self.assertLess(
            fail_count,
            self.NUM_USERS * self.NUM_STEPS,
            "Failed every movement attempt.",
        )
        LOG.info(
            f"Successes: {(self.NUM_USERS * self.NUM_STEPS) - fail_count} - Failcount: {fail_count}"
        )

    def test_screenshot(self):
        """
        Ensure that all actors are able to take pictures that aren't completely transparent or black
        """
        for _ in range(3):
            for _ in self._move_randomly():
                pass
        for idx in range(self.NUM_USERS):
            player = self.adapter.get_player(idx)
            screenshot = self.adapter.get_player_screenshot(player)
            assert screenshot is not None
            img: Image.Image = Image.open(io.BytesIO(screenshot))
            self.assertFalse(
                all(p == (0, 0, 0, 255) for p in img.getdata()),
                "Black screenshot taken",
            )
            self.assertFalse(
                all(p == (0, 0, 0, 0) for p in img.getdata()),
                "Transparent screenshot taken",
            )
            self.assertGreater(img.height, 1)
            self.assertGreater(img.width, 1)

    def test_npc_is_rendered(self):
        """NPCs must show up on the map: they attack players, so players need to see them coming."""
        space = self.world.space_at(10, 10)
        before = self.display.draw_region(10, 10, 11, 11)
        self.world.add_actor(Actors.Raider.generate(1), space)
        after = self.display.draw_region(10, 10, 11, 11)

        before_pixels = before.tobytes()
        after_pixels = after.tobytes()
        self.assertNotEqual(
            before_pixels,
            after_pixels,
            "NPC was not drawn on its space",
        )

    def test_store_purchasing(self):
        """
        Have randomly moving users buy weapons from towns they encounter
        """
        successes = 0
        for idx in range(self.NUM_USERS):
            player = self.adapter.get_player(idx)
            player.currency += 10000
        for step in range(self.NUM_STEPS):
            for result in self._move_randomly():
                if (len(result) == 1 and result[0].failed) or len(result) == 0:
                    """If failed to move, or everyone is dead: keep going."""
                    continue

                self.assertTrue(isinstance(result[0].source, PlayerCharacter))
                player: PlayerCharacter = result[0].source  # type: ignore
                if self.adapter.is_town(player.location):
                    self.assertIsNotNone(player.location.name)
                    self.assertTrue(isinstance(player.location, GameSpace.Town))
                    if player.location.store.inventory:  # type: ignore
                        town: GameSpace.Town = player.location  # type: ignore
                        index = random.randrange(len(town.store.inventory))
                        if town.store.sell_item(index, player):
                            item = player.inventory[-1]
                            if isinstance(item, Ammo):
                                continue  # nothing to wear: it loads itself
                            player.equip(item)
                            if isinstance(item, Weapons.Weapon):
                                self.assertTrue(player.has_weapon_equipped)
                                self.assertTrue(player.weapon == item)
                                self.assertFalse(
                                    isinstance(player.weapon, Weapons.Fist)
                                )
                                self.assertIsNotNone(player.weapon)
                            elif isinstance(item, Equipment):
                                # Not armor_count: that's a random coverage roll and can legitimately be 0
                                self.assertIn(item, list(player.equipment_set))
                            successes += 1
        LOG.info(f"Buying Successes: {successes}")
        self.assertGreater(successes, 0, "All transactions failed")

    def test_ensure_starting_fist(self):
        """
        Ensure users start with fists equipped
        """
        id_ = 1234560
        name = "abcdefgh"
        self.adapter.register_player(id_, name)
        player = self.adapter.get_player(id_)
        self.assertTrue(isinstance(player.weapon, Weapons.Fist))

    def test_equip_slots(self):
        """
        Equipment lands in the right slot, unequip empties it, junk is rejected
        """
        equipment_set = EquipmentSet()
        helmet = Armor.Helmet()
        equipment_set.equip(helmet)
        self.assertIs(equipment_set.head, helmet)
        equipment_set.unequip(helmet)
        self.assertIsNot(equipment_set.head, helmet)

        fist = Weapons.Fist()  # Both a Main- and an OffHandEquipment
        equipment_set.equip(fist)
        self.assertIs(equipment_set.main_hand, fist)
        equipment_set.equip(fist, OffHandEquipment)
        self.assertIs(equipment_set.off_hand, fist)

        with self.assertRaises(ValueError):
            equipment_set.equip(object())  # type: ignore

    def test_database_roundtrip(self):
        """
        Save a played-in world and load it back: same map, same characters, same gear.
        """
        player = self.adapter.get_player(0)
        player.player_class = Actors.RaiderClass()
        player.pet_name, player.pet_fed_until, player.pet_care = (
            "Bibi",
            self.world.ticks + 100,
            2,
        )
        player.pet_kind = "dog"
        player.currency = 4321
        player.gain_experience(250)
        player.hit_points -= 7
        jezail = Jezail()
        player.equip(jezail)
        jezail.fire()  # a single shot, now empty
        helmet = Armor.Helmet()
        player.inventory.append(helmet)
        player.equip(
            helmet
        )  # worn from the backpack, as /inventory equip does: one helmet, not two
        player.stash.append(Jezail())
        balls = Weapons.MusketBalls()
        balls.take(3)
        player.stash.append(balls)
        player.stash_currency = 77
        player.pouch = Weapons.MusketBalls()
        player.hideout_level = 3
        player.prestige = 2
        player.side = "West"
        player.deaths = 2
        player.kills, player.extractions = 7, 3
        player.best_haul = 640
        player.achievements = {"first_blood", "home_alive"}
        self.adapter.start_raid(player, 60, depth=4)
        self.adapter.guild_settings[5] = GuildSettings(
            channels=[11, 12], digest_channel=12
        )
        for _ in self._move_randomly():
            pass
        player.camping = True  # after the moves, which break camp
        player.work_until = (
            10**9
        )  # and end shifts; one that outlasts the save's catch-up
        self.world.npcs = []
        wounded = Actors.Raider.generate(2)
        wounded.hit_points -= 3
        self.world.add_actor(wounded, self.world.wilds[0])
        self.world.add_actor(Actors.Animal.generate(1), self.world.wilds[1])
        warlord = Actors.Warlord.generate()
        warlord.hit_points -= 100  # wounds carry over: it never heals
        self.world.add_actor(warlord, self.world.wilds[2])
        shopper, store = self.adapter.get_player(1), self.world.starting_town.store
        shopper.currency = 10**6
        self.assertTrue(store.sell_item(0, shopper))  # the shelf is one short
        store.buy_item(
            shopper.inventory[-1], shopper
        )  # and it's back, at the end of the shelf
        store.sell_item(0, shopper)
        used = Weapons.Ammo9mm()
        used.take(5)
        shopper.inventory.append(used)
        store.buy_item(used, shopper)  # a part-used box on the shelf stays part-used
        stock = [
            (type(item), getattr(item, "quantity", None)) for item in store.inventory
        ]

        path = Path(self.temp_dir.name) / "roundtrip.db"
        database = Database(path)
        database.save(self.adapter)
        database.close()

        loaded = Database(path)
        adapter = loaded.load()
        self.assertIsNotNone(adapter)
        assert adapter is not None  # for the type checker
        loaded.close()

        self.assertEqual(adapter.world.seed, self.world.seed)
        self.assertEqual(
            [
                str(adapter.world.space_at(*space).terrain)
                for space in self.adapter.iter_spaces()
            ],
            [str(space.terrain) for space in self.adapter.iter_spaces()],
        )
        self.assertEqual(len(list(adapter.iter_registered())), self.NUM_USERS)
        town = adapter.world.space_at(*self.world.starting_town)
        assert isinstance(town, GameSpace.Town)
        self.assertEqual(
            [
                (type(item), getattr(item, "quantity", None))
                for item in town.store.inventory
            ],
            stock,
        )

        restored = adapter.get_player(0)
        self.assertEqual(restored.name, player.name)
        self.assertEqual(
            (restored.pet_name, restored.pet_fed_until, restored.pet_care),
            ("Bibi", player.pet_fed_until, 2),
        )
        self.assertEqual(restored.pet_kind, "dog")
        self.assertEqual(restored.currency, player.currency)
        self.assertEqual(restored.experience, player.experience)
        self.assertEqual(restored.level, player.level)
        self.assertEqual(restored.hit_points_max, player.hit_points_max)
        self.assertEqual(restored.hit_points, player.hit_points)
        self.assertIsInstance(restored.player_class, Actors.RaiderClass)
        assert isinstance(restored.weapon, Jezail)
        self.assertTrue(restored.weapon.is_empty)  # not reloaded by the restart
        box = restored.stash[1]
        assert isinstance(box, Weapons.MusketBalls)
        self.assertEqual(
            (box.quantity, box.base_value), (balls.quantity, balls.base_value)
        )
        self.assertEqual(box.quantity, Weapons.MusketBalls().quantity - 3)
        self.assertEqual([type(item) for item in restored.inventory], [Armor.Helmet])
        self.assertIs(
            restored.equipment_set.head, restored.inventory[0]
        )  # still worn, and the same one
        self.assertEqual(
            [type(item) for item in restored.stash], [Jezail, Weapons.MusketBalls]
        )
        self.assertEqual(restored.stash_currency, 77)
        self.assertIsInstance(restored.pouch, Weapons.MusketBalls)
        self.assertEqual(
            (restored.hideout_level, restored.prestige, restored.side), (3, 2, "West")
        )
        self.assertTrue(restored.camping)
        self.assertEqual(restored.work_until, 10**9)
        self.assertEqual(
            (restored.kills, restored.extractions, restored.best_haul), (7, 3, 640)
        )
        self.assertEqual(restored.achievements, {"first_blood", "home_alive"})
        self.assertEqual(
            [
                (
                    type(n),
                    type(n.body_type),
                    n.name,
                    n.hit_points,
                    n.currency,
                    n.location,
                )
                for n in adapter.world.npcs
            ],
            [
                (
                    type(n),
                    type(n.body_type),
                    n.name,
                    n.hit_points,
                    n.currency,
                    n.location,
                )
                for n in self.world.npcs
            ],
        )
        self.assertIsInstance(
            adapter.world.npcs[1].brain.current_state, Behavior.Fleeing
        )  # still an animal
        self.assertEqual(
            adapter.world.npcs[2].base_attack, Actors.BOSS_ATTACK
        )  # still a warlord
        assert player.auto_raid is not None
        self.assertEqual(
            restored.auto_raid, (player.auto_raid[0], 0, 4)
        )  # deaths aren't saved: counted afresh
        # Out of town, the walk home still reports a haul: what's gained since the restart.
        self.assertEqual(
            restored.raid_start is None, isinstance(restored.location, GameSpace.Town)
        )
        if (
            restored.raid_start is not None
        ):  # and the depth it pays for counts from where it stands
            self.assertEqual(
                restored.raid_deepest, adapter.world.danger_at(restored.location)
            )
        self.assertEqual(
            adapter.guild_settings,
            {5: GuildSettings(channels=[11, 12], digest_channel=12)},
        )
        self.assertEqual(
            (restored.location.x, restored.location.y),
            (player.location.x, player.location.y),
        )

    def test_database_migrates_a_save_that_predates_levelling(self):
        """CREATE TABLE IF NOT EXISTS never touches an existing table, so old worlds need the column added."""
        path = Path(self.temp_dir.name) / "old.db"
        database = Database(path)
        database.save(self.adapter)
        database.close()

        connection = sqlite3.connect(
            path
        )  # put the file back the way an older build left it
        connection.execute("ALTER TABLE character DROP COLUMN experience")
        connection.execute("ALTER TABLE character DROP COLUMN hideout_level")
        connection.execute("ALTER TABLE character DROP COLUMN prestige")
        connection.execute("ALTER TABLE character DROP COLUMN side")
        connection.execute("ALTER TABLE world DROP COLUMN ticks")
        connection.execute("ALTER TABLE world DROP COLUMN saved_at")
        connection.execute("ALTER TABLE character DROP COLUMN pet_name")
        connection.execute("ALTER TABLE character DROP COLUMN pet_fed_until")
        connection.execute("ALTER TABLE character DROP COLUMN pet_care")
        connection.execute("ALTER TABLE character DROP COLUMN pet_kind")
        connection.execute("ALTER TABLE npc DROP COLUMN brain")
        connection.execute("ALTER TABLE npc DROP COLUMN items")
        connection.execute(
            "PRAGMA user_version = 0"
        )  # an older build never numbered its files
        connection.commit()
        connection.close()

        migrated = Database(path)
        version = migrated.connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(
            version, len(MIGRATIONS)
        )  # caught up, so the steps don't run again
        adapter = migrated.load()
        self.assertIsNotNone(adapter)
        assert adapter is not None  # for the type checker
        migrated.save(adapter)  # the save path needs the column too
        migrated.close()

        self.assertEqual(adapter.get_player(0).experience, 0)
        self.assertEqual(adapter.get_player(0).level, 1)
        self.assertEqual(
            (adapter.get_player(0).hideout_level, adapter.get_player(0).prestige),
            (0, 0),
        )
        self.assertIsNone(adapter.get_player(0).side)
        self.assertIsNone(adapter.get_player(0).pet_name)
        self.assertEqual(adapter.get_player(0).pet_kind, "goat")

    def test_a_save_from_the_old_noise_rerolls_with_everyone_back_in_town(self):
        """The map moved to tcod's noise: an old save keeps its seed, gets the new thresholds, and nobody wakes up
        on a square that's water now."""
        path = Path(self.temp_dir.name) / "pnoise.db"
        database = Database(path)
        database.save(self.adapter)
        database.close()
        connection = sqlite3.connect(path)
        old = {
            "resolution_constant": 0.2,
            "water": 0.075,
            "grass": 0.3,
            "mountains": 0.4,
            "wilds": 0.1,
            "towns": 0.003,
        }
        connection.execute("UPDATE world SET gen_params = ?", (json.dumps(old),))
        connection.execute("UPDATE character SET x = 3, y = 4, camping = 1")
        connection.execute(
            "ALTER TABLE npc DROP COLUMN brain"
        )  # newer than that version
        connection.execute("ALTER TABLE npc DROP COLUMN items")
        connection.execute("PRAGMA user_version = 4")  # the version before the move
        connection.commit()
        connection.close()

        migrated = Database(path)
        adapter = migrated.load()
        assert adapter is not None
        self.assertEqual(adapter.world.gen_params.water, 0.22)
        self.assertEqual(adapter.world.gen_params.towns, 0.003)  # the rest kept
        self.assertEqual(
            migrated.connection.execute("SELECT count(*) FROM npc").fetchone()[0], 0
        )
        player = adapter.get_player(0)
        self.assertIs(player.location, adapter.world.starting_town)
        self.assertFalse(player.camping)
        migrated.save(adapter)  # and the next save writes the real square
        self.assertGreaterEqual(
            migrated.connection.execute("SELECT min(x) FROM character").fetchone()[0], 0
        )
        migrated.close()

    def test_a_new_save_file_starts_at_the_latest_schema_version(self):
        database = Database(Path(self.temp_dir.name) / "new.db")
        self.assertEqual(
            database.connection.execute("PRAGMA user_version").fetchone()[0],
            len(MIGRATIONS),
        )
        database.close()

    def test_database_loads_a_shelf_saved_as_bare_class_paths(self):
        """Before shelf items kept their state, a store row listed class paths alone."""
        path = Path(self.temp_dir.name) / "old_shelf.db"
        town = self.world.starting_town
        database = Database(path)
        database.save(self.adapter)
        database.connection.execute(
            "INSERT OR REPLACE INTO store VALUES (?, ?, ?)",
            (town.x, town.y, '["Discordia.GameLogic.Weapons.Ammo9mm"]'),
        )
        database.connection.commit()
        adapter = database.load()
        database.close()
        assert adapter is not None  # for the type checker
        loaded_town = adapter.world.space_at(town.x, town.y)
        assert isinstance(loaded_town, GameSpace.Town)
        shelf = loaded_town.store.inventory
        self.assertEqual(
            [(type(i), getattr(i, "quantity", None)) for i in shelf],
            [(Weapons.Ammo9mm, Weapons.Ammo9mm().quantity)],
        )

    def test_loading_pays_hideouts_for_the_downtime(self):
        """A restart moves the clock on by however long the save sat on disk, so idle income isn't lost."""
        player = self.adapter.get_player(0)
        player.hideout_level, player.stash_currency = 2, 0
        path = Path(self.temp_dir.name) / "downtime.db"
        database = Database(path)
        database.save(self.adapter)
        down = (
            3 * Actors.HIDEOUT_PAY_TICKS * 5
        )  # three pay days, at the default 5 seconds a tick
        database.connection.execute(
            "UPDATE world SET ticks = 0, saved_at = saved_at - ?", (down,)
        )
        database.connection.commit()

        adapter = database.load(tick_seconds=5)
        database.close()
        assert adapter is not None
        self.assertEqual(
            adapter.get_player(0).stash_currency, 3 * 2 * Actors.HIDEOUT_INCOME
        )

    def test_database_starts_empty(self):
        """
        A database nobody has saved to yet has no world to hand back
        """
        database = Database(Path(self.temp_dir.name) / "empty.db")
        self.assertIsNone(database.load())
        database.close()

    def test_astar_pathfinding(self):
        for x in range(
            0, self.WORLD_WIDTH, GameSpace.CHUNK_SIZE
        ):  # all of it, for more towns
            for y in range(0, self.WORLD_HEIGHT, GameSpace.CHUNK_SIZE):
                self.world.space_at(x, y)
        start = self.world.starting_town
        found_path = None
        end_index = 1
        for end_index in range(end_index, len(self.world.towns) - 1):
            end = self.world.towns[end_index]
            found_path = GameSpace.AStarPathfinder(self.world).astar(start, end)
            if found_path:
                found_path = list(found_path)
                break
        if not found_path:
            self.fail("no path found")
        for space in found_path:
            self.world.space_at(space.x, space.y).terrain = GameSpace.NullTerrain()
        if end_index > 1:
            LOG.info(f"end_index: {end_index}")

    def test_function_closest(self):
        start = self.world.starting_town
        town_list = start.closest(self.world.towns, size=len(self.world.towns))  # type: ignore
        min_dist = 0
        self.assertTrue(len(self.world.towns) > 0, "No towns")
        self.assertTrue(len(town_list) > 0, "closest doesn't work")
        for town in town_list:
            LOG.info(f"Distance: {start.distance(town)}")
            self.assertGreaterEqual(start.distance(town), min_dist)
            min_dist = start.distance(town)

    def test_body_types(self):
        body_codes = [body().size_code for body in Actors.BodyType.__subclasses__()]
        sort = sorted(body_codes)
        self.assertEqual(body_codes, sort)

    def test_different_classes(self):
        for idx in range(self.NUM_USERS):
            player = self.adapter.get_player(idx)
            new_class: PlayerClass = random.choice(PlayerClass.__subclasses__())()
            player.player_class = new_class
            self.assertEqual(player.hit_points_max, new_class.hit_points_max_base)
        for _ in range(50):
            for _ in self._move_randomly():
                pass

    def test_jezail_buff(self):
        user: PlayerCharacter = next(self.adapter.iter_players())
        rifle = Jezail()
        user.equip(rifle)
        dmg1 = rifle.calc_damage(1)
        user.location.terrain = MountainTerrain()
        dmg2 = rifle.calc_damage(1)
        self.assertTrue(dmg2 == 2 * dmg1)
