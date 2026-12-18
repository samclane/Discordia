"""
Unit tests for the parts of the game rules that don't need a rendered world: weapon maths, geometry,
equipment, stores, events, and the adapter's error contract.

test_all.py already drives a full 100x100 world; these stay small and fast on purpose.
"""

import random
from collections import Counter
from itertools import product
from pathlib import Path

import pytest

from Discordia.GameLogic import (
    Actors,
    Armor,
    Behavior,
    Data,
    Events,
    GameSpace,
    Items,
    Weapons,
)
from Discordia.GameLogic.GameSpace import (
    DIRECTION_VECTORS,
    GrassTerrain,
    MountainTerrain,
    NullTerrain,
    SandTerrain,
    Space,
    Store,
    Town,
    WaterTerrain,
    Wilds,
)
from Discordia.GameLogic.Items import (
    ChestArmorAbstract,
    EquipmentSet,
    MainHandEquipment,
)
from Discordia.Interface.Database import MIGRATIONS, Database
from Discordia.Interface.WorldAdapter import (
    AlreadyRegisteredException,
    attack_text,
    CombatException,
    InvalidSpaceException,
    move_text,
    NoEncounterException,
    NoMerchantException,
    NoWeaponEquippedException,
    NotRegisteredException,
    WorldAdapter,
)

WORLD_SIZE = 40
WORLD_SEED = 0


@pytest.fixture
def adapter() -> WorldAdapter:
    """A small world with one registered player. Fresh per test: the tests below move and maim him."""
    world = GameSpace.World("Test World", WORLD_SIZE, WORLD_SIZE, seed=WORLD_SEED)
    for x in range(
        0, WORLD_SIZE, GameSpace.CHUNK_SIZE
    ):  # generate all of it, not just round the spawn
        for y in range(0, WORLD_SIZE, GameSpace.CHUNK_SIZE):
            world.space_at(x, y)
    adapter = WorldAdapter(world)
    adapter.register_player(1, "Tester")
    return adapter


# --- Weapon construction: the constructors are the only validation these have -------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_damage": -1},
        {"base_damage": 1, "range_": 0},
        {"base_damage": 1, "range_falloff": 1.5},
        {"base_damage": 1, "range_falloff": -0.1},
        {"base_damage": 1, "capacity": 0},
    ],
)
def test_projectile_weapon_rejects_nonsense(kwargs):
    with pytest.raises(ValueError):
        Weapons.ProjectileWeapon(
            projectile_type=Weapons.ProjectileType.Bullet, **kwargs
        )


def test_shotgun_needs_at_least_two_pellets():
    with pytest.raises(ValueError):
        Weapons.Shotgun(pellet_count=1, caliber=Weapons.Caliber.MM_762, base_damage=5)


def test_burst_fire_requires_a_burst_capable_action():
    with pytest.raises(ValueError):
        Weapons.Firearm(
            caliber=Weapons.Caliber.MM_762,
            action=Weapons.FiringAction.SemiAutomatic,
            burst_size=3,
            capacity=30,
            base_damage=5,
        )


def test_single_shot_capacity_forces_single_shot_action():
    musket = Weapons.Jezail()
    assert musket.is_single_shot
    assert musket.action == Weapons.FiringAction.SingleShot


def test_melee_weapon_chances_must_be_probabilities():
    with pytest.raises(ValueError):
        Weapons.BladedWeapon(bleed_chance=2.0, bleed_factor=0.5, base_damage=1)
    with pytest.raises(ValueError):
        Weapons.BluntWeapon(cripple_chance=-1.0, base_damage=1)


# --- Firing --------------------------------------------------------------------------------------


def test_firing_drains_the_magazine_and_reload_refills_it():
    revolver = Weapons.WeblyRevolver()
    assert not revolver.is_empty
    for _ in range(revolver.capacity):
        revolver.on_damage()
    assert revolver.is_empty
    assert revolver.current_capacity == 0
    actor = Actors.PlayerCharacter(parent_world=None, name="Tester")
    actor.inventory.append(Items.Ammo(caliber=revolver.caliber, quantity=6))
    revolver.reload(actor)
    assert revolver.current_capacity == revolver.capacity
    assert actor.inventory.has_item(Items.Ammo(caliber=revolver.caliber)) is False


def test_burst_fire_costs_a_burst_worth_of_ammo_and_pays_a_burst_worth_of_damage():
    rifle = Weapons.AK47()
    rifle.burst_size = 3
    before = rifle.current_capacity
    rifle.on_damage()
    assert rifle.current_capacity == before - 3
    assert rifle.damage == 3 * rifle._base_damage


def test_damage_falls_off_with_distance():
    rifle = Weapons.AK47()  # 35% falloff per square
    assert rifle.calc_damage(0) == rifle.damage
    assert rifle.calc_damage(1) < rifle.calc_damage(0)
    assert rifle.calc_damage(5) < rifle.calc_damage(1)


def test_selective_fire_toggles_between_semi_and_full_auto():
    rifle = Weapons.AK47()
    rifle.toggle_action()
    assert rifle.action == Weapons.FiringAction.SemiAutomatic
    rifle.toggle_action()
    assert rifle.action == Weapons.FiringAction.FullyAutomatic


def test_unmountable_machine_guns_refuse_to_be_mounted():
    bipodless = Weapons.MachineGun(
        mountable=False,
        caliber=Weapons.Caliber.MM_762,
        action=Weapons.FiringAction.FullyAutomatic,
        capacity=100,
        base_damage=10,
    )
    with pytest.raises(AttributeError):
        bipodless.mounted = True

    minimi = Weapons.FNMinimi()
    minimi.mounted = True
    assert minimi.mounted


# --- Spaces and terrain ---------------------------------------------------------------------------


def test_space_rejects_negative_coordinates():
    with pytest.raises(ValueError):
        Space(-1, 0)


def test_moving_off_the_top_left_clamps_to_the_origin():
    assert Space(0, 0) + DIRECTION_VECTORS["nw"] == (0, 0)
    assert Space(3, 3) - (5, 1) == (0, 2)


def test_space_unpacks_as_a_coordinate_pair():
    space = Space(4, 7)
    assert tuple(space) == (4, 7)
    assert (space[0], space[1]) == (4, 7)
    with pytest.raises(ValueError):
        space[2]


def test_distance_is_euclidean():
    assert Space(0, 0).distance((3, 4)) == 5


def test_terrain_knows_which_neighbours_match_it(adapter):
    """The renderer kerbs a park or a canal from these bits, so they have to agree with the map."""
    world = adapter.world
    for space in [
        world.space_at(x, y) for x in range(5, 35, 7) for y in range(5, 35, 7)
    ]:
        expected = sum(
            1 << bit
            for bit, (dx, dy) in enumerate(GameSpace.NEIGHBOURS)
            if world.space_at(space.x + dx, space.y + dy).terrain.name
            == space.terrain.name
        )
        assert space.terrain.neighbours == expected


def test_wilds_pick_a_sprite_by_position():
    """Mixed sprites so the wilds aren't one tree stamped everywhere, but steady between redraws."""
    paths = {Wilds(x, 0, "Somewhere").sprite_path for x in range(50)}
    assert len(paths) == GameSpace.WILDS_SPRITES
    assert all(path.is_file() for path in paths)
    assert Wilds(3, 4, "A").sprite_path == Wilds(3, 4, "B").sprite_path


def test_terrain_cost_ranks_the_going_underfoot():
    costs = [
        GrassTerrain().cost,
        SandTerrain().cost,
        WaterTerrain().cost,
        MountainTerrain().cost,
    ]
    assert costs == sorted(costs)
    assert NullTerrain().cost > max(costs)
    assert not NullTerrain().walkable
    assert not WaterTerrain().buildable and not MountainTerrain().buildable


# --- Equipment ------------------------------------------------------------------------------------


def test_armor_count_sums_every_worn_piece():
    equipment_set = EquipmentSet()
    assert equipment_set.armor_count == 0
    equipment_set.equip(ChestArmorAbstract(armor_count=5))
    equipment_set.equip(Items.HeadArmorAbstract(armor_count=2))
    assert equipment_set.armor_count == 7


def test_armor_soaks_damage_before_hit_points():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.equip(ChestArmorAbstract(armor_count=5))
    character.take_damage(12)
    assert character.hit_points == character.hit_points_max - 7


def test_hit_points_never_exceed_the_maximum():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.hit_points = 10 * character.hit_points_max
    assert character.hit_points == character.hit_points_max


def test_changing_class_resets_the_health_pool():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.take_damage(10)
    character.player_class = Actors.Soldier()
    assert (
        character.hit_points
        == character.hit_points_max
        == Actors.Soldier().hit_points_max_base
    )


def test_unequipping_a_weapon_leaves_the_character_their_fists():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    rifle = Weapons.Jezail()
    character.equip(rifle)
    character.unequip(rifle)
    assert isinstance(
        character.weapon, Weapons.Fist
    ), "an empty hand punches, like a new character's"
    character.unequip(character.weapon)  # and you can't take your fists off
    assert isinstance(character.weapon, Weapons.Fist)


def test_equipping_reports_itself_to_the_item():
    rifle = Weapons.Jezail()
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.equip(rifle)
    assert rifle.is_equipped and rifle.player is character
    character.unequip(rifle)
    assert not rifle.is_equipped and rifle.player is None


def test_a_character_is_only_registered_once_it_stands_somewhere():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    assert not character.registered
    character.location = Space(1, 1)
    assert character.registered


# --- Towns and stores -------------------------------------------------------------------------------


def test_the_inn_heals_you_up():
    town = Town(1, 1, "Testville")
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.take_damage(20)
    response = town.inn_event(character)
    assert response.is_successful
    assert character.hit_points == character.hit_points_max


def test_recruiting_promotes_you_once():
    town = Town(1, 1, "Fort Test", industry=GameSpace.EasternMilitaryBase())
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")

    assert town.recruit(character).is_successful
    assert (
        isinstance(character.player_class, Actors.Soldier) and character.side == "East"
    )
    assert town.recruit(character).failed  # already a Solider; nothing left to offer
    assert (
        Town(1, 1, "Camp", industry=GameSpace.WesternMilitaryBase())
        .recruit(character)
        .failed
    )
    assert character.side == "East"  # no changing sides at the other base


def test_turning_raider_drops_your_side_and_keeps_your_wounds():
    character = Actors.PlayerCharacter(parent_world=None, name="Deserter")
    Town(1, 1, "Camp", industry=GameSpace.WesternMilitaryBase()).recruit(character)
    assert character.side == "West"
    character.take_damage(30)
    assert character.turn_raider() == " That makes you a Raider."
    assert (
        isinstance(character.player_class, Actors.RaiderClass)
        and character.side is None
    )
    assert (character.hit_points, character.hit_points_max) == (
        45,
        60,
    )  # a Soldier's 75 less the hit: no healing
    assert character.turn_raider() == ""  # already one


def test_a_wanderer_town_cannot_promote_a_wanderer():
    town = Town(
        1, 1, "Sleepy Hollow", industry=GameSpace.NullIndustry()
    )  # no trade, so nothing to learn
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    assert town.recruit(character).failed


@pytest.mark.parametrize(
    "industry, trained",
    [
        (GameSpace.MiningIndustry, Actors.Scavenger),
        (GameSpace.FarmingIndustry, Actors.Medic),
        (GameSpace.WoodworkingIndustry, Actors.Scout),
        (GameSpace.SmithingIndustry, Actors.Fixer),
    ],
)
def test_each_trade_town_trains_its_own_class(industry, trained):
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    told = Town(1, 1, "T", industry=industry()).recruit(character)
    assert isinstance(character.player_class, trained) and told.text.endswith(
        trained.perk
    )
    assert Path(character.player_class.sprite_path).is_file()


def test_a_scavenger_finds_one_more_salvage(adapter):
    player = adapter.get_player(1)

    def salvage():
        player.inventory = Actors.Inventory()
        GameSpace.Cache(0, 0).run_event(player)
        return sum(isinstance(i, Items.Salvage) for i in player.inventory)

    plain = salvage()
    player.player_class = Actors.Scavenger()
    assert salvage() == plain + 1


def test_a_medic_camps_twice_as_fast_and_a_scout_sees_further():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    sight = character.fov
    character.player_class = Actors.Medic()
    assert character.camp_heal == 2 * max(
        1, round(character.hit_points_max * Actors.CAMP_HEAL_SHARE)
    )
    character.player_class = Actors.Scout()
    assert character.fov == sight + 1


def test_a_fixer_sells_for_a_quarter_more():
    def sale(player_class):
        character = Actors.PlayerCharacter(parent_world=None, name="Seller")
        character.player_class = player_class
        rifle = Weapons.AK47()
        character.inventory.append(rifle)
        return Store().buy_item(rifle, character)

    assert sale(Actors.Fixer()) == int(sale(Actors.WandererClass()) * 1.25)


def test_store_price_follows_the_price_ratio():
    store = Store()
    store.price_ratio = 2.0
    rifle = Weapons.AK47()
    assert store.get_price(rifle) == 2 * rifle.base_value


def test_a_soldier_pays_less_at_their_own_base_and_more_at_the_other():
    east = GameSpace.Town(
        0,
        0,
        "Bagram",
        industry=GameSpace.EasternMilitaryBase(),
        store=Store([Weapons.AK47()]),
    )
    west = GameSpace.Town(1, 0, "Camp", industry=GameSpace.WesternMilitaryBase())
    market = GameSpace.Town(2, 0, "Bazaar", industry=GameSpace.MiningIndustry())
    soldier = Actors.PlayerCharacter(parent_world=None, name="Ivan")
    east.recruit(soldier)
    wanderer = Actors.PlayerCharacter(parent_world=None, name="Abdul")
    rifle = east.store.inventory[0]
    full = rifle.base_value

    assert soldier.side == "East" and east.store.side == "East"
    assert east.store.get_price(rifle, soldier) == int(full * 0.8)
    assert west.store.get_price(rifle, soldier) == int(full * 1.2)
    assert market.store.get_price(rifle, soldier) == full  # a trade town takes no side
    assert east.store.get_price(rifle, wanderer) == east.store.get_price(rifle) == full
    soldier.currency = int(
        full * 0.8
    )  # exactly the discounted price: the sale charges what the listing said
    assert east.store.sell_item(0, soldier) and soldier.currency == 0


def test_store_refuses_a_bad_index_or_an_empty_wallet():
    rifle = Weapons.AK47()
    store = Store([rifle])
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")

    assert not store.sell_item(99, character)
    character.currency = 0
    assert not store.sell_item(0, character)
    assert rifle in store.inventory


def test_buying_moves_the_item_and_the_money():
    rifle = Weapons.AK47()
    store = Store([rifle])
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.currency = 10_000
    purse = character.currency

    assert store.sell_item(0, character)
    assert rifle in character.inventory and rifle not in store.inventory
    assert character.currency == purse - store.get_price(rifle)


def test_selling_back_returns_the_item_to_the_shelf():
    rifle = Weapons.AK47()
    store = Store([])
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.inventory.append(rifle)
    purse = character.currency

    price = store.buy_item(rifle, character)
    assert rifle in store.inventory and rifle not in character.inventory
    assert character.currency == purse + price


def test_selling_what_you_hold_takes_it_out_of_your_hands():
    """Or you'd keep firing a gun the store has on its shelf, and could buy it back for a second one."""
    rifle = Weapons.AK47()
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.inventory.append(rifle)
    character.equip(rifle)
    Store([]).buy_item(rifle, character)
    assert isinstance(character.weapon, Weapons.Fist) and not rifle.is_equipped


# --- Wilds and events -------------------------------------------------------------------------------


def test_adding_events_eats_into_the_do_nothing_chance():
    wilds = Wilds(1, 1, "The Nowhere")
    assert wilds.null_event.probability == 1.0

    event = Events.MerchantEvent(0.25, "<test>", Store())
    wilds.add_event(event)
    assert wilds.null_event.probability == pytest.approx(0.75)
    assert sum(e.probability for e in wilds.events) == pytest.approx(1.0)


def test_an_event_can_never_be_more_likely_than_whats_left():
    wilds = Wilds(1, 1, "The Nowhere")
    wilds.add_event(Events.MerchantEvent(5.0, "<greedy>", Store()))
    assert wilds.null_event.probability == 0
    assert wilds.events[-1].probability == 1.0


def test_a_quiet_wilds_reports_that_nothing_happened():
    """The null event runs empty: callers read 'no responses' as 'nothing to narrate'."""
    wilds = Wilds(1, 1, "The Nowhere")
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    assert wilds.run_event(character) == []


def test_wilds_go_quiet_after_an_event_then_restock(adapter):
    world, player = adapter.world, adapter.get_player(1)
    wilds = Wilds(1, 1, "The Strip")
    enemy = Actors.NPC(None, 1, "Mook")
    wilds.add_event(Events.CombatEvent(1.0, "<test>", [enemy]))  # certain to happen
    player.equip(Weapons.Hammer())
    assert wilds.run_event(player) and enemy.is_dead
    assert wilds.run_event(player) == []  # quiet: the body isn't there to loot twice
    world.ticks += GameSpace.WILDS_QUIET_TICKS
    wilds.level = 1
    wilds.run_event(player)  # restocked: fresh events, not the old fight
    assert all(enemy not in getattr(e, "enemies", []) for e in wilds.events)


def test_combat_ends_with_the_enemies_dead_and_their_kit_looted(adapter):
    enemy = Actors.NPC(None, 1, "Mook")
    enemy.inventory.append(Armor.Helmet())
    event = Events.CombatEvent(1.0, "<test>", [enemy])
    character = adapter.get_player(1)
    character.equip(Weapons.Hammer())

    responses = list(event.run(character))
    assert enemy.is_dead
    assert responses[-1].is_successful
    assert any(isinstance(item, Armor.Helmet) for item in character.inventory)


def test_the_wilds_get_rougher_the_further_you_go_from_the_spawn(adapter):
    """Levels were measured from a placeholder town at (0, 0), so a spawn anywhere else was ringed
    by wilds far too rough for a character who starts with fists."""
    world = adapter.world
    spawn = world.starting_town
    near = [wilds.level for wilds in world.wilds if spawn.distance(wilds) <= 8]
    far = [wilds.level for wilds in world.wilds if spawn.distance(wilds) >= 20]
    assert near and far

    assert min(near) == 1  # somewhere fightable on day one
    assert sum(near) / len(near) < sum(far) / len(far)
    assert 1 <= min(near) and max(far) <= GameSpace.WILDS_MAX_LEVEL


def test_danger_is_clamped_to_the_range_whatever_the_roll(adapter):
    world = adapter.world
    corners = [
        (0, 0),
        (world.width - 1, 0),
        (0, world.height - 1),
        (world.width - 1, world.height - 1),
    ]
    edge = Space(*max(corners, key=world.starting_town.distance))

    at_home = [world.danger_level(world.starting_town) for _ in range(50)]
    at_the_edge = [world.danger_level(edge) for _ in range(50)]
    assert min(at_home + at_the_edge) >= 1
    assert max(at_home + at_the_edge) <= GameSpace.WILDS_MAX_LEVEL
    assert sum(at_home) < sum(at_the_edge)


def test_a_world_too_small_to_roll_a_town_still_gets_one():
    """Town placement is a per-tile dice roll: a small map can roll none, and spawning needs one."""
    world = GameSpace.World("Pebble", 8, 8, seed=7)
    assert world.towns
    assert world.starting_town in world.towns


def test_a_planted_town_only_goes_on_open_dry_ground():
    world = GameSpace.World("Pebble", 8, 8, seed=7)
    grass = GameSpace.GrassTerrain()
    assert world.is_space_buildable(GameSpace.Space(1, 1, grass))
    taken = [
        GameSpace.Town(1, 1, "T", terrain=grass),
        GameSpace.Wilds(1, 1, "W", grass),
        GameSpace.Cache(1, 1, grass),
        GameSpace.Extract(1, 1, grass),
    ]
    assert not any(
        map(world.is_space_buildable, taken)
    )  # a fallback town never paves over a cache or exit
    assert not world.is_space_buildable(GameSpace.Space(1, 1, WaterTerrain()))


def _describe(world, cx, cy):
    rows = world.loaded_chunk(cx, cy)
    return [
        (type(s).__name__, s.name, s.terrain.name, s.terrain.neighbours)
        for row in rows
        for s in row
    ]


def test_a_chunk_comes_out_the_same_whatever_order_it_is_explored_in():
    """A save is only the seed, so a chunk must regenerate identically however players wandered into it."""
    one = GameSpace.World("Twin", 200, 200, seed=3)
    two = GameSpace.World("Twin", 200, 200, seed=3)
    one.space_at(0, 0)
    one.space_at(199, 199)
    two.space_at(199, 199)
    two.space_at(0, 0)
    for cx, cy in [(0, 0), (6, 6)]:
        assert _describe(one, cx, cy) == _describe(two, cx, cy)


def test_caches_sit_far_from_towns_and_each_other_and_pay_out_once():
    world = GameSpace.World("Stash", 640, 640, seed=5)
    for cx in range(640 // GameSpace.CHUNK_SIZE):
        for cy in range(640 // GameSpace.CHUNK_SIZE):
            world.space_at(cx * GameSpace.CHUNK_SIZE, cy * GameSpace.CHUNK_SIZE)
    caches = [
        space
        for chunk in world.loaded_chunks()
        for row in world.loaded_chunk(*chunk) or []
        for space in row
        if isinstance(space, GameSpace.Cache)
    ]
    assert len(caches) >= 3
    for cache in caches:
        assert cache.terrain.walkable and cache.level >= 1
        assert min(map(cache.distance, world.towns)) >= GameSpace.CACHE_TOWN_DISTANCE
        others = [c for c in caches if c is not cache]
        assert min(map(cache.distance, others)) > 2 * GameSpace.CHUNK_SIZE

    player = Actors.PlayerCharacter(parent_world=world, name="Finder")
    world.add_actor(player)
    money = player.currency
    [found] = caches[0].run_event(player)
    assert found.currency > 0 and player.currency == money + found.currency
    [again] = caches[0].run_event(player)
    assert again.currency == 0 and "emptied" in again.text


def test_a_minecraft_sized_world_only_generates_where_somebody_goes():
    world = GameSpace.World("Vast", 30_000_000, 30_000_000, seed=1)
    assert len(world.loaded_chunks()) <= (2 * GameSpace.SPAWN_SEARCH_RINGS + 1) ** 2
    # Measured from the spawn, not as a share of the map: a share would make all of this level 1.
    far = Space(
        world.starting_town.x + 10 * GameSpace.DANGER_TILES_PER_LEVEL,
        world.starting_town.y,
    )
    assert world.danger_level(far) == GameSpace.WILDS_MAX_LEVEL

    player = Actors.PlayerCharacter(parent_world=world, name="Explorer")
    world.add_actor(player)
    before = len(world.loaded_chunks())
    for _ in range(GameSpace.CHUNK_SIZE + 1):
        player.attempt_move(DIRECTION_VECTORS["e"])
    assert len(world.loaded_chunks()) > before


def test_terrain_covers_the_shares_it_was_tuned_for():
    """The thresholds were set on tcod's Simplex noise to give the mix the old pnoise3 maps had: water 18%, grass 29%,
    mountains 3%, ruins and plazas 5% each, the rest paving. Roads then took 3% from all of those but mountains.
    """
    kinds, n = Counter(), 0
    for seed in range(3):
        world = GameSpace.World("Mix", 384, 384, seed=seed)
        for cx, cy in product(range(4, 10), repeat=2):
            world.space_at(cx * GameSpace.CHUNK_SIZE, cy * GameSpace.CHUNK_SIZE)
            chunk = world.loaded_chunk(cx, cy)
            assert chunk is not None
            for row in chunk:
                kinds.update(type(space.terrain).__name__ for space in row)
                n += len(row)
    share = {kind: 100 * count / n for kind, count in kinds.items()}
    assert 13 < share["WaterTerrain"] < 24 and 23 < share["GrassTerrain"] < 35, share
    assert (
        1 < share["MountainTerrain"] < 6
        and 3 < share["RuinsTerrain"] < 8
        and 3 < share["PlazaTerrain"] < 8
    ), share
    assert 1.5 < share["RoadTerrain"] + share["BridgeTerrain"] < 5, share


def test_generating_a_chunk_leaves_the_game_dice_alone():
    """Otherwise who explores first would change every fight after it."""
    world = GameSpace.World("Dice", 1000, 1000, seed=5)
    state = random.getstate()
    world.space_at(999, 999)
    assert random.getstate() == state


def test_killing_an_npc_pays_out_its_money_once(adapter):
    enemy = Actors.NPC(None, 1, "Mook")
    enemy.currency = 40
    event = Events.CombatEvent(1.0, "<test>", [enemy])
    character = adapter.get_player(1)
    character.equip(Weapons.Hammer())
    purse = character.currency

    responses = list(event.run(character))
    assert character.currency == purse + 40
    assert enemy.currency == 0  # the corpse is empty now
    assert any("$40" in response.text for response in responses)


def test_a_generated_npc_is_worth_more_at_a_higher_level():
    """Averaged: the draw is normal, so a single pair can invert."""
    low = [Actors.NPC.generate(1).currency for _ in range(50)]
    high = [Actors.NPC.generate(10).currency for _ in range(50)]
    assert all(money >= 0 for money in low + high)
    assert sum(high) > sum(low)


@pytest.mark.parametrize("level", [0, 1, 2, 10])
def test_a_generated_npc_always_spawns_able_to_fight(level):
    """Wilds levels start at 0, and an NPC with no hit points starts below Aggressive.flee_at."""
    npcs = [Actors.NPC.generate(level) for _ in range(30)]
    assert all(npc.hit_points > 0 for npc in npcs)
    assert all(npc.hit_points == npc.hit_points_max for npc in npcs)
    assert not any(npc.is_dead for npc in npcs)


def test_levelling_raises_the_ceiling_and_hands_over_the_difference():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.take_damage(10)
    hurt = character.hit_points
    ceiling = character.hit_points_max

    assert character.gain_experience(Actors.EXPERIENCE_PER_LEVEL) == 1
    assert character.level == 2
    assert character.hit_points_max == ceiling + Actors.HIT_POINTS_PER_PLAYER_LEVEL
    assert character.hit_points == hurt + Actors.HIT_POINTS_PER_PLAYER_LEVEL


def test_experience_below_the_next_level_changes_nothing_but_the_tally():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    ceiling = character.hit_points_max

    assert character.gain_experience(Actors.EXPERIENCE_PER_LEVEL - 1) == 0
    assert character.level == 1
    assert character.hit_points_max == ceiling
    assert character.experience_to_next_level == 1


def test_changing_class_keeps_the_levels_you_earned():
    """Recruiting in a town resets hit points from the class base, which used to be the whole story."""
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.gain_experience(2 * Actors.EXPERIENCE_PER_LEVEL)
    character.player_class = Actors.Soldier()

    assert character.level == 3
    assert (
        character.hit_points_max
        == Actors.Soldier().hit_points_max_base + 2 * Actors.HIT_POINTS_PER_PLAYER_LEVEL
    )


def test_a_kill_pays_experience_and_announces_a_level(adapter):
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    mook = Actors.NPC(None, 2 * Actors.EXPERIENCE_PER_LEVEL, "Mook")
    adapter.world.add_actor(mook, player.location)
    mook.take_damage(mook.hit_points_max)  # the hammer would take a while

    response = GameSpace.PlayerActionResponse(source=player)
    phrase = player.loot(mook, response)
    assert player.experience == Actors.EXPERIENCE_PER_LEVEL
    assert player.level == 2
    assert "XP" in phrase and "level 2" in phrase


def test_a_first_kill_earns_an_achievement_once_on_the_next_tick(adapter):
    player = adapter.get_player(1)
    mook = Actors.NPC(None, 10, "Mook")
    adapter.world.add_actor(mook, player.location)
    mook.take_damage(mook.hit_points_max)
    player.loot(mook, GameSpace.PlayerActionResponse(source=player))
    assert player.kills == 1 and "first_blood" not in player.achievements

    news = [e.text for e in adapter.world.tick() if e.target is player]
    assert "Achievement: First blood. Kill something out past the towns." in news
    assert "first_blood" in player.achievements
    assert (player, f"{player.name} earned First blood.") in adapter.world.announcements
    adapter.world.announcements.clear()
    assert not any("First blood" in e.text for e in adapter.world.tick())
    assert adapter.world.announcements == []


def test_a_kill_below_your_level_pays_its_share_of_your_level(adapter):
    player = adapter.get_player(1)
    player.gain_experience(3 * Actors.EXPERIENCE_PER_LEVEL)  # level 4
    mook = Actors.NPC(None, Actors.HIT_POINTS_PER_LEVEL, "Mook")  # level 1
    adapter.world.add_actor(mook, player.location)
    before = player.experience
    player.loot(mook, GameSpace.PlayerActionResponse(source=player))
    assert player.experience - before == Actors.HIT_POINTS_PER_LEVEL // 2 // 4


def test_a_generated_npc_is_tougher_at_a_higher_level():
    """Averaged, and on consecutive levels: the old curve floored 1 and 2 to the same value."""
    weak = sum(Actors.NPC.generate(1).hit_points for _ in range(50))
    strong = sum(Actors.NPC.generate(2).hit_points for _ in range(50))
    assert strong > weak


def _encounter(adapter, npc_hit_points=25, currency=60):
    """Park a stranger on the player, the way stepping into the wilds does."""
    player = adapter.get_player(1)
    npc = Actors.NPC(adapter.world, npc_hit_points, "Stranger")
    npc.currency = currency
    event = Events.EncounterEvent(1.0, "<test>", npc)
    list(event.run(player))
    return player, npc, event


def test_an_encounter_waits_for_the_player_to_decide(adapter):
    player, _, event = _encounter(adapter)
    assert player.pending_event is event


def test_walking_on_is_how_you_ignore_a_stranger(adapter):
    player, _, _ = _encounter(adapter)
    player.attempt_move(DIRECTION_VECTORS["n"])
    assert player.pending_event is None


def test_talking_to_a_stranger_gets_you_directions(adapter):
    player, _, event = _encounter(adapter)
    (response,) = event.resolve(player, "talk")

    nearest = min(
        (town for town in adapter.world.towns if town != player.location),
        key=player.location.distance,
    )
    assert nearest.name in response.text
    assert player.pending_event is None  # one encounter, one outcome


def test_ignoring_a_stranger_costs_nothing(adapter):
    player, npc, event = _encounter(adapter)
    purse, health = player.currency, player.hit_points

    (response,) = event.resolve(player, "ignore")
    assert response.is_successful
    assert (player.currency, player.hit_points) == (purse, health)
    assert npc.currency == 60  # they keep what they had


def test_robbing_a_stranger_who_loses_takes_their_money(adapter, monkeypatch):
    player, npc, event = _encounter(adapter)
    purse = player.currency
    monkeypatch.setattr(Events.random, "random", lambda: 0.0)  # always beats the odds

    (response,) = event.resolve(player, "rob")
    assert response.is_successful
    assert player.currency == purse + 60
    assert npc.currency == 0
    assert response.text.endswith(
        "$60 off Stranger and leave them in the dirt. That makes you a Raider."
    )
    assert isinstance(player.player_class, Actors.RaiderClass)


def test_robbing_a_stranger_who_wins_hurts(adapter, monkeypatch):
    player, npc, event = _encounter(adapter, npc_hit_points=100, currency=60)
    purse, health = player.currency, player.hit_points
    monkeypatch.setattr(Events.random, "random", lambda: 1.0)  # never beats the odds

    (response,) = event.resolve(player, "rob")
    assert response.failed
    assert player.currency == purse
    assert npc.currency == 60
    assert player.hit_points == health - 20  # a fifth of what the stranger can take
    assert isinstance(
        player.player_class, Actors.WandererClass
    )  # a failed robbery makes no raider


def test_an_encounter_refuses_a_choice_it_does_not_offer(adapter):
    player, _, event = _encounter(adapter)
    with pytest.raises(ValueError):
        event.resolve(player, "befriend")
    assert player.pending_event is event  # still waiting


def test_choosing_with_nobody_waiting_raises(adapter):
    player = adapter.get_player(1)
    with pytest.raises(NoEncounterException):
        adapter.resolve_encounter(player, "talk")


def test_a_generated_merchant_carries_a_handful_of_goods_at_a_markup():
    merchant = Events.MerchantEvent.generate(3)
    assert 0 < len(merchant.store.inventory) <= Events.MerchantEvent.MAX_STOCK
    assert merchant.store.price_ratio == Events.MerchantEvent.MARKUP

    item = merchant.store.inventory[0]
    assert merchant.store.get_price(item) > Store([item]).get_price(item)  # town price


def test_buying_from_a_trader_on_the_road(adapter):
    player = adapter.get_player(1)
    hammer = Weapons.Hammer()
    store = Store([hammer])
    store.price_ratio = Events.MerchantEvent.MARKUP
    list(Events.MerchantEvent(1.0, "<test>", store).run(player))
    player.currency = 10_000

    assert adapter.merchant_store(player) is store
    assert store.sell_item(0, player)
    assert hammer in player.inventory
    assert player.currency == 10_000 - int(
        hammer.base_value * Events.MerchantEvent.MARKUP
    )
    assert not store.inventory  # the blanket is bare now


def test_walking_on_ends_the_trade(adapter):
    player = adapter.get_player(1)
    list(Events.MerchantEvent(1.0, "<test>", Store([Armor.Helmet()])).run(player))

    player.attempt_move(DIRECTION_VECTORS["n"])
    with pytest.raises(NoMerchantException):
        adapter.merchant_store(player)


def test_trading_with_nobody_there_raises(adapter):
    with pytest.raises(NoMerchantException):
        adapter.merchant_store(adapter.get_player(1))


def test_a_stranger_is_not_a_trader_and_a_trader_is_not_a_stranger(adapter):
    """Both park on the same slot, so each command has to check what is actually waiting."""
    player = adapter.get_player(1)
    list(Events.MerchantEvent(1.0, "<test>", Store()).run(player))
    with pytest.raises(NoEncounterException):
        adapter.resolve_encounter(player, "talk")

    list(
        Events.EncounterEvent(1.0, "<test>", Actors.NPC(None, 5, "Stranger")).run(
            player
        )
    )
    with pytest.raises(NoMerchantException):
        adapter.merchant_store(player)


def test_combat_without_a_weapon_reports_the_problem_instead_of_looping():
    enemy = Actors.NPC(None, 5, "Mook")
    event = Events.CombatEvent(1.0, "<test>", [enemy])
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    assert character.weapon is not None
    character.equipment_set.unequip(
        character.weapon
    )  # nothing that can hit in hand: unequip would give fists

    responses = list(event.run(character))
    assert not enemy.is_dead
    assert any(
        response.failed and "no weapon" in response.text for response in responses
    )


def _emptied(weapon):
    while not weapon.is_empty:
        weapon.on_damage()
    return weapon


def test_an_empty_gun_reloads_from_the_pack_mid_fight(adapter):
    enemy = Actors.NPC(None, 5, "Mook")
    character = adapter.get_player(1)
    revolver = _emptied(Weapons.WeblyRevolver())
    character.equip(revolver)
    box = Weapons.Ammo9mm()
    character.inventory.append(box)

    list(Events.CombatEvent(1.0, "<test>", [enemy]).run(character))
    assert enemy.is_dead
    assert box.quantity < Weapons.Ammo9mm().quantity  # the rounds came out of the box


def test_an_empty_gun_with_nothing_to_load_fights_on_with_fists(adapter):
    enemy = Actors.NPC(None, 2, "Mook")  # one punch, before it can think of running
    character = adapter.get_player(1)
    revolver = _emptied(Weapons.WeblyRevolver())
    character.equip(revolver)

    responses = list(Events.CombatEvent(1.0, "<test>", [enemy]).run(character))
    assert enemy.is_dead
    assert revolver.current_capacity == 0  # never fired past empty
    assert any("Fists it is" in response.text for response in responses)


def test_a_long_fight_is_told_in_one_line_not_one_a_blow(adapter):
    """Fifty rounds of fists used to be a hundred lines, and /move split them over several messages."""
    enemy = Actors.NPC(None, 100, "Brick")
    Behavior.Aggressive.flee_at, flee_at = (
        0,
        Behavior.Aggressive.flee_at,
    )  # fight to the end
    try:
        character = adapter.get_player(1)
        character.hit_points_max = character.hit_points = 1000
        responses = list(Events.CombatEvent(1.0, "<test>", [enemy]).run(character))
    finally:
        Behavior.Aggressive.flee_at = flee_at
    told = [r.text for r in responses if r.text]
    assert enemy.is_dead
    assert (
        sum(r.damage for r in responses if r.target is enemy and r.source is character)
        >= 100
    )  # rounds kept
    assert len(told) == 3, told  # the exchange, the kill, the victory
    assert told[0].startswith("Tester fights Brick: 50 rounds, deals 100 dmg")


def test_a_weapon_that_does_no_damage_still_ends_the_fight(adapter):
    enemy = Actors.NPC(None, 5, "Mook")
    character = adapter.get_player(1)
    feather = Weapons.Hammer()
    feather._base_damage = 0
    character.equip(feather)

    responses = list(Events.CombatEvent(1.0, "<test>", [enemy]).run(character))
    assert enemy.is_dead or isinstance(enemy.brain.current_state, Behavior.Fleeing)
    assert responses[-1].is_successful


def test_stores_stock_what_the_data_allows_and_never_fists_or_salvage():
    stocked = Data.stocked()
    assert (
        Weapons.Hammer in stocked
        and Weapons.Ammo9mm in stocked
        and Armor.SSh68 in stocked
    )
    assert not {Weapons.Fist, Items.Salvage, Armor.Chest6B45} & set(
        stocked
    )  # "store": false in their blocks
    assert Weapons.Fist().name == "Fist"  # the flag isn't passed on to the constructor


def test_every_gun_has_ammo_a_store_can_stock():
    items = [cls() for cls in Data.stocked()]
    boxes = {item.caliber for item in items if isinstance(item, Items.Ammo)}
    guns = [item for item in items if isinstance(item, Weapons.ProjectileWeapon)]
    assert guns
    assert {gun.caliber for gun in guns} <= boxes


def test_a_fresh_shelf_has_a_box_for_every_gun_on_it():
    random.seed(0)
    for _ in range(50):
        shelf = GameSpace.Store.generate_store().inventory
        boxes = {item.caliber for item in shelf if isinstance(item, Items.Ammo)}
        assert {
            item.caliber for item in shelf if isinstance(item, Weapons.ProjectileWeapon)
        } <= boxes


def test_a_part_used_ammo_box_sells_for_what_is_left_in_it():
    box = Weapons.Ammo9mm()  # 50 rounds
    full = Store().get_price(box)
    assert box.take(25) == 25
    assert Store().get_price(box) == full // 2
    assert box.take(999) == 25  # only what's left comes out
    assert box.quantity == 0


def test_spaces_that_are_equal_hash_equal():
    grass, water = Space(3, 4, GrassTerrain()), Space(3, 4, WaterTerrain())
    assert grass == water == (3, 4)
    assert hash(grass) == hash(water) == hash((3, 4))
    assert len({grass, water}) == 1


def test_closest_returns_as_many_spaces_as_asked():
    here = Space(0, 0)
    spaces = [Space(5, 5), Space(1, 1), Space(3, 3)]
    assert here.closest(spaces) == [Space(1, 1)]
    assert here.closest(spaces, size=2) == [Space(1, 1), Space(3, 3)]


def test_a_badly_hurt_npc_flees_instead_of_dying_and_keeps_its_kit():
    enemy = Actors.NPC(None, 100, "Coward")
    enemy.hit_points = 30  # one Hammer hit puts it under Aggressive.flee_at
    enemy.inventory.append(Armor.Helmet())
    event = Events.CombatEvent(1.0, "<test>", [enemy])
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.equip(Weapons.Hammer())

    responses = list(event.run(character))
    assert isinstance(enemy.brain.current_state, Behavior.Fleeing)
    assert any("flees" in response.text for response in responses)
    assert not any(isinstance(item, Armor.Helmet) for item in character.inventory)


def test_a_dead_npc_despawns_and_drops_its_inventory():
    enemy = Actors.NPC(None, 3, "Mook")
    enemy.location = Space(2, 2)
    helmet = Armor.Helmet()
    enemy.inventory.append(helmet)

    enemy.take_damage(3)
    assert enemy.is_dead
    assert enemy.location is None
    assert enemy.on_death() == [helmet]


# --- WorldAdapter contract ----------------------------------------------------------------------------


def test_registration_strips_characters_that_would_break_discord_markup(adapter):
    adapter.register_player(2, "<b>Ev/il\\Name</b>")
    assert adapter.get_player(2).name == "bEvilNameb"


def test_registering_the_same_member_twice_raises(adapter):
    with pytest.raises(AlreadyRegisteredException):
        adapter.register_player(1, "Impostor")


def test_asking_for_a_stranger_raises(adapter):
    assert not adapter.is_registered(999)
    with pytest.raises(NotRegisteredException):
        adapter.get_player(999)


def test_new_players_start_in_the_starting_town(adapter):
    player = adapter.get_player(1)
    assert player.location == adapter.world.starting_town
    assert adapter.is_town(player.location)
    assert not adapter.is_wilds(player.location)


def test_walking_into_impassable_terrain_raises(adapter):
    player = adapter.get_player(1)
    north = player.location + DIRECTION_VECTORS["n"]
    adapter.world.space_at(north.x, north.y).terrain = NullTerrain()
    with pytest.raises(InvalidSpaceException):
        adapter.move_player(player, DIRECTION_VECTORS["n"])
    assert player.location == adapter.world.starting_town  # didn't budge


def test_attacking_bare_handed_raises(adapter):
    player = adapter.get_player(1)
    player.equipment_set.unequip(
        player.weapon
    )  # nothing that can hit in hand: unequip would give fists
    with pytest.raises(NoWeaponEquippedException):
        adapter.attack(player, None)


def _beside(world, steps=1):
    """An open square with open ground `steps` north of it, neither of them a town."""
    return next(
        here
        for here in (
            world.space_at(x, y)
            for y in range(steps, world.height)
            for x in range(world.width)
        )
        if all(
            world.is_space_valid(s) and not isinstance(s, GameSpace.Town)
            for s in (here, world.space_at(here.x, here.y - steps))
        )
    )


def test_a_melee_swing_reaches_the_square_beside_you(adapter):
    """/attack always takes a direction, and with a melee weapon that used to be refused outright."""
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    player.location = _beside(adapter.world)
    mook = Actors.NPC(None, 100, "Mook")
    adapter.world.add_actor(
        mook, adapter.world.space_at(player.location.x, player.location.y - 1)
    )

    response = adapter.attack(player, DIRECTION_VECTORS["n"])
    assert response.target is mook
    assert (
        mook.hit_points == mook.hit_points_max - response.damage > 0
    )  # full weight, no falloff


def test_a_melee_swing_does_not_reach_two_squares(adapter):
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    player.location = _beside(adapter.world, steps=2)
    mook = Actors.NPC(None, 100, "Mook")
    adapter.world.add_actor(
        mook, adapter.world.space_at(player.location.x, player.location.y - 2)
    )

    with pytest.raises(CombatException, match="within reach"):
        adapter.attack(player, DIRECTION_VECTORS["n"])
    assert mook.hit_points == mook.hit_points_max


def test_a_melee_swing_hits_your_own_square_first(adapter):
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    player.location = _beside(adapter.world)
    here, there = Actors.NPC(None, 100, "Here"), Actors.NPC(None, 100, "There")
    adapter.world.add_actor(here, player.location)
    adapter.world.add_actor(
        there, adapter.world.space_at(player.location.x, player.location.y - 1)
    )

    assert adapter.attack(player, DIRECTION_VECTORS["n"]).target is here


def test_a_fed_dog_bites_what_you_fight_on_your_square(adapter):
    world, player = adapter.world, adapter.get_player(1)
    player.equip(Weapons.Hammer())
    player.adopt_pet("Rex", world.ticks, "dog")
    player.location = _beside(world)
    here, there = Actors.NPC(None, 100, "Here"), Actors.NPC(None, 100, "There")
    world.add_actor(here, player.location)
    response = world.attack(player)
    assert (
        f"Rex bites for {Actors.PET_BITE_DAMAGE} of it." in response.text
        and here.hit_points == 100 - response.damage
    )

    world.add_actor(there, world.space_at(player.location.x, player.location.y - 1))
    here.location = there.location
    assert (
        "Rex" not in world.attack(player, DIRECTION_VECTORS["n"]).text
    ), "it stays at your side"

    lines = [
        r.text
        for r in Events.CombatEvent(1.0, "<test>", [Actors.NPC(None, 1, "Mook")]).run(
            player
        )
    ]
    assert any("fights Mook" in line and "Rex bites for" in line for line in lines)
    world.advance(Actors.PET_FEED_TICKS)
    assert player.pet_bite == 0, "a hungry dog stays home"


def test_attacking_an_empty_square_raises(adapter):
    player = adapter.get_player(1)
    with pytest.raises(CombatException):
        adapter.attack(player, None)


def test_pvp_hits_someone_standing_on_the_same_square(adapter):
    adapter.register_player(2, "Victim")
    attacker, victim = adapter.get_player(1), adapter.get_player(2)
    attacker.equip(Weapons.Hammer())

    response = adapter.attack(attacker, None)
    assert response.is_successful
    assert response.target is victim
    assert victim.hit_points < victim.hit_points_max
    assert isinstance(
        attacker.player_class, Actors.WandererClass
    )  # a hit is not a kill


def test_killing_a_player_makes_you_a_raider(adapter):
    adapter.register_player(2, "Victim")
    attacker, victim = adapter.get_player(1), adapter.get_player(2)
    attacker.equip(Weapons.Hammer())
    victim.hit_points = 1
    response = adapter.attack(attacker, None)
    assert victim.deaths == 1
    assert response.text == "You kill Victim. That makes you a Raider."
    assert isinstance(attacker.player_class, Actors.RaiderClass)


def test_an_attack_hits_the_raider_not_the_players_beside_you(adapter):
    adapter.register_player(2, "Ally")
    player, ally = adapter.get_player(1), adapter.get_player(2)
    player.equip(Weapons.Hammer())
    mook = Actors.NPC(None, 1000, "Mook")
    adapter.world.add_actor(mook, player.location)
    for _ in range(20):  # a random pick would have found the ally by now
        assert adapter.attack(player, None).target is mook
    assert ally.hit_points == ally.hit_points_max


def test_an_attack_that_loses_the_race_for_a_kill_says_so(adapter):
    """Orders run one after another before the tick: a second attack on the same raider finds it gone."""
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    mook = Actors.NPC(None, 1, "Mook")
    adapter.world.add_actor(mook, player.location)
    mook.take_damage(1)  # an earlier order in the same tick killed it

    response = adapter.attack(
        player, None
    )  # no CombatException: losing the race isn't a refusal
    assert attack_text(player, response) == "Mook is already down."
    adapter.world.tick()  # the dead are cleared, and an empty square is an empty square again
    with pytest.raises(CombatException, match="Nothing in this square"):
        adapter.attack(player, None)


def test_a_space_is_not_equal_to_things_that_are_not_coordinates():
    """A despawned actor's location is None, and combat compares locations every swing."""
    space = Space(1, 2, GrassTerrain())
    assert space == (1, 2)
    assert space == Space(1, 2, SandTerrain())  # the same square, whatever is on it
    assert space != None  # noqa: E711 - the point is __eq__, not identity
    assert space != "over there"


def test_attacking_hits_an_npc_standing_on_the_same_square(adapter):
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    mook = Actors.NPC(None, 100, "Mook")
    adapter.world.add_actor(mook, player.location)

    response = adapter.attack(player, None)
    assert response.target is mook
    assert mook.hit_points < mook.hit_points_max


def test_killing_an_npc_with_a_swing_loots_it(adapter):
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    mook = Actors.NPC(None, 1, "Mook")
    mook.inventory.append(Armor.Helmet())
    mook.currency = 40
    adapter.world.add_actor(mook, player.location)
    purse = player.currency

    response = adapter.attack(player, None)
    assert mook.is_dead
    assert player.currency == purse + 40
    assert any(isinstance(item, Armor.Helmet) for item in player.inventory)
    assert "$40" in response.text
    assert mook.currency == 0 and not mook.inventory  # the body is bare now


def test_a_dead_npc_cannot_be_attacked_again(adapter):
    """on_death despawns the NPC before World.tick prunes it: it must stop being a target immediately."""
    player = adapter.get_player(1)
    player.equip(Weapons.Hammer())
    mook = Actors.NPC(None, 1, "Mook")
    adapter.world.add_actor(mook, player.location)
    adapter.attack(player, None)

    assert mook in adapter.world.npcs  # still on the roster until the next tick
    again = adapter.attack(player, None)
    assert (again.target, again.damage, again.text) == (
        None,
        0,
        "Mook is already down.",
    )


def test_an_empty_gun_cannot_shoot_so_you_swing_fists(adapter):
    """Nothing to load and someone on your square: you still get to hit back, just not with the gun."""
    adapter.register_player(2, "Victim")
    attacker, victim = adapter.get_player(1), adapter.get_player(2)
    musket = Weapons.Jezail()
    attacker.equip(musket)
    musket.fire()
    assert musket.is_empty

    response = adapter.attack(attacker, None)
    assert response.target is victim
    assert response.damage == Weapons.Fist().damage
    assert "fists" in response.text
    assert musket.current_capacity == 0  # never fired past empty


def test_dying_sends_you_back_to_the_starting_town(adapter):
    player = adapter.get_player(1)
    elsewhere = adapter.world.space_at(0, 0)
    player.location = elsewhere

    player.take_damage(player.hit_points_max)
    assert player.location == adapter.world.starting_town


def test_dying_on_a_raid_loses_everything_you_carried(adapter):
    player = adapter.get_player(1)
    player.location = adapter.world.wilds[0]
    player.currency = 400
    rifle, helmet = Weapons.Jezail(), Armor.Helmet()
    player.equip(rifle)
    player.inventory.append(helmet)

    player.take_damage(player.hit_points_max)
    assert (player.currency, list(player.inventory)) == (0, [])
    assert isinstance(player.weapon, Weapons.Fist)  # back to bare hands, not unarmed
    assert GameSpace.death_toll_text(player) == (
        f" You lost $400, {helmet}, {rifle}, left where you fell at {adapter.world.grid(adapter.world.wilds[0].x, adapter.world.wilds[0].y)}."
    )


def _die_beside_town(world, player):
    """Kill `player` on the quiet square beside the starting town; returns the way back to that square."""
    d = _quiet_step_out_of_town(world)
    player.attempt_move(d)
    player.take_damage(player.hit_points_max)
    return d


def test_a_raid_death_leaves_your_things_for_a_corpse_run(adapter):
    player = adapter.get_player(1)
    helmet = Armor.Helmet()
    player.inventory.append(helmet)
    player.equip(helmet)
    player.currency = 400
    d = _die_beside_town(adapter.world, player)
    assert (player.currency, list(player.inventory)) == (0, [])

    results = adapter.move_player(player, d)
    assert "your own things" in results[-1].text
    assert (player.currency, list(player.inventory)) == (400, [helmet])
    assert not helmet.is_equipped  # picked up off the ground, not worn
    assert player.location.remains is None  # picked clean, nothing to take twice


def test_anyone_can_loot_remains_but_not_once_they_rot(adapter):
    adapter.register_player(2, "Scavenger")
    victim, scavenger = adapter.get_player(1), adapter.get_player(2)
    victim.currency = 400
    d = _die_beside_town(adapter.world, victim)

    adapter.world.ticks += GameSpace.REMAINS_TICKS + 1
    adapter.move_player(scavenger, d)
    assert scavenger.currency == 1000  # what it started with: the pile had rotted

    victim.currency = 50
    _die_beside_town(adapter.world, victim)
    adapter.move_player(scavenger, (-d[0], -d[1]))
    results = adapter.move_player(scavenger, d)
    assert f"{victim.name}'s things" in results[-1].text and scavenger.currency == 1050


def test_dying_in_town_costs_nothing(adapter):
    player = adapter.get_player(1)
    player.currency = 400
    player.take_damage(player.hit_points_max)
    assert player.currency == 400
    assert GameSpace.death_toll_text(player) == ""


def _quiet_step_out_of_town(world):
    """A direction from the starting town onto open ground that isn't a town and has no event waiting."""
    town = world.starting_town
    for d in DIRECTION_VECTORS.values():
        s = world.space_at(town.x + d[0], town.y + d[1])
        if world.is_space_valid(s) and type(s) is GameSpace.Space:
            return d
    pytest.skip("starting town has no plain ground next to it")


def test_stepping_back_into_town_extracts_and_reports_the_haul(adapter):
    player = adapter.get_player(1)
    helmet, carried = Armor.Helmet(), Armor.Helmet()
    player.inventory.append(carried)
    d = _quiet_step_out_of_town(adapter.world)

    adapter.move_player(player, d)
    assert player.raid_start is not None
    danger = adapter.world.danger_at(player.location)
    assert danger >= 1 and player.raid_deepest == danger
    player.inventory.append(helmet)
    player.currency += 250
    player.gain_experience(40)

    results = adapter.move_player(player, (-d[0], -d[1]))
    assert player.location == adapter.world.starting_town
    xp = (
        40 + Actors.EXTRACT_XP_PER_DANGER * danger
    )  # the kill's, and the haul's for how deep it went
    assert results[-1].text.endswith(f"you brought home: {helmet}, $250, {xp} XP.")
    assert player.raid_start is None
    assert player.best_haul == 250 + int(
        helmet.base_value
    ), "what came home: the money and the new helmet, not the old"
    town = adapter.world.starting_town.name
    assert adapter.world.announcements == [
        (player, f"Tester made it back to {town} with {helmet}, $250, {xp} XP.")
    ]


def test_extracting_empty_handed_pays_no_xp(adapter):
    player = adapter.get_player(1)
    d = _quiet_step_out_of_town(adapter.world)
    adapter.move_player(player, d)
    results = adapter.move_player(player, (-d[0], -d[1]))
    assert results[-1].text.endswith("you brought home: nothing but the walk.")
    assert player.experience == 0 and player.best_haul == 0


def test_squares_read_as_compass_steps_from_the_starting_town(adapter):
    world = adapter.world
    home = world.starting_town
    assert world.grid(home.x, home.y) == "0E 0N"
    assert world.grid(home.x + 12, home.y - 3) == "12E 3N"
    assert world.grid(home.x - 4, home.y + 7) == "4W 7S"


def test_a_raid_death_is_news_and_says_where_the_loot_lies(adapter):
    world, player = adapter.world, adapter.get_player(1)
    adapter.move_player(player, _quiet_step_out_of_town(world))
    here, player.currency = player.location, 300
    player.take_damage(player.hit_points_max)
    [(who, text)] = world.announcements
    assert who is player and text.startswith(
        f"Tester died at {world.grid(here.x, here.y)}, danger "
    )
    assert text.endswith("$300 lie there for whoever gets to them first.")
    assert world.live_piles() == [here]
    assert (
        f"Tester's things ($300), 1 square {GameSpace.bearing(player.location, here)}"
        in adapter.look_text(player)
    )
    world.announcements.clear()
    here.remains = None  # or the next step out is a corpse run, and that's a haul
    assert world.live_piles() == []
    adapter.move_player(player, _quiet_step_out_of_town(world))
    adapter.move_player(player, tuple(-v for v in _quiet_step_out_of_town(world)))
    assert world.announcements == []  # back with nothing: not news


def test_a_raid_death_is_not_an_extraction(adapter):
    player = adapter.get_player(1)
    adapter.move_player(player, _quiet_step_out_of_town(adapter.world))
    player.take_damage(player.hit_points_max)
    assert player.raid_start is None  # back in town, but nothing was brought home


def test_the_pouch_survives_a_raid_death(adapter):
    player = adapter.get_player(1)
    rifle, helmet = Weapons.Jezail(), Armor.Helmet()
    player.inventory += [rifle, helmet]
    player.equip(rifle)

    assert player.pouch_swap(0) == f"{rifle} into your pouch"
    assert not rifle.is_equipped and list(player.inventory) == [helmet]
    player.location = adapter.world.wilds[0]
    player.take_damage(player.hit_points_max)
    assert player.pouch is rifle and list(player.inventory) == []
    assert str(rifle) not in GameSpace.death_toll_text(player)

    player.inventory.append(helmet)
    assert (
        player.pouch_swap(0) == f"{helmet} into your pouch, {rifle} back into your pack"
    )
    assert player.pouch_swap() == f"{helmet} back into your pack"
    with pytest.raises(ValueError):
        player.pouch_swap(5)


def test_a_hideout_is_bought_with_carried_then_stashed_money_and_pays_into_the_stash(
    adapter,
):
    player = adapter.get_player(1)
    player.currency, player.stash_currency = 400, Actors.HIDEOUT_COST - 400
    player.build_hideout()
    assert (player.hideout_level, player.currency, player.stash_currency) == (1, 0, 0)
    with pytest.raises(ValueError):
        player.build_hideout()
    assert player.hideout_level == 1

    player.location = adapter.world.wilds[
        0
    ]  # out on a raid, or not playing at all: it pays either way
    for _ in range(Actors.HIDEOUT_PAY_TICKS):
        adapter.world.tick()
    assert player.stash_currency == Actors.HIDEOUT_INCOME


def test_hideout_levels_cost_more_each_time_and_some_cost_salvage(adapter):
    player = adapter.get_player(1)
    player.currency = 10**6
    prices = []
    for _ in range(Actors.HIDEOUT_SALVAGE_EVERY - 1):
        prices.append(player.hideout_price[0])
        player.build_hideout()
    assert prices == [2000, 2300, 2644, 3041]  # HIDEOUT_COST * 1.15 ** level

    assert player.hideout_price == (0, 1)  # the fifth is bartered, and money won't do
    with pytest.raises(ValueError, match="salvage"):
        player.build_hideout()
    player.stash.append(Items.Salvage())
    money = player.currency
    player.build_hideout()
    assert (player.hideout_level, player.currency, list(player.stash)) == (5, money, [])
    assert player.hideout_price == (int(2000 * 1.15**5), 0)


def test_prestige_trades_the_hideout_and_stash_for_income_for_good(adapter):
    player = adapter.get_player(1)
    player.hideout_level = Actors.PRESTIGE_LEVEL - 1
    with pytest.raises(ValueError, match="level 15"):
        player.prestige_hideout(confirm=True)
    player.hideout_level += 1
    player.stash_currency, player.currency = 5000, 300
    player.stash.append(Items.Salvage())
    pouch = player.pouch = Items.Salvage()
    player.experience = 500
    assert (
        "$5,000 and 1 items" in player.prestige_hideout()
    )  # a warning: nothing gone yet
    assert (player.hideout_level, player.stash_currency) == (15, 5000)

    player.prestige_hideout(confirm=True)
    assert (
        player.prestige,
        player.hideout_level,
        player.stash_currency,
        list(player.stash),
    ) == (1, 0, 0, [])
    assert (player.currency, player.pouch, player.level) == (
        300,
        pouch,
        6,
    )  # what's on you stays
    player.hideout_level = 1
    assert player.hideout_income == 11  # +10% on every level from now on
    assert "prestige" not in adapter.hideout_text(player)
    player.hideout_level = Actors.PRESTIGE_LEVEL
    assert "`/hideout prestige`" in adapter.hideout_text(player)


def test_the_idle_numbers_are_per_hour_at_the_servers_tick(adapter):
    player = adapter.get_player(1)
    assert "No hideout yet" in adapter.hideout_text(player)
    player.hideout_level, player.stash_currency = 1, 100
    player.stash.append(Items.Salvage())
    adapter.tick_seconds = 5
    assert adapter.income_per_hour(player) == 120
    adapter.tick_seconds = 10  # a slower server pays less an hour
    assert adapter.hideout_text(player) == (
        "Hideout level 1: $60 an hour into your stash, which is worth $150. The next level costs $2,300."
        " Level 3 opens a workbench: one more salvage from every cache."
    )


def test_a_cache_always_holds_salvage(adapter):
    player = adapter.get_player(1)
    cache = GameSpace.Cache(0, 0)
    cache.run_event(player)
    assert any(isinstance(item, Items.Salvage) for item in player.inventory)


def test_chest_armor_comes_from_caches_and_likelier_deep(adapter):
    player = adapter.get_player(1)
    assert Armor.Chest6B45 not in Data.stocked()  # no store sells it

    def share(level, runs=400):
        random.seed(level)
        found = 0
        for _ in range(runs):
            cache = GameSpace.Cache(0, 0)
            cache.level = level
            player.inventory = Actors.Inventory()
            cache.run_event(player)
            found += any(isinstance(i, GameSpace.CACHE_ONLY) for i in player.inventory)
        return found / runs

    assert share(GameSpace.WILDS_MAX_LEVEL, runs=20) == 1
    assert 0 < share(1) < 0.25  # about one cache in WILDS_MAX_LEVEL at danger 1


def test_period_kit_loads_and_the_heavy_stuff_is_cache_only():
    assert {
        Weapons.AK74,
        Weapons.AKS74U,
        Weapons.SVD,
        Weapons.Ammo545,
        Weapons.Ammo127,
    } <= set(Data.stocked())
    assert not {Weapons.DShK, Armor.Chest6B2, Armor.Chest6B3} & set(Data.stocked())
    dshk = Weapons.DShK()
    assert dshk.caliber == Weapons.Ammo127().caliber and dshk.mountable
    dshk.fire()
    assert dshk.damage > Weapons.DShK().damage  # belt-fed: keeps walking on


def test_a_far_cache_pays_better_than_a_near_one(adapter):
    player = adapter.get_player(1)

    def haul(level):
        random.seed(level)
        cache = GameSpace.Cache(0, 0)
        cache.level = level
        player.inventory, player.currency = Actors.Inventory(), 0
        cache.run_event(player)
        kit = [i for i in player.inventory if not isinstance(i, Items.Salvage)]
        return player.currency, kit[0].base_value, len(player.inventory) - len(kit)

    near, far = haul(1), haul(9)
    assert (
        far[0] > near[0] and far[1] >= near[1]
    )  # more money, kit as dear or dearer (a near one can luck into the best)
    assert (near[2], far[2]) == (1, 1 + 9 // GameSpace.CACHE_LEVELS_PER_SALVAGE)


def test_an_emptied_cache_restocks_on_a_timer(adapter):
    player = adapter.get_player(1)
    cache = GameSpace.Cache(0, 0)
    cache.run_event(player)
    assert "already emptied" in cache.run_event(player)[0].text
    adapter.world.ticks += GameSpace.CACHE_REFILL_TICKS
    assert "You find a cache" in cache.run_event(player)[0].text


def test_an_auto_raid_goes_out_comes_back_and_says_how_it_went(adapter):
    random.seed(3)
    player = adapter.get_player(1)
    player.equip(Weapons.Jezail())
    adapter.start_raid(player, 1)  # 12 ticks out at 5 seconds a tick, then home
    told, left = [], False
    for _ in range(500):
        told += [
            e.text
            for e in adapter.world.tick()
            if e.target is player and e.text.startswith("Your raid")
        ]
        left = left or not isinstance(player.location, GameSpace.Town)
        if player.auto_raid is None:
            break
    assert left and player.auto_raid is None
    assert len(told) == 1, told  # one message, at the end
    assert isinstance(player.location, GameSpace.Town)  # extracted, or respawned


def test_an_auto_raid_only_heads_for_caches_no_deeper_than_its_depth(
    adapter, monkeypatch
):
    world, player = adapter.world, adapter.get_player(1)
    town = world.starting_town
    near_but_deep, far_but_shallow = GameSpace.Cache(
        town.x + 2, town.y
    ), GameSpace.Cache(town.x + 9, town.y)
    near_but_deep.level, far_but_shallow.level = 5, 2
    world.caches = [near_but_deep, far_but_shallow]
    targets = []
    monkeypatch.setattr(
        player, "step", lambda space, toward=True: targets.append(space) or []
    )
    adapter.start_raid(player, 60, depth=2)
    world.tick()
    assert targets == [far_but_shallow]


def test_an_auto_raid_with_no_cache_keeps_to_its_depth(adapter, monkeypatch):
    monkeypatch.setattr(
        GameSpace, "DANGER_TILES_PER_LEVEL", 4
    )  # a level every 4 squares, on a small map
    world, player = adapter.world, adapter.get_player(1)
    world.caches = []
    adapter.start_raid(player, 60, depth=2)
    deepest = 0
    for _ in range(150):
        world.tick()
        if player.deaths:
            break
        deepest = max(deepest, world.depth_at(player.location))
    assert (
        2 <= deepest <= 3
    )  # got there, and a wandering step past the edge is walked straight back


def test_an_extraction_point_drives_you_to_the_nearest_town_and_ends_the_raid():
    world = GameSpace.World("Exfil", 640, 640, seed=5)
    for cx in range(640 // GameSpace.CHUNK_SIZE):
        for cy in range(640 // GameSpace.CHUNK_SIZE):
            world.space_at(cx * GameSpace.CHUNK_SIZE, cy * GameSpace.CHUNK_SIZE)
    assert len(world.extracts) >= 3
    assert all(
        e.terrain.walkable and world.space_at(e.x, e.y) is e for e in world.extracts
    )

    player = Actors.PlayerCharacter(parent_world=world, name="Rider")
    world.add_actor(player)
    extract = world.extracts[0]
    d = next(
        d
        for d in DIRECTION_VECTORS.values()
        if world.is_coords_valid(extract.x - d[0], extract.y - d[1])
    )
    player.location = world.space_at(extract.x - d[0], extract.y - d[1])
    player.raid_start = (player.currency, player.carried, player.experience)
    player.currency += 50
    told = [r.text for r in player.attempt_move(d)]
    assert player.location is min(world.towns, key=extract.distance)
    assert (
        "extraction point" in told[0] and "Raid over" in told[-1] and "$50" in told[-1]
    )


def test_an_auto_raid_heads_home_by_an_extraction_point_if_one_is_nearer(
    adapter, monkeypatch
):
    world, player = adapter.world, adapter.get_player(1)
    town = world.starting_town
    way = 1 if town.x + 22 < world.width else -1  # out toward whichever edge has room
    player.location = world.space_at(town.x + 20 * way, town.y)
    exfil = GameSpace.Extract(town.x + 22 * way, town.y)
    world.extracts, world.npcs = [exfil], []
    targets = []
    monkeypatch.setattr(
        player, "step", lambda space, toward=True: targets.append(space) or []
    )
    monkeypatch.setattr(player, "attempt_move", lambda shift: [])
    player.auto_raid = (0, player.deaths, 1)  # time's up
    world.tick()
    assert targets == [exfil]


def test_a_step_off_the_north_or_west_edge_is_refused_not_a_move_in_place():
    world = GameSpace.World("Edge", 40, 40, seed=0)
    player = Actors.PlayerCharacter(parent_world=world, name="Walker")
    player.location = world.space_at(0, 0)
    for shift in [(0, -1), (-1, 0), (-1, -1)]:
        [response] = player.attempt_move(shift)
        assert response.failed and (player.location.x, player.location.y) == (0, 0)


def test_a_camp_heals_slowly_until_you_move(adapter):
    world, player = adapter.world, adapter.get_player(1)
    with pytest.raises(ValueError, match="inn"):
        adapter.camp(player)  # in town: the inn is right there
    d = _quiet_step_out_of_town(world)
    town = world.starting_town
    player.location = world.space_at(town.x + d[0], town.y + d[1])
    world.npcs = []
    player.hit_points = 10
    assert "minutes" in adapter.camp(player)
    world.ticks = 0
    world.advance(2 * Actors.CAMP_HEAL_TICKS)
    assert player.hit_points == 10 + 2 * player.camp_heal
    player.attempt_move((-d[0], -d[1]))  # back into town
    world.advance(Actors.CAMP_HEAL_TICKS)
    assert not player.camping and player.hit_points == 10 + 2 * player.camp_heal


def test_an_auto_raid_that_dies_says_so(adapter):
    player = adapter.get_player(1)
    adapter.start_raid(player, 60)
    player.location = adapter.world.wilds[0]
    player.currency = 300
    player.take_damage(player.hit_points_max)
    [event] = [
        e
        for e in adapter.world.tick()
        if e.target is player and e.text.startswith("Your raid")
    ]
    assert "didn't make it back" in event.text and "$300" in event.text
    assert player.auto_raid is None


def test_the_stash_banks_items_and_money_and_death_leaves_it_alone(adapter):
    player = adapter.get_player(1)
    helmet = Armor.Helmet()
    player.inventory.append(helmet)
    player.currency = 400

    assert player.stash_put(0, 300) == f"{helmet}, $300"
    assert (list(player.inventory), player.currency) == ([], 100)
    assert (list(player.stash), player.stash_currency) == ([helmet], 300)

    player.location = adapter.world.wilds[0]
    player.take_damage(player.hit_points_max)
    assert (list(player.stash), player.stash_currency, player.currency) == (
        [helmet],
        300,
        0,
    )

    assert player.stash_take(money=50) == "$50"
    assert player.stash_take(0) == str(helmet)
    assert (list(player.inventory), player.stash_currency) == ([helmet], 250)


@pytest.mark.parametrize("index, money", [(0, 0), (None, 401), (None, -1)])
def test_a_bad_stash_move_moves_nothing(adapter, index, money):
    player = adapter.get_player(1)
    player.currency = 400
    with pytest.raises(ValueError):
        player.stash_put(index, money)
    assert (player.currency, player.stash_currency, list(player.stash)) == (400, 0, [])


def test_dying_broke_costs_nothing_and_says_nothing(adapter):
    """Fists don't count as kit: there is no toll worth narrating."""
    player = adapter.get_player(1)
    player.location = adapter.world.wilds[0]
    player.currency = 0

    player.take_damage(player.hit_points_max)
    assert player.currency == 0
    assert GameSpace.death_toll_text(player) == ""


def test_you_come_back_from_death_alive_and_can_die_again(adapter):
    """Dying used to leave you dead at 0 HP for good: every later fight was an instant, free loss."""
    player = adapter.get_player(1)
    player.location = adapter.world.wilds[0]

    player.take_damage(player.hit_points_max)
    assert not player.is_dead
    assert player.hit_points == player.hit_points_max

    player.take_damage(player.hit_points_max)
    assert player.deaths == 2


def test_raiders_leave_players_in_town_alone(adapter):
    player = adapter.get_player(1)
    town = adapter.world.starting_town
    raider = Actors.Raider(adapter.world, 50, "Camper")
    adapter.world.add_actor(raider, town)

    adapter.world.tick()
    assert player.hit_points == player.hit_points_max


def test_the_map_holds_exactly_width_times_height_spaces(adapter):
    assert len(list(adapter.iter_spaces())) == adapter.width * adapter.height
    assert [(idx, p.name) for idx, p in adapter.iter_registered()] == [(1, "Tester")]


def test_a_player_sees_their_own_neighbourhood(adapter):
    player = adapter.get_player(1)
    nearby = adapter.get_nearby_players(player)
    assert player in nearby

    edge = adapter.world.get_adjacent_spaces(adapter.world.space_at(0, 0), sq_range=2)
    assert all(
        0 <= space.x < adapter.width and 0 <= space.y < adapter.height for space in edge
    )
    assert len(edge) == 9  # a 5x5 window clipped to the top-left corner


def test_screenshots_degrade_gracefully_without_a_renderer(adapter):
    assert adapter.get_player_screenshot(adapter.get_player(1)) is None


# --- World tick: NPCs act on real time, not on player input ------------------------------------


def test_ticking_spawns_npcs_and_moves_them_without_the_player(adapter):
    """Without the player's input, that is: they only move where a player is near enough to see it."""
    world = adapter.world
    assert not world.npcs

    world.tick()
    assert len(world.npcs) == 1
    npc = world.npcs[0]
    assert npc.parent_world is world
    assert world.is_space_valid(npc.location)

    # Somewhere with room to walk, so "it never moved" means the tick is broken, not that it's boxed in
    npc.location = next(
        space
        for space in adapter.iter_spaces()
        if all(
            world.is_space_valid(neighbor)
            for neighbor in world.get_adjacent_spaces(space)
        )
    )
    start = npc.location
    adapter.get_player(1).location = world.space_at(
        start.x + 1, start.y
    )  # watching, not playing
    seen = {start}
    for _ in range(50):
        world.tick()
        seen.add(npc.location)
        assert world.is_space_valid(npc.location)
    assert len(seen) > 1


def test_a_tick_lets_an_npc_hit_a_player_sharing_its_space(adapter):
    world = adapter.world
    player = adapter.get_player(1)
    player.location = world.wilds[0]  # towns are safe
    npc = Actors.Raider(world, 50, "Mugger")
    world.add_actor(npc, player.location)

    world.tick()
    assert player.hit_points < player.hit_points_max


def test_a_tick_that_kills_says_so_and_sends_you_home(adapter):
    world = adapter.world
    player = adapter.get_player(1)
    player.location = world.wilds[0]
    player.hit_points = 1
    world.add_actor(Actors.Raider(world, 50, "Mugger"), player.location)

    [event] = [
        e for e in world.tick() if e.target is player and e.source is not player
    ]  # not the achievement
    assert "black out" in event.text
    assert player.location == world.starting_town and not player.is_dead


def test_raider_npcs_neither_hunt_nor_hit_a_raider(adapter, lone_raider):
    world, player = adapter.world, adapter.get_player(1)
    player.turn_raider()
    corner = _open_ground(world, GameSpace.NPC_SIGHT + 1)
    player.location = corner
    npc = Actors.Raider(world, 50, "Comrade")
    world.add_actor(npc, world.space_at(corner.x + 2, corner.y))
    assert world.prey_in_sight(npc.location, npc) is None
    assert world.prey_in_sight(npc.location) is player  # still in sight, just not prey

    npc.location = corner
    health = player.hit_points
    assert [e for e in world.tick() if e.target is player and e.source is npc] == []
    assert player.hit_points == health


def test_dead_npcs_are_dropped_on_the_next_tick(adapter):
    world = adapter.world
    npc = Actors.Raider(world, 1, "Doomed")
    world.add_actor(npc, world.starting_town)
    npc.take_damage(10)

    world.tick()
    assert npc not in world.npcs


@pytest.mark.parametrize(
    "beyond, moves", [(0, True), (1, False)], ids=["in range", "just out of range"]
)
def test_only_npcs_near_a_player_take_a_turn(beyond, moves):
    """Within a chunk of a player, raiders wander. Further out, the world holds still until somebody comes."""
    world = GameSpace.World("Wakeland", 128, 128, seed=WORLD_SEED)
    for x in range(0, world.width, GameSpace.CHUNK_SIZE):
        for y in range(0, world.height, GameSpace.CHUNK_SIZE):
            world.space_at(x, y)
    reach = GameSpace.NPC_AWAKE_RADIUS + beyond
    # Walkable all round, so holding still means it wasn't simulated, not that it was boxed in
    start = next(
        world.space_at(x, y)
        for y in range(1, world.height - 1)
        for x in range(1, world.width - reach)
        if all(
            world.is_space_valid(n)
            for n in world.get_adjacent_spaces(world.space_at(x, y))
        )
    )
    npc = Actors.Raider(world, 50, "Lurker")
    world.add_actor(npc, start)
    player = Actors.PlayerCharacter(parent_world=world, name="Watcher")
    world.add_actor(player)
    player.location = world.space_at(start.x + reach, start.y)

    seen = {npc.location}
    for _ in range(50):
        world.tick()
        seen.add(npc.location)
    assert (len(seen) > 1) is moves


def test_raiders_top_out_at_a_couple_a_chunk():
    """A player wakes everything within a chunk of them; at 9 raiders a chunk that was dozens at once."""
    world = GameSpace.World("Crowdland", 128, 128, seed=WORLD_SEED)
    for x in range(0, world.width, GameSpace.CHUNK_SIZE):
        for y in range(0, world.height, GameSpace.CHUNK_SIZE):
            world.space_at(x, y)
    for _ in range(
        300
    ):  # one spawns a tick until the cap; well past it at the old density
        world.tick()
    chunks = len(world.loaded_chunks())
    assert 0 < len(world.npcs) <= 3 * chunks


def _open_ground(world, width, height=1):
    """The top-left of a width x height block of walkable squares, none of them a town."""
    return next(
        world.space_at(x, y)
        for y in range(world.height - height)
        for x in range(world.width - width)
        if all(
            world.is_space_valid(s) and not isinstance(s, GameSpace.Town)
            for s in (
                world.space_at(x + i, y + j)
                for i in range(width)
                for j in range(height)
            )
        )
    )


@pytest.fixture
def lone_raider(monkeypatch):
    """No tick spawns: the raider a test places is the only one about."""
    monkeypatch.setattr(GameSpace, "WILDS_PER_RAIDER", 10**9)


def _even_tempered(raider):
    """Middling aggression and caution, so the raider's rolled traits don't decide what a test sees."""
    raider.brain.aggression = raider.brain.caution = 0.5
    return raider


def test_a_raider_that_spots_you_closes_in_and_warns_you_once(adapter, lone_raider):
    world = adapter.world
    player = adapter.get_player(1)
    sight = GameSpace.NPC_SIGHT
    corner = _open_ground(world, sight + 1)
    player.location = corner
    npc = _even_tempered(Actors.Raider(world, 50, "Stalker"))
    world.add_actor(npc, world.space_at(corner.x + sight, corner.y))

    [warning] = [e for e in world.tick() if e.target is player]
    assert warning.text == f"Stalker has spotted you, {sight} squares to the east."
    news = []
    for gap in range(sight - 1, -1, -1):  # a square a tick, and no second warning
        assert npc.location.x - player.location.x == gap
        news = [e.text for e in world.tick() if e.target is player]
        assert not any("spotted" in text for text in news)
    assert news == ["Stalker hits you for 2 damage."]  # caught you standing still


@pytest.mark.parametrize("danger, level", [(6, 6), (1, 1), (0, 1)])
@pytest.mark.parametrize("kind", ["raider", "animal"])
def test_a_roaming_npc_spawns_as_tough_as_the_square_it_lands_on(
    adapter, monkeypatch, danger, level, kind
):
    world = adapter.world
    square = world.wilds[0]
    square.level = danger
    # Room for one spawn, and it can only land on that square.
    world.wilds = [square] * GameSpace.WILDS_PER_RAIDER
    world.npcs = []
    monkeypatch.setattr(GameSpace, "ANIMAL_SHARE", 1 if kind == "animal" else 0)
    asked = []
    generate = Actors.NPC.generate.__func__  # Raider's, and what Animal's builds on

    def spy(cls, level):
        asked.append(level)
        return generate(cls, level)

    monkeypatch.setattr(Actors.NPC, "generate", classmethod(spy))

    world.tick()
    [npc] = world.npcs
    assert isinstance(npc, Actors.Animal if kind == "animal" else Actors.Raider)
    assert asked == [level]
    # Spawned on it; the same tick may have moved it a step, diagonals included.
    assert max(abs(npc.location.x - square.x), abs(npc.location.y - square.y)) <= 1


def test_a_towns_residents_are_the_same_every_visit_and_leave_the_game_rng_alone():
    town = GameSpace.Town(3, 4, "Hub")
    random.seed(1)
    first = town.residents
    after = random.random()
    random.seed(1)
    assert (
        GameSpace.Town(3, 4, "Hub").residents == first
    )  # the same people after a restart
    assert random.random() == after
    assert [role for role, _, _ in first] == list(GameSpace.TOWNSFOLK)
    assert GameSpace.Town(5, 4, "Elsewhere").residents != first


def test_look_points_out_of_the_wilds_to_the_nearest_town_or_extraction_point(adapter):
    world, player = adapter.world, adapter.get_player(1)
    town = world.starting_town
    player.location = world.space_at(town.x + 6, town.y)
    world.extracts = []
    nearest = min(world.towns, key=player.location.distance)
    assert f"Nearest way out: {nearest.name}, " in adapter.look_text(player)
    world.extracts = [GameSpace.Extract(town.x + 8, town.y)]
    assert "Nearest way out: an extraction point, 2 squares east." in adapter.look_text(
        player
    )
    player.location = town
    assert "Nearest way out" not in adapter.look_text(player)  # already out


def test_look_names_who_is_in_sight_nearest_first_with_a_bearing(adapter, lone_raider):
    world, player = adapter.world, adapter.get_player(1)
    corner = _open_ground(world, 3)
    player.location = corner
    assert adapter.look_text(player).endswith("Nobody else in sight.")
    world.npcs = []
    raider, animal = Actors.Raider(world, 50, "Vex"), Actors.Animal(world, 10, "a rat")
    world.add_actor(raider, world.space_at(corner.x + 2, corner.y))
    world.add_actor(animal, corner)
    adapter.register_player(2, "Pal")
    adapter.get_player(2).location = world.space_at(corner.x + 1, corner.y)
    text = adapter.look_text(player)
    assert f"on {corner.terrain.label}." in text and corner.terrain.label in (
        "paving",
        "park",
        "canal",
        "rooftops",
        "ruins",
        "plaza",
        "road",
        "bridge",
        "wall",
    )
    danger = (
        corner.level if isinstance(corner, GameSpace.Wilds) else world.depth_at(corner)
    )
    assert f"danger {danger}." in text.splitlines()[0]
    assert text.endswith(
        "In sight: a rat, right here; Pal (player), 1 square east; Vex (raider), 2 squares east."
    )


def test_an_animal_never_hits_you_and_keeps_its_distance(adapter, lone_raider):
    world, player = adapter.world, adapter.get_player(1)
    corner = _open_ground(world, GameSpace.NPC_SIGHT + 1)
    player.location = corner
    animal = Actors.Animal.generate(1)
    assert (
        isinstance(animal.body_type, (Actors.SmallAnimal, Actors.LargeAnimal))
        and animal.currency == 0
    )
    world.add_actor(animal, corner)
    health = player.hit_points
    for _ in range(3):
        assert not [e for e in world.tick() if e.target is player]
    assert player.hit_points == health
    animal.location = world.space_at(corner.x + 2, corner.y)
    world.tick()
    assert animal.location.distance(player.location) > 2  # walked off


def test_a_small_animal_and_a_large_one_look_different():
    rat = Actors.Animal(None, 5, "a rat", Actors.SmallAnimal())
    boar = Actors.Animal(None, 40, "a wild boar", Actors.LargeAnimal())
    assert rat.sprite_path != boar.sprite_path
    assert all(Path(a.sprite_path).is_file() for a in (rat, boar))


def test_npcs_and_raiders_are_people():
    assert all(
        isinstance(Actors.Raider.generate(1).body_type, Actors.Humanoid)
        for _ in range(20)
    )


def _layout(world):
    return [
        (type(s).__name__, s.x, s.y)
        for c in world.loaded_chunks()
        for row in world.loaded_chunk(*c) or []
        for s in row
        if type(s) is not GameSpace.Space
    ]


def test_ruins_and_plazas_are_paving_that_moved_nothing_on_the_map(monkeypatch):
    def world():
        w = GameSpace.World("Districts", 192, 192, seed=4)
        for x in range(0, 192, GameSpace.CHUNK_SIZE):
            for y in range(0, 192, GameSpace.CHUNK_SIZE):
                w.space_at(x, y)
        return w

    with_districts = world()
    kinds = {
        type(s.terrain)
        for c in with_districts.loaded_chunks()
        for row in with_districts.loaded_chunk(*c) or []
        for s in row
    }
    assert {GameSpace.RuinsTerrain, GameSpace.PlazaTerrain} <= kinds
    assert GameSpace.RuinsTerrain().buildable and GameSpace.PlazaTerrain().walkable
    monkeypatch.setattr(
        GameSpace, "DISTRICT_LEVEL", 2.0
    )  # noise never gets there: the map as it was before them
    assert _layout(world()) == _layout(
        with_districts
    )  # same towns, wilds, caches and exits, square for square


def test_roads_cross_the_map_and_moved_nothing_on_it(monkeypatch):
    monkeypatch.setattr(
        GameSpace, "COMPOUND_CHANCE", 0
    )  # a compound is built across any road in its way

    def world():
        w = GameSpace.World("Roads", 192, 192, seed=4)
        for x in range(0, 192, GameSpace.CHUNK_SIZE):
            for y in range(0, 192, GameSpace.CHUNK_SIZE):
                w.space_at(x, y)
        return w

    with_roads = world()
    terrain = {
        (s.x, s.y): s.terrain
        for c in with_roads.loaded_chunks()
        for row in with_roads.loaded_chunk(*c) or []
        for s in row
    }
    roads = [at for at, t in terrain.items() if isinstance(t, GameSpace.RoadTerrain)]
    assert any(
        type(terrain[at]) is GameSpace.BridgeTerrain for at in roads
    )  # over a canal
    assert GameSpace.RoadTerrain().buildable and not GameSpace.BridgeTerrain().buildable
    # A road never dead-ends, chunk seams included: only rooftops and the map's edge stop one.
    for x, y in roads:
        around = [terrain.get((x + dx, y + dy)) for dx, dy in GameSpace.NEIGHBOURS]
        if None not in around and not any(
            isinstance(t, GameSpace.MountainTerrain) for t in around
        ):
            assert sum(isinstance(t, GameSpace.RoadTerrain) for t in around) >= 2, (
                x,
                y,
            )
    monkeypatch.setattr(
        GameSpace, "ROAD_SCALE", float("inf")
    )  # one noise value everywhere: the map before roads
    without = world()
    assert not any(
        isinstance(without.space_at(*at).terrain, GameSpace.RoadTerrain) for at in roads
    )
    assert _layout(without) == _layout(
        with_roads
    )  # same towns, wilds, caches and exits, square for square


def _walls(world):
    return [
        s
        for c in world.loaded_chunks()
        for row in world.loaded_chunk(*c) or []
        for s in row
        if isinstance(s.terrain, GameSpace.WallTerrain)
    ]


def test_structures_wall_in_a_yard_and_moved_nothing_but_the_wilds_under_them(
    monkeypatch,
):
    size = GameSpace.CHUNK_SIZE

    def world():
        w = GameSpace.World("Compounds", 192, 192, seed=4)
        for x in range(0, 192, size):
            for y in range(0, 192, size):
                w.space_at(x, y)
        return w

    built = world()
    walls = _walls(built)
    assert walls and all(
        type(wall) is GameSpace.Space for wall in walls
    )  # nothing is ever walled in
    assert all(
        0 < wall.x % size < size - 1 and 0 < wall.y % size < size - 1 for wall in walls
    )  # whole in a chunk
    wall = walls[0]
    assert not built.is_coords_valid(wall.x, wall.y) and "wall" == wall.terrain.label
    raider = Actors.Raider(built, 50, "Climber")
    built.add_actor(
        raider,
        next(s for s in built.get_adjacent_spaces(wall) if built.is_space_valid(s)),
    )
    start = raider.location
    assert (
        raider.attempt_move((wall.x - start.x, wall.y - start.y))[0].failed
        and raider.location is start
    )
    yards = [
        s
        for wall in walls
        for s in built.get_adjacent_spaces(wall)
        if isinstance(s.terrain, GameSpace.RuinsTerrain)
    ]
    assert yards  # cover, behind the walls

    monkeypatch.setattr(GameSpace, "COMPOUND_CHANCE", 0)
    bare = world()
    assert not _walls(bare)
    assert _layout(built) == [
        (kind, x, y) for kind, x, y in _layout(bare) if built.is_coords_valid(x, y)
    ]


def test_a_greedy_walker_gets_through_every_structure(monkeypatch):
    """Nothing that walks plans a route (Actor.step), so a structure must leave a closer step open whichever way a
    walker comes at it and wherever it is going: or raiders pile up on a wall and a /raid never comes home.
    """
    monkeypatch.setattr(GameSpace, "COMPOUND_CHANCE", 1)
    size = GameSpace.CHUNK_SIZE
    for plan in GameSpace.STRUCTURES:
        monkeypatch.setattr(GameSpace, "STRUCTURES", [plan])
        world = GameSpace.World("Walls", 5 * size, 5 * size, seed=3)
        for cx, cy in product(range(5), repeat=2):
            world.space_at(cx * size, cy * size)
        chunk = next(
            rows
            for cx, cy in product(range(1, 4), repeat=2)
            if _walls_in(rows := world.loaded_chunk(cx, cy))
        )
        walls = _walls_in(chunk)
        x0, y0 = min(w.x for w in walls), min(w.y for w in walls)
        x1, y1 = x0 + len(plan[0]), y0 + len(plan)
        walker = Actors.Raider(world, 50, "Walker")
        world.add_actor(walker, world.space_at(x0 - 1, y0 - 1))
        box = [
            world.space_at(x, y)
            for x in range(x0 - 2, x1 + 2)
            for y in range(y0 - 2, y1 + 2)
        ]
        far = [
            world.space_at(x, y)
            for x in range(x0 - 10, x1 + 10)
            for y in range(y0 - 10, y1 + 10)
            if x in (x0 - 10, x1 + 9) or y in (y0 - 10, y1 + 9)
        ]
        for start in box:
            for goal in box + far:
                if not (world.is_space_valid(start) and world.is_space_valid(goal)):
                    continue
                walker.location = start
                for _ in range(2 * size):
                    if walker.location == goal or not walker.step(goal):
                        break
                assert walker.location == goal, (plan, start, goal, walker.location)


def _walls_in(rows):
    return [
        s
        for row in rows or []
        for s in row
        if isinstance(s.terrain, GameSpace.WallTerrain)
    ]


def test_ruins_hide_you_from_raiders_and_a_plaza_shows_you_from_twice_as_far(adapter):
    world, player = adapter.world, adapter.get_player(1)
    sight = GameSpace.NPC_SIGHT
    corner = _open_ground(world, 2 * sight + 1)
    player.location = corner
    near, far = world.space_at(corner.x + sight, corner.y), world.space_at(
        corner.x + 2 * sight, corner.y
    )
    corner.terrain = GameSpace.RuinsTerrain()
    assert (
        world.prey_in_sight(world.space_at(corner.x + 1, corner.y)) is None
    )  # not even from next door
    corner.terrain = GameSpace.PlazaTerrain()
    assert world.prey_in_sight(far) is player
    corner.terrain = GameSpace.SandTerrain()
    assert world.prey_in_sight(near) is player and world.prey_in_sight(far) is None


def test_a_raider_does_not_see_past_its_sight(adapter, lone_raider):
    world = adapter.world
    player = adapter.get_player(1)
    corner = _open_ground(world, GameSpace.NPC_SIGHT + 2)
    player.location = corner
    npc = _even_tempered(Actors.Raider(world, 50, "Shortsighted"))
    world.add_actor(npc, world.space_at(corner.x + GameSpace.NPC_SIGHT + 1, corner.y))

    assert [e for e in world.tick() if e.target is player] == []
    assert npc.quarry is None


def test_raiders_leave_you_alone_in_town(adapter, lone_raider):
    world = adapter.world
    player = adapter.get_player(1)
    town = player.location = world.starting_town
    beside = next(
        s
        for s in world.get_adjacent_spaces(town, GameSpace.NPC_SIGHT)
        if world.is_space_valid(s) and not isinstance(s, GameSpace.Town)
    )
    npc = Actors.Raider(world, 50, "Loiterer")
    world.add_actor(npc, beside)

    assert [e for e in world.tick() if e.target is player] == []
    assert npc.quarry is None


def test_a_wounded_raider_runs_from_you(adapter, lone_raider):
    """It used to stand there and take it. Now its kit is something you chase down."""
    world = adapter.world
    player = adapter.get_player(1)
    corner = _open_ground(world, 5, 5)
    player.location = world.space_at(
        corner.x + 2, corner.y + 2
    )  # open ground two squares every way
    npc = _even_tempered(Actors.Raider(world, 50, "Coward"))
    world.add_actor(npc, player.location)  # face to face
    npc.hit_points = 10  # under its flee line, so it retreats
    hit_points = player.hit_points

    gaps = []
    for _ in range(2):
        assert [
            e for e in world.tick() if e.target is player
        ] == []  # no hits, no warnings
        gaps.append(npc.location.distance(player.location))
    assert 0 < gaps[0] < gaps[1]
    assert player.hit_points == hit_points


@pytest.mark.parametrize(
    "hit_points, in_sight, chosen",
    [
        (50, True, "Hunt"),
        (10, True, "Retreat"),
        (50, False, "Wander"),
        (10, False, "Wander"),
    ],
)
def test_a_raider_brain_picks_the_best_scoring_action(
    adapter, hit_points, in_sight, chosen
):
    world = adapter.world
    player = adapter.get_player(1)
    corner = _open_ground(world, 5, 5)
    player.location = world.space_at(corner.x + 2, corner.y + 2)
    npc = _even_tempered(Actors.Raider(world, 50, "Picker"))
    npc.hit_points = hit_points
    world.add_actor(npc, world.space_at(corner.x, corner.y + 2))  # two squares west
    if not in_sight:
        player.location = None  # nobody to see
    npc.brain.act(world)
    assert npc.brain.action == chosen


@pytest.mark.parametrize(
    "aggression, caution, chosen", [(1, 0, "Hunt"), (0, 1, "Wander")]
)
def test_a_raider_weighs_its_odds_by_temper(adapter, aggression, caution, chosen):
    """A 10 hit point raider against a fresh character: the bold one comes anyway, the careful one lets them be."""
    world = adapter.world
    player = adapter.get_player(1)
    corner = _open_ground(world, 5)
    player.location = corner
    npc = Actors.Raider(world, 10, "Runt")
    npc.brain.aggression, npc.brain.caution = aggression, caution
    world.add_actor(npc, world.space_at(corner.x + 3, corner.y))
    assert npc.hit_points < player.hit_points / 4  # long odds
    npc.brain.act(world)
    assert npc.brain.action == chosen


def _plain_block(world, size):
    """A size x size block of open paving, none of it ruins or road, and its top-left square."""
    corner = _open_ground(world, size, size)
    for i in range(size):
        for j in range(size):
            world.space_at(corner.x + i, corner.y + j).terrain = GameSpace.SandTerrain()
    return corner


def test_a_cautious_raider_lies_in_wait_by_a_road_and_jumps_out(
    adapter, lone_raider, monkeypatch
):
    world = adapter.world
    monkeypatch.setattr(world, "stocked_caches", lambda: [])
    player = adapter.get_player(1)
    player.location = None  # nobody about yet
    corner = _plain_block(world, 13)
    x, y = corner.x + 6, corner.y + 6
    spot = world.space_at(x, y)
    spot.terrain = GameSpace.RuinsTerrain()
    world.space_at(x + 1, y).terrain = GameSpace.RoadTerrain()
    npc = Actors.Raider(world, 50, "Vex")
    npc.brain.aggression = npc.brain.caution = 1
    world.add_actor(npc, world.space_at(x + 3, y))

    for _ in range(4):
        assert npc.brain.act(world) == []
        assert npc.brain.action == "Ambush"
    assert npc.location is spot  # walked to the ruins, and waits there

    player.location = world.space_at(x - 4, y)  # in sight, not yet in reach
    assert npc.brain.act(world) == [] and npc.brain.action == "Ambush"
    assert npc.location is spot
    assert "Vex" not in adapter.look_text(player)  # hidden in the ruins
    player.location = world.space_at(x - 2, y)
    [news] = npc.brain.act(world)
    assert news.text == "Vex jumps out of the ruins, 2 squares to the east."
    assert "Vex (raider)" in adapter.look_text(player)


def test_a_hurt_raider_falls_back_on_another(adapter, lone_raider):
    world = adapter.world
    adapter.get_player(1).location = None
    corner = _plain_block(world, 6)
    hurt = _even_tempered(Actors.Raider(world, 50, "Limp"))
    friend = Actors.Raider(world, 50, "Pal")
    world.add_actor(hurt, corner)
    world.add_actor(friend, world.space_at(corner.x + 4, corner.y))
    hurt.hit_points = 5
    hurt.brain.act(world)
    assert hurt.brain.action == "Regroup"
    assert hurt.location.x == corner.x + 1


def test_outgunned_raiders_band_together_and_hunt_as_a_pack(adapter, lone_raider):
    world = adapter.world
    player = adapter.get_player(1)
    corner = _plain_block(world, 8)
    player.location = corner
    first = _even_tempered(Actors.Raider(world, 20, "One"))
    second = _even_tempered(Actors.Raider(world, 20, "Two"))
    world.add_actor(first, world.space_at(corner.x + 4, corner.y))
    world.add_actor(second, world.space_at(corner.x + 7, corner.y))
    assert (
        Behavior._odds(first, world, player)
        < Behavior.OUTGUNNED
        <= 40 / (40 + player.hit_points)
    )
    first.brain.act(world)
    assert first.brain.action == "Regroup"  # alone it won't take them on
    assert first.location.x == corner.x + 5
    second.location = world.space_at(corner.x + 6, corner.y)  # side by side now
    first.brain.act(world)
    assert first.brain.action == "Hunt"


def test_a_raider_you_drove_off_heals_and_comes_back_for_you(adapter, lone_raider):
    world = adapter.world
    adapter.register_player(2, "Bystander")
    player, bystander = adapter.get_player(1), adapter.get_player(2)
    corner = _open_ground(world, 5)
    player.location = world.space_at(corner.x + 4, corner.y)
    bystander.location = world.space_at(
        corner.x + 2, corner.y
    )  # nearer, but not who hurt it
    npc = _even_tempered(Actors.Raider(world, 50, "Grudge"))
    world.add_actor(npc, corner)
    npc.hit_points = 5

    assert npc.brain.update(player) is None  # disengages from the fight
    assert npc.brain.grudge is player and npc.brain.grudge_tick == world.ticks
    news, actions = [], []
    for _ in range(60):
        npc.location = corner  # hold it still, so only its mind changes
        news += [e.text for e in npc.brain.act(world)]
        actions.append(npc.brain.action)
        if news:
            break
    healed_at = actions.index("Hunt")
    assert set(actions[:healed_at]) == {"Retreat"}  # backs off until healed
    assert npc.hit_points >= npc.hit_points_max * Behavior.RALLY_AT
    assert news == ["Grudge is back for you, 4 squares to the west."]
    assert npc.quarry is player  # past the bystander
    npc.location = player.location
    npc.brain.update(player)
    assert npc.brain.grudge is None  # paid back


def test_npcs_never_walk_into_unmade_ground():
    """Only players explore: a raider at the edge of the known map stays on it, so the map stays small."""
    world = GameSpace.World("Edgeland", 256, 256, seed=WORLD_SEED)
    size = GameSpace.CHUNK_SIZE
    cx, cy = next(
        (cx, cy)
        for cx, cy in world.loaded_chunks()
        if (cx + 1) * size < world.width and world.loaded_chunk(cx + 1, cy) is None
    )
    edge = next(
        space
        for space in (
            world.space_at((cx + 1) * size - 1, y)
            for y in range(cy * size, (cy + 1) * size)
        )
        if space.terrain.walkable
    )
    npc = Actors.Raider(world, 50, "Scout")
    world.add_actor(npc, edge)
    chunks = len(world.loaded_chunks())

    assert npc.attempt_move((1, 0))[0].failed
    assert npc.location is edge and world.loaded_chunk(cx + 1, cy) is None

    watcher = Actors.PlayerCharacter(parent_world=world, name="Watcher")
    world.add_actor(watcher)
    watcher.location = world.space_at(edge.x - 1, edge.y)  # beside it, so it's awake
    for _ in range(200):
        world.tick()
    assert len(world.loaded_chunks()) == chunks


# --- Names: the word lists are data, so the loader is what needs guarding ------------------------


def test_every_name_list_in_the_json_builds_a_usable_generator():
    from Discordia.GameLogic import StringGenerator

    assert set(StringGenerator.GENERATORS) >= {
        "town",
        "wilds",
        "character_male",
        "character_female",
    }
    for key, generator in StringGenerator.GENERATORS.items():
        assert (
            generator.roots and generator.postfixes
        ), f"{key} has nothing to build from"
        assert generator.generate_name().strip(), f"{key} generated an empty name"


def test_a_broken_names_file_fails_at_load_not_mid_game(tmp_path):
    from Discordia.GameLogic import StringGenerator

    broken = tmp_path / "names.json"
    broken.write_text('{"town": {"prefixes": [], "roots": []}}', encoding="utf-8")
    with pytest.raises(TypeError):  # postfixes missing
        StringGenerator.load(broken)


# --- Weapons: the stat blocks are data, so the loader is what needs guarding ---------------------


def test_every_weapon_stat_block_builds_the_weapon_it_names():
    for class_name, stats in Weapons.STATS.items():
        weapon = getattr(Weapons, class_name)()
        assert weapon.name == stats["name"]
        # .damage is behaviour (bursts, pellets, jams); the stat block only sets the base
        assert weapon._base_damage == stats["base_damage"]
        assert weapon.weight_lb == stats.get("weight_lb", 0)


def test_a_misspelled_enum_in_the_stats_fails_at_load(tmp_path):
    bad = tmp_path / "weapons.json"
    bad.write_text('{"AK47": {"caliber": "MM_999"}}', encoding="utf-8")
    with pytest.raises(AttributeError):
        Weapons.load_stats(bad)


def test_every_armor_stat_block_builds_the_armor_it_names():
    for class_name, stats in Armor.STATS.items():
        piece = getattr(Armor, class_name)()
        assert piece.name == stats["name"]
        assert piece.weight_lb == stats["weight_lb"]
        assert piece.coverage == stats["coverage"]
        # armor_count rolls against coverage, so the stat block is checked on the field behind it
        assert piece._armor_count == stats["armor_count"]


# --- Weapon-specific modifiers -------------------------------------------------------------------


def _wielding(weapon, terrain=None):
    """A character holding `weapon` while standing on `terrain`. Modifiers read the player off equip."""
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    character.location = Space(1, 1, terrain or GrassTerrain())
    weapon.on_equip(character)
    return weapon


def _ammo_for(weapon, quantity=500):
    actor = Actors.PlayerCharacter(parent_world=None, name="Loader")
    actor.inventory.append(Items.Ammo(caliber=weapon.caliber, quantity=quantity))
    return actor


def test_every_weapon_runs_out_of_damage_without_ever_going_negative():
    """World.attack_() walks outwards until a shot does no damage, so a modifier that never decays hangs it."""
    for class_name in Weapons.STATS:
        for terrain in (MountainTerrain(), WaterTerrain(), GrassTerrain()):
            weapon = _wielding(getattr(Weapons, class_name)(), terrain)
            if not isinstance(weapon, Weapons.RangedWeapon):
                continue
            damages = [weapon.calc_damage(d) for d in range(20)]
            assert min(damages) >= 0, (class_name, damages)
            assert int(damages[-1]) == 0, (class_name, damages)


def test_jezail_and_lebel_want_opposite_ground():
    high, low = MountainTerrain(), GrassTerrain()
    assert _wielding(Weapons.Jezail(), high).calc_damage(1) > _wielding(
        Weapons.Jezail(), low
    ).calc_damage(1)
    assert _wielding(Weapons.Lebel(), low).calc_damage(1) > _wielding(
        Weapons.Lebel(), high
    ).calc_damage(1)


def test_owen_ignores_falloff_in_the_mud():
    wet = _wielding(Weapons.OwenSMG(), WaterTerrain())
    dry = _wielding(Weapons.OwenSMG(), GrassTerrain())
    assert wet.calc_damage(3) == wet.damage
    assert dry.calc_damage(3) < dry.damage


def test_martini_henry_hits_hardest_in_your_face():
    rifle = Weapons.MartiniHenry()
    assert rifle.calc_damage(0) == rifle.damage * 2
    assert rifle.calc_damage(3) < rifle.calc_damage(1)
    assert rifle.calc_damage(9) == 0


def test_mosin_nagant_rewards_distance_up_to_its_range():
    rifle = Weapons.MosinNagant()
    assert rifle.calc_damage(3) > rifle.calc_damage(0)
    assert rifle.calc_damage(rifle.range_) > 0
    assert rifle.calc_damage(rifle.range_ + 1) == 0


def test_belt_fed_fire_ramps_and_a_reload_starts_it_over():
    gun = Weapons.PKM()
    cold = gun.damage
    for _ in range(5):
        gun.on_damage()
    assert gun.damage > cold
    for _ in range(100):
        gun.on_damage()
    assert gun.damage == cold * 2  # the ramp is capped
    gun.reload(_ammo_for(gun))
    assert gun.damage == cold


def test_a_bipod_deploys_itself_on_high_ground():
    on_the_flat = _wielding(Weapons.RPK(), GrassTerrain())
    on_the_rocks = _wielding(Weapons.RPK(), MountainTerrain())
    on_the_flat.calc_damage(1)
    on_the_rocks.calc_damage(1)
    assert on_the_rocks.mounted and not on_the_flat.mounted
    assert on_the_rocks.calc_damage(3) > on_the_flat.calc_damage(3)


def test_mounting_a_machine_gun_steadies_it():
    gun = Weapons.FNMinimi()
    loose = gun.calc_damage(3)
    gun.mounted = True
    assert gun.calc_damage(3) > loose
    gun.mounted = False
    assert gun.calc_damage(3) == loose


def test_ppsh_drum_rips_until_it_is_half_empty():
    smg = Weapons.PPSh41()
    assert smg.burst_size == 3
    while smg.current_capacity > smg.capacity / 2:
        smg.on_damage()
    assert smg.burst_size == 1


def test_the_garand_ping_costs_you_the_shot_after_the_reload():
    rifle = Weapons.M1Garand()
    full_power = rifle.damage
    for _ in range(rifle.capacity):
        rifle.on_damage()
    assert rifle.is_empty
    rifle.reload(_ammo_for(rifle))
    assert rifle.damage == full_power / 2  # they heard the clip go
    rifle.on_damage()
    assert rifle.damage == full_power


def test_a_jammed_sten_still_shoots_and_clears_itself(monkeypatch):
    smg = Weapons.Sten()
    full_power = smg.damage
    monkeypatch.setattr(Weapons.random, "random", lambda: 0.0)  # always jams
    smg.on_damage()
    assert 0 < smg.damage < full_power
    smg.on_damage()
    assert smg.damage == full_power  # cleared, and cannot jam twice running


def test_single_loaders_take_one_round_per_reload():
    rifle = Weapons.Lebel()
    for _ in range(rifle.capacity):
        rifle.on_damage()
    actor = _ammo_for(rifle)
    rifle.reload(actor)
    assert rifle.current_capacity == 1
    rifle.reload(actor)
    assert rifle.current_capacity == 2


def test_a_chambered_rifle_reloads_to_one_over_a_full_magazine():
    rifle = Weapons.LeeEnfield()
    rifle.on_damage()
    rifle.reload(_ammo_for(rifle))
    assert rifle.current_capacity == rifle.capacity + 1


def test_every_generated_town_has_a_named_industry():
    """MilitaryBase is abstract and has no name, but generation used to hand it to towns anyway."""
    industries = {
        GameSpace.Town.generate_town(
            0, 0, GrassTerrain()
        ).industry.name  # raises if abstract
        for _ in range(200)
    }
    assert {"Eastern Military Base", "Western Military Base"} & industries


def test_deaths_and_kills_are_counted_for_the_digest(adapter):
    world = adapter.world
    player = adapter.get_player(1)
    wilds = world.wilds[0]
    player.location = wilds
    player.take_damage(player.hit_points_max)
    assert world.stats.deaths_by_level == {wilds.level: 1}

    mook = Actors.NPC(world, 1, "Mook")
    world.add_actor(mook, player.location)
    player.equip(Weapons.Hammer())
    adapter.attack(player, None)
    assert world.stats.kills == 1


def test_odd_jobs_pay_a_shift_in_hand_and_end_when_you_walk(adapter):
    world, player = adapter.world, adapter.get_player(1)
    player.currency = 0
    text = adapter.work(player)
    shift = Actors.WORK_WAGE * Actors.WORK_SHIFT_TICKS // Actors.WORK_PAY_TICKS
    assert f"${shift} over the next 60 minutes" in text
    world.advance(
        Actors.WORK_SHIFT_TICKS * 3
    )  # a restart's catch-up pays the shift, not the downtime
    assert player.currency == shift and player.work_until is None

    adapter.work(player)
    world.advance(Actors.WORK_PAY_TICKS)
    adapter.move_player(player, _quiet_step_out_of_town(world))
    world.advance(Actors.WORK_SHIFT_TICKS)
    assert player.currency == shift + Actors.WORK_WAGE, "walking off ends the shift"


def test_gathering_turns_up_firewood_on_quiet_ground_to_sell_in_town(adapter):
    world, player = adapter.world, adapter.get_player(1)
    with pytest.raises(ValueError, match="town work"):
        adapter.gather(player)
    d = _quiet_step_out_of_town(world)
    adapter.move_player(player, d)
    if world.danger_at(player.location) > Actors.GATHER_MAX_DANGER:
        pytest.skip("the ground next to the starting town rolled rough")
    adapter.gather(player)
    world.advance(Actors.WORK_SHIFT_TICKS * 2)
    wood = [item for item in player.inventory if isinstance(item, Items.Firewood)]
    assert (
        len(wood) == Actors.WORK_SHIFT_TICKS // Actors.GATHER_TICKS
        and player.work_until is None
    )

    adapter.move_player(player, (-d[0], -d[1]))
    money = player.currency
    assert (
        world.starting_town.store.buy_item(wood[0], player) == 10
        and player.currency == money + 10
    )

    player.location = rough = GameSpace.Wilds(0, 0, "Rough")
    rough.level = Actors.GATHER_MAX_DANGER + 1
    with pytest.raises(ValueError, match="Too rough"):
        adapter.gather(player)


def test_a_sold_out_store_restocks_on_the_hour(adapter):
    world, player = adapter.world, adapter.get_player(1)
    store, player.currency = world.starting_town.store, 10**6
    hammers = lambda: [i for i in store.inventory if isinstance(i, Weapons.Hammer)]
    store.inventory.append(
        Weapons.Hammer()
    )  # whatever the roll stocked, there's one to sell out
    while hammers():
        assert store.sell_item(store.inventory.index(hammers()[0]), player)
    world.advance(
        GameSpace.STORE_RESTOCK_TICKS - world.ticks % GameSpace.STORE_RESTOCK_TICKS - 1
    )
    assert not hammers(), "not before the hour"
    world.advance(1)
    assert len(hammers()) == 1 and {type(i) for i in store.inventory} >= set(
        Data.stocked()
    )


def test_a_fed_goat_milks_into_the_stash_until_it_goes_hungry(adapter):
    world, player = adapter.world, adapter.get_player(1)
    world.ticks = 0  # on a milking boundary, so the count comes out even
    money = player.currency
    player.adopt_pet("Bibi", world.ticks)
    assert (
        player.currency == money - Actors.PET_PRICE
        and "Bibi is fed" in adapter.pet_text(player)
    )

    world.advance(
        Actors.PET_FEED_TICKS * 2
    )  # half of it hungry: downtime runs through advance the same way
    milk = [item for item in player.stash if isinstance(item, Items.GoatMilk)]
    assert len(milk) == Actors.PET_FEED_TICKS // Actors.PET_MILK_TICKS
    assert "hungry" in adapter.pet_text(player)

    player.feed_pet(world.ticks)
    world.advance(Actors.PET_MILK_TICKS)
    assert (
        len([item for item in player.stash if isinstance(item, Items.GoatMilk)])
        == len(milk) + 1
    )
    assert (
        world.starting_town.store.buy_item(milk[0], player) == 15
    )  # sold in town, like firewood


def test_a_goat_says_once_when_it_goes_hungry(adapter):
    world, player = adapter.world, adapter.get_player(1)
    player.adopt_pet("Bibi", world.ticks)
    world.advance(Actors.PET_FEED_TICKS - 1)

    def beeps():
        return [
            e for e in world.tick() if e.target is player and "Bibi is hungry" in e.text
        ]

    assert (
        len(beeps()) == 1 and not beeps()
    ), "on the tick it goes hungry, and not again"
    player.feed_pet(world.ticks)
    world.advance(Actors.PET_FEED_TICKS - 1)
    assert len(beeps()) == 1, "every time it goes hungry"


def test_a_fed_dog_fetches_salvage_on_a_quiet_step_and_a_hungry_one_stays_home(
    adapter, monkeypatch
):
    world, player = adapter.world, adapter.get_player(1)
    monkeypatch.setattr(Actors, "PET_FETCH_CHANCE", 1)
    player.adopt_pet("Rex", world.ticks, "dog")
    here = next(
        w
        for w in world.wilds
        if isinstance(world.space_at(w.x + 1, w.y), GameSpace.Wilds)
    )
    there = world.space_at(here.x + 1, here.y)
    here.quiet_until = there.quiet_until = (
        world.ticks + 10**6
    )  # nothing happens on either: quiet steps

    def step(shift):
        before = len([i for i in player.inventory if isinstance(i, Items.Salvage)])
        text = move_text(player.attempt_move(shift), "east")
        return (
            len([i for i in player.inventory if isinstance(i, Items.Salvage)]) - before,
            text,
        )

    player.location = here
    assert step((1, 0)) == (1, "Rex trots back with a piece of salvage.")
    world.advance(Actors.PET_FEED_TICKS)
    assert step((-1, 0)) == (0, "You move east.") and "stays home" in adapter.pet_text(
        player
    )
    assert not any(
        isinstance(item, Items.GoatMilk) for item in player.stash
    ), "a dog gives no milk"


def test_one_goat_each_and_it_has_to_be_paid_for():
    character = Actors.PlayerCharacter(parent_world=None, name="Tester")
    with pytest.raises(ValueError, match="pet adopt"):
        character.feed_pet(0)
    character.currency, character.stash_currency = (
        Actors.PET_PRICE - 1,
        1,
    )  # short in the pocket, the stash covers it
    character.adopt_pet(None, 0)
    assert character.pet_name and (character.currency, character.stash_currency) == (
        0,
        0,
    )
    with pytest.raises(ValueError, match="already"):
        character.adopt_pet("Another", 0)
    with pytest.raises(ValueError, match="carried and stashed"):
        character.feed_pet(0)


def test_a_goat_fed_on_time_gives_twice_the_milk_until_it_goes_hungry(adapter):
    world, player = adapter.world, adapter.get_player(1)
    world.ticks = 0
    player.adopt_pet("Bibi", world.ticks)
    for _ in range(Actors.PET_CARE_MAX):  # each one just before the last meal runs out
        world.advance(Actors.PET_FEED_TICKS - 1)
        player.feed_pet(world.ticks)
    assert player.pet_yield == 2 and "happy goat" in adapter.pet_text(player)
    before = len(player.stash)
    world.advance(Actors.PET_MILK_TICKS)
    assert len(player.stash) - before == 2

    world.advance(
        Actors.PET_FEED_TICKS
    )  # hungry now: the next meal starts the count over
    player.feed_pet(world.ticks)
    assert player.pet_care == 0 and player.pet_yield == 1


def test_a_goat_left_hungry_for_days_wanders_off(adapter):
    world, player = adapter.world, adapter.get_player(1)
    player.adopt_pet("Bibi", world.ticks)
    world.advance(Actors.PET_FEED_TICKS + Actors.PET_RUNAWAY_TICKS - 1)
    assert not player.pet_gone(
        world.ticks
    ) and "wanders off within 1 day" in adapter.pet_text(player)
    world.advance(1)
    assert player.pet_gone(world.ticks) and "wandered off" in adapter.pet_text(player)
    with pytest.raises(ValueError, match="wandered off"):
        player.feed_pet(world.ticks)
    player.adopt_pet("Gul", world.ticks)  # room for another
    assert player.pet_name == "Gul" and not player.pet_gone(world.ticks)


# --- Endgame: boss loot, warlords on the deepest caches, hideout rooms ------------------------------


def test_boss_loot_comes_from_nowhere_else_and_its_ammo_is_on_the_shelves():
    loot = set(Actors.BOSS_LOOT)
    assert not loot & set(Data.stocked()) and not loot & set(GameSpace.CACHE_ONLY)
    assert {Weapons.AmmoPG7V, Weapons.Ammo939} <= set(Data.stocked())
    rpg = Weapons.RPG7()
    assert rpg.caliber == Weapons.AmmoPG7V().caliber and rpg.is_single_shot
    assert Weapons.VSS().caliber == Weapons.Ammo939().caliber
    assert Armor.Chest6B4()._armor_count > Armor.Chest6B45()._armor_count


def test_a_warlord_holds_the_deepest_cache_until_killed_and_returns_with_its_refill(
    adapter, lone_raider
):
    world, player = adapter.world, adapter.get_player(1)
    spot = _open_ground(world, 1)
    cache = GameSpace.Cache(spot.x, spot.y, spot.terrain)
    cache.level = GameSpace.WILDS_MAX_LEVEL
    world.caches.append(cache)
    player.location = world.starting_town  # near, but safe in town
    assert world.near_a_player(cache)

    def warlords():
        return [n for n in world.npcs if isinstance(n, Actors.Warlord)]

    world.tick()
    world.tick()
    [boss] = warlords()  # posted once, not once a tick
    assert "dug in" in cache.run_event(player)[0].text and cache.looted_at is None

    boss.take_damage(Actors.BOSS_HIT_POINTS)
    response = GameSpace.PlayerActionResponse()
    player.currency = 0
    player.loot(boss, response)
    assert player.currency == Actors.BOSS_CURRENCY
    assert len(response.items) == 1 and isinstance(response.items[0], Actors.BOSS_LOOT)
    assert any(boss.name in text for _, text in world.announcements)

    world.tick()
    assert warlords() == []  # dead, and not back before the refill
    assert "find a cache" in cache.run_event(player)[0].text

    world.ticks += GameSpace.CACHE_REFILL_TICKS
    world.tick()
    assert len(warlords()) == 1


def test_a_warlord_never_flees_and_hits_through_the_best_armor(adapter):
    world, player = adapter.world, adapter.get_player(1)
    player.equip(Armor.Chest6B4())
    player.equip(Armor.HelmAltyn())
    boss = Actors.Warlord.generate()
    boss.parent_world = world
    boss.hit_points = 1
    health = player.hit_points
    assert boss.brain.update(player) == Actors.BOSS_ATTACK
    assert player.hit_points < health


def test_armor_stops_a_hit_but_never_heals():
    player = Actors.PlayerCharacter(parent_world=None, name="Tester")
    player.equip(Armor.Chest6B4())  # stops 4.8 at the least, against a raider's 2
    player.hit_points = 10
    player.take_damage(2)
    assert player.hit_points == 10


def test_hideout_rooms_open_with_its_levels(adapter):
    player = adapter.get_player(1)

    def salvage():
        cache = GameSpace.Cache(0, 0)
        player.inventory = Actors.Inventory()
        cache.run_event(player)
        return sum(isinstance(i, Items.Salvage) for i in player.inventory)

    sight, heal, plain = player.fov, player.camp_heal, salvage()
    player.hideout_level, player.currency = 2, 10**6
    assert "workbench" in player.build_hideout()
    assert salvage() == plain + 1 and player.fov == sight
    player.hideout_level = 6
    assert player.fov == sight + 1 and player.camp_heal == heal
    player.hideout_level = 9
    assert player.camp_heal == 2 * heal and not player.has_perk("map room")
    assert "Level 12 opens a map room" in adapter.hideout_text(player)
    player.hideout_level = 12
    assert "a map room" in adapter.hideout_text(player)


# --- Saved NPC brains -----------------------------------------------------------------------------


def _save_and_load(adapter: WorldAdapter, path: Path) -> WorldAdapter:
    database = Database(path)
    database.save(adapter)
    database.close()
    database = Database(path)
    loaded = database.load()
    database.close()
    assert loaded is not None
    return loaded


def test_a_roaming_npc_keeps_its_brain_and_kit_through_a_save(adapter, tmp_path):
    world, player = adapter.world, adapter.get_player(1)
    world.npcs = []
    hunter = Actors.Raider(world, 50, "Stalker")
    hunter.quarry = player  # it has already warned them
    coward = Actors.Raider(world, 50, "Coward")
    coward.brain.action = "Retreat"
    coward.hit_points = 20  # healing, not yet back to RALLY_AT
    coward.brain.retreating = True
    coward.brain.aggression, coward.brain.greed, coward.brain.caution = 0.1, 0.2, 0.3
    coward.brain.grudge, coward.brain.grudge_tick = player, 7
    used = Weapons.Ammo9mm()
    used.take(5)
    coward.inventory += [Weapons.Hammer(), used]
    for npc, square in zip((hunter, coward, Actors.Warlord.generate()), world.wilds):
        world.add_actor(npc, square)

    loaded = _save_and_load(adapter, tmp_path / "brains.db")
    hunter, coward, warlord = loaded.world.npcs
    me = loaded.get_player(1)
    assert hunter.quarry is me
    assert hunter.brain.see(me) is None  # no second "has spotted you"
    assert coward.brain.action == "Retreat"  # still running
    assert coward.brain.hurt and coward.hit_points == 20
    assert (coward.brain.aggression, coward.brain.greed, coward.brain.caution) == (
        0.1,
        0.2,
        0.3,
    )
    assert coward.brain.grudge is me and coward.brain.grudge_tick == 7
    assert [(type(i), getattr(i, "quantity", None)) for i in coward.inventory] == [
        (Weapons.Hammer, None),
        (Weapons.Ammo9mm, used.quantity),
    ]
    assert coward.quarry is None
    assert isinstance(warlord.brain.current_state, Behavior.Aggressive)
    assert warlord.brain.current_state.flee_at == 0  # still never flees


def test_npc_rows_from_before_saved_brains_load_fresh(adapter, tmp_path):
    world, player = adapter.world, adapter.get_player(1)
    world.npcs = []
    hunter = Actors.Raider(world, 50, "Stalker")
    hunter.quarry = player
    hunter.brain.action = "Retreat"
    world.add_actor(hunter, world.wilds[0])
    path = tmp_path / "old.db"
    database = Database(path)
    database.save(adapter)
    # Back the way the build before the brain columns left it.
    database.connection.execute("ALTER TABLE npc DROP COLUMN brain")
    database.connection.execute("ALTER TABLE npc DROP COLUMN items")
    database.connection.execute(f"PRAGMA user_version = {len(MIGRATIONS) - 1}")
    database.connection.commit()
    database.close()

    migrated = Database(path)
    assert migrated.connection.execute("PRAGMA user_version").fetchone()[0] == len(
        MIGRATIONS
    )
    loaded = migrated.load()
    assert loaded is not None
    migrated.save(loaded)  # and the save path writes the new columns
    migrated.close()
    [npc] = loaded.world.npcs
    assert (npc.name, npc.quarry, list(npc.inventory)) == ("Stalker", None, [])
    assert npc.brain.action == "Wander"  # as generated


def test_a_brain_saved_under_another_version_loads_fresh(adapter, tmp_path):
    world = adapter.world
    world.npcs = []
    hunter = Actors.Raider(world, 50, "Stalker")
    hunter.brain.action = "Retreat"
    world.add_actor(hunter, world.wilds[0])
    path = tmp_path / "future.db"
    database = Database(path)
    database.save(adapter)
    database.connection.execute(
        "UPDATE npc SET brain = ?",
        ('{"version": 999, "action": "Retreat", "quarry": 1}',),
    )
    database.connection.commit()
    loaded = database.load()
    database.close()
    assert loaded is not None
    [npc] = loaded.world.npcs
    assert npc.brain.action == "Wander"
    assert npc.quarry is None


def _pile(world, player, square, values):
    """`player` dies on `square` carrying $300 and one item per value; returns the items."""
    items = [Items.Equipment(f"Thing {v}", 1, v) for v in values]
    player.inventory += items
    player.currency = 300
    player.location = square
    world.handle_player_death(player)
    return items


def test_a_greedy_raider_loots_a_death_pile_and_killing_it_gets_the_things_back(
    adapter, lone_raider
):
    world = adapter.world
    adapter.register_player(2, "Avenger")
    victim, avenger = adapter.get_player(1), adapter.get_player(2)
    avenger.location = None
    corner = _plain_block(world, 8)
    cheap, dear, dearest, middling = _pile(
        world, victim, world.space_at(corner.x + 4, corner.y), [5, 50, 90, 20]
    )
    npc = _even_tempered(Actors.Raider(world, 50, "Magpie"))
    npc.brain.greed = 1
    world.add_actor(npc, corner)

    assert [npc.brain.act(world) for _ in range(3)] == [[], [], []]
    assert npc.brain.action == "Scavenge"
    [news] = npc.brain.act(world)  # on the pile now
    pile = npc.location
    assert pile.x == corner.x + 4
    squares = Behavior._squares(victim.location, pile)
    where = GameSpace.bearing(victim.location, pile)
    assert news.target is victim
    assert (
        news.text
        == f"Someone is going through your things, {squares} squares to the {where}."
    )
    assert list(npc.inventory) == [
        dearest,
        dear,
        middling,
    ]  # what it can carry, best first
    assert npc.currency >= 300
    assert pile.remains.items == [cheap] and pile.remains.currency == 0
    assert world.stats.piles_scavenged == 1

    npc.brain.act(world)
    assert npc.brain.action != "Scavenge"  # its hands are full
    response = GameSpace.PlayerActionResponse()
    avenger.loot(npc, response)
    assert all(
        any(i is t for t in avenger.inventory) for i in (dearest, dear, middling)
    )
    assert world.stats.items_recovered == 3


def test_a_raider_leaves_a_pile_alone_while_someone_stands_near_it(
    adapter, lone_raider
):
    world = adapter.world
    adapter.register_player(2, "Guard")
    victim, guard = adapter.get_player(1), adapter.get_player(2)
    guard.player_class = (
        Actors.RaiderClass()
    )  # spared, so the raider doesn't hunt them instead
    corner = _plain_block(world, 8)
    pile = world.space_at(corner.x + 5, corner.y)
    _pile(world, victim, pile, [50])
    guard.location = world.space_at(corner.x + 7, corner.y)
    npc = _even_tempered(Actors.Raider(world, 50, "Magpie"))
    npc.brain.greed = 1
    world.add_actor(npc, corner)
    npc.brain.act(world)
    assert npc.brain.action != "Scavenge"
    guard.location = None
    npc.brain.act(world)
    assert npc.brain.action == "Scavenge"
