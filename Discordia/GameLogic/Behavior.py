from __future__ import annotations

import random
from abc import ABC
from typing import List, Optional, TYPE_CHECKING

from Discordia.GameLogic import GameSpace

if TYPE_CHECKING:
    from Discordia.GameLogic import Actors

# The share of its hit points at which an NPC stops fighting and backs off. A raider's caution moves its own line
# between half and one and a half times this.
FLEE_AT = 0.25
# A raider that backed off comes back into play once healed to this share of its hit points.
RALLY_AT = 0.75
# What a raider heals each tick it's awake and not fighting, as a share of its hit points, at least one: a 50 hit
# point raider takes about 25 ticks from its flee line back to RALLY_AT. At 0 a wounded raider never comes back
# (10 seeds x 2000: deaths 5.9 at 0, 6.7 at 0.01, 8.7 at 0.02, with about 27 grudges coming back at either rate).
NPC_HEAL_SHARE = 0.01
# How much more a raider wants to hunt the player it holds a grudge against.
GRUDGE_BONUS = 0.3
# Ambush: a raider with nobody in sight looks this many squares around for ruins beside a road or a stocked cache,
# and lying in wait there lets a player come this close before it jumps out. No free first hit (ROADMAP).
AMBUSH_RANGE = 3
AMBUSH_REACH = 2
# Regroup: a hurt raider, or one whose pack has under this share of the odds (its hit points and those of the
# raiders a square or less away, against the prey's), steps toward another raider within NPC_SIGHT.
OUTGUNNED = 1 / 3
# Scavenge: a raider goes for a death pile within NPC_SIGHT when no player is within SCAVENGE_CLEAR squares of it or
# of the pile, and takes the most valuable things on it, up to NPC_CARRY items in all, and the money. Killing it gets
# them back (Actors.PlayerCharacter.loot). Greed decides how much it wants to.
SCAVENGE_CLEAR = 2
NPC_CARRY = 3


class State(ABC):
    """
    Represents a state in a state machine.
    """

    def on_enter(self, state_machine: "FiniteStateMachine"):
        """
        Called when the state is entered.
        """
        pass

    def on_exit(self, state_machine: "FiniteStateMachine"):
        """
        Called when the state is exited.
        """
        pass

    def update(
        self, state_machine: "FiniteStateMachine", *args, **kwargs
    ) -> Optional[int]:
        """
        Called once per turn. Returns the damage dealt, or None if the actor
        disengaged. May call state_machine.change_state() to transition.
        """
        return None

    def see(
        self, state_machine: "FiniteStateMachine", player: "Actors.PlayerCharacter"
    ) -> Optional[str]:
        """
        A player is in sight: move in response. Returns a warning to send them, if any.
        """
        return None


class FiniteStateMachine:

    def __init__(self, owner: "Actors.NPC", initial_state: Optional[State] = None):
        self.owner = owner
        self.current_state: Optional[State] = None
        if initial_state is not None:
            self.change_state(initial_state)

    def change_state(self, new_state: State):
        if self.current_state is not None:
            self.current_state.on_exit(self)
        self.current_state = new_state
        self.current_state.on_enter(self)

    def update(self, *args, **kwargs):
        if self.current_state is None:
            return None
        return self.current_state.update(self, *args, **kwargs)

    def see(self, player: "Actors.PlayerCharacter") -> Optional[str]:
        if self.current_state is None:
            return None
        return self.current_state.see(self, player)

    @property
    def action(self) -> str:
        """What it's doing, by name: its state's class."""
        return type(self.current_state).__name__

    def act(self, world: GameSpace.World) -> List[GameSpace.PlayerActionResponse]:
        """A tick with no player on its square: deal with the nearest one in sight, else take a random step."""
        return _see_or_wander(self, world)


def _see_or_wander(brain, world) -> List[GameSpace.PlayerActionResponse]:
    npc = brain.owner
    prey = world.prey_in_sight(npc.location, npc)
    if prey is None:
        npc.attempt_move(random.choice(list(GameSpace.DIRECTION_VECTORS.values())))
        return []
    warning = brain.see(prey)
    return [_warn(npc, prey, warning)] if warning else []


def _warn(npc, player, text) -> GameSpace.PlayerActionResponse:
    return GameSpace.PlayerActionResponse(
        is_successful=True, target=player, source=npc, text=text
    )


def _hunt(
    npc: "Actors.NPC", player: "Actors.PlayerCharacter", news: str = "has spotted you"
) -> Optional[str]:
    """Close in. The first time it picks you, you hear about it: a raider walks no faster than you, so the warning
    is your chance to run."""
    warning = None
    if npc.quarry is not player:
        npc.quarry = player
        squares = max(
            abs(npc.location.x - player.location.x),
            abs(npc.location.y - player.location.y),
        )
        where = GameSpace.bearing(player.location, npc.location)
        warning = (
            f"{npc.name} {news}, {squares} square{'s' * (squares != 1)} to the {where}."
        )
    npc.step(player.location)
    return warning


class Aggressive(State):
    """Hits the target every turn, until badly hurt."""

    flee_at = FLEE_AT

    def update(
        self, state_machine: FiniteStateMachine, target: "Actors.Actor"
    ) -> Optional[int]:
        npc = state_machine.owner
        if npc.hit_points <= npc.hit_points_max * self.flee_at:
            state_machine.change_state(Fleeing())
            return state_machine.update(target)
        target.take_damage(npc.base_attack)
        return npc.base_attack

    def see(
        self, state_machine: FiniteStateMachine, player: "Actors.PlayerCharacter"
    ) -> Optional[str]:
        return _hunt(state_machine.owner, player)


class Fleeing(State):
    """Disengaged: deals no damage and asks the fight to end."""

    def update(self, state_machine: FiniteStateMachine, target: "Actors.Actor") -> None:
        return None

    def see(
        self, state_machine: FiniteStateMachine, player: "Actors.PlayerCharacter"
    ) -> None:
        """Keep away, so a wounded raider is one you have to run down for its kit."""
        state_machine.owner.step(player.location, toward=False)


# --- The utility brain: roaming raiders ---------------------------------------------------------------------------
# Each tick a raider scores every action and does the best one (the first, on a tie). Its traits, rolled 0 to 1 when
# it's made, weight the scores: aggression and caution how much it likes its odds and where its flee line sits, and
# caution how much it likes an ambush, and greed how much it wants a death pile. Once hurt it backs off (or
# regroups with another raider) and heals, holding a grudge against whoever hurt it, and healed it hunts them first.
# The fight with a player on its square stays update(): hit, or disengage when hurt.


class Action(ABC):
    def score(
        self,
        npc: "Actors.NPC",
        world: GameSpace.World,
        prey: Optional["Actors.PlayerCharacter"],
    ) -> float:
        """How much it wants to do this now, 0 to 1. `prey`: the player it has its eye on (UtilityBrain.act)."""
        return 0.0

    def act(
        self,
        npc: "Actors.NPC",
        world: GameSpace.World,
        prey: Optional["Actors.PlayerCharacter"],
    ) -> List[GameSpace.PlayerActionResponse]:
        return []


def _squares(a: GameSpace.Space, b: GameSpace.Space) -> int:
    return max(abs(a.x - b.x), abs(a.y - b.y))


def _odds(npc: "Actors.NPC", world: GameSpace.World, prey) -> float:
    """Its pack's hit points against the prey's, 0.5 when even. The pack is itself and every raider a square or
    less away, so raiders that regrouped hunt together."""
    pack = sum(
        n.hit_points
        for n in world.npcs
        if isinstance(n.brain, UtilityBrain)
        and not n.is_dead
        and n.location is not None
        and _squares(n.location, npc.location) <= 1
    )
    return pack / max(1, pack + prey.hit_points)


def _loaded(world: GameSpace.World, x: int, y: int) -> Optional[GameSpace.Space]:
    """The square at (x, y) if its chunk is loaded, else None: NPCs never make map."""
    if not (0 <= x < world.width and 0 <= y < world.height):
        return None
    rows = world.loaded_chunk(x // GameSpace.CHUNK_SIZE, y // GameSpace.CHUNK_SIZE)
    return (
        None
        if rows is None
        else rows[y % GameSpace.CHUNK_SIZE][x % GameSpace.CHUNK_SIZE]
    )


def _ambush_spot(
    world: GameSpace.World, here: GameSpace.Space
) -> Optional[GameSpace.Space]:
    """The nearest ruins within AMBUSH_RANGE beside a road or a stocked cache, if any: cover where people pass."""
    caches = [(c.x, c.y) for c in world.stocked_caches()]

    def beside_traffic(s: GameSpace.Space) -> bool:
        if any(abs(s.x - x) <= 1 and abs(s.y - y) <= 1 for x, y in caches):
            return True
        return any(
            (n := _loaded(world, s.x + dx, s.y + dy)) is not None
            and isinstance(n.terrain, GameSpace.RoadTerrain)
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
        )

    spots = [
        s
        for dx in range(-AMBUSH_RANGE, AMBUSH_RANGE + 1)
        for dy in range(-AMBUSH_RANGE, AMBUSH_RANGE + 1)
        if (s := _loaded(world, here.x + dx, here.y + dy)) is not None
        and isinstance(s.terrain, GameSpace.RuinsTerrain)
        and not isinstance(s, GameSpace.Town)
        and beside_traffic(s)
    ]
    return min(spots, key=lambda s: (_squares(s, here), s.x, s.y), default=None)


class Hunt(Action):
    """Prey in sight, fit to fight and liking its odds: close in, warning them the first time.

    The odds (_odds) are nudged up by aggression and down by caution, so a lone level-1 raider mostly lets a
    veteran walk past; under Wander's 0.1, it doesn't bother. A grudge adds GRUDGE_BONUS.
    """

    def score(self, npc, world, prey):
        brain = npc.brain
        if prey is None or brain.hurt:
            return 0.0
        score = _odds(npc, world, prey) + (brain.aggression - brain.caution) / 2
        if prey is brain.grudge:
            score += GRUDGE_BONUS
        return min(1.0, max(0.0, score))

    def act(self, npc, world, prey):
        if prey is npc.brain.grudge:
            news = "is back for you"
        elif npc.brain.was == "Ambush":
            news = "jumps out of the ruins"
        else:
            news = "has spotted you"
        warning = _hunt(npc, prey, news)
        return [_warn(npc, prey, warning)] if warning else []


class Ambush(Action):
    """Lie in wait in ruins beside a road or a stocked cache (_ambush_spot), where players can't spot it, until
    someone walks within AMBUSH_REACH; then Hunt springs it. The cautious like it, over wandering and over a chase
    from afar: it holds while caution outscores the hunt."""

    def score(self, npc, world, prey):
        brain = npc.brain
        brain.spot = None
        if brain.hurt:
            return 0.0
        if prey is None:
            brain.spot = _ambush_spot(world, npc.location)
            return 0.2 * brain.caution if brain.spot is not None else 0.0
        if (
            brain.was == "Ambush"
            and _squares(npc.location, prey.location) > AMBUSH_REACH
            and _ambush_spot(world, npc.location) is npc.location
        ):
            brain.spot = npc.location
            return brain.caution
        return 0.0

    def act(self, npc, world, prey):
        npc.quarry = None  # out of sight now, so springing it is news
        if npc.brain.spot is not npc.location:
            npc.step(npc.brain.spot)
        return []


class Regroup(Action):
    """Hurt with nobody in sight, or outgunned (OUTGUNNED): step toward the nearest other raider within NPC_SIGHT,
    to heal beside it or hunt as a pack."""

    def score(self, npc, world, prey):
        brain = npc.brain
        brain.friend = min(
            (
                n
                for n in world.npcs
                if n is not npc
                and isinstance(n.brain, UtilityBrain)
                and not n.is_dead
                and n.location is not None
                and _squares(n.location, npc.location) <= GameSpace.NPC_SIGHT
            ),
            key=lambda n: _squares(n.location, npc.location),
            default=None,
        )
        if brain.friend is None:
            return 0.0
        if brain.hurt:
            return 0.5 if prey is None else 0.0
        if prey is not None and _odds(npc, world, prey) < OUTGUNNED:
            return 0.3
        return 0.0

    def act(self, npc, world, prey):
        if _squares(npc.brain.friend.location, npc.location) > 1:
            npc.step(npc.brain.friend.location)
        return []


class Scavenge(Action):
    """A death pile in sight and nobody near (SCAVENGE_CLEAR): walk to it and take the most valuable things on it,
    up to NPC_CARRY items in all, and its money. Each step there the pile's owner hears where it is, so they can
    go and take it back. Greed is how much it wants to: a greedy raider leaves a far-off player for a pile.
    """

    def score(self, npc, world, prey):
        brain = npc.brain
        brain.pile = None
        if brain.hurt or len(npc.inventory) >= NPC_CARRY:
            return 0.0

        def clear(s: GameSpace.Space) -> bool:
            return not any(
                p.location is not None and _squares(p.location, s) <= SCAVENGE_CLEAR
                for p in world.players
            )

        if not clear(npc.location):
            return 0.0
        brain.pile = min(
            (
                s
                for s in world.live_piles()
                if _squares(s, npc.location) <= GameSpace.NPC_SIGHT and clear(s)
            ),
            key=lambda s: (_squares(s, npc.location), s.x, s.y),
            default=None,
        )
        return 0.15 + 0.6 * brain.greed if brain.pile is not None else 0.0

    def act(self, npc, world, prey):
        there = npc.brain.pile
        if there is not npc.location:
            npc.step(there)
        if npc.location is not there:
            return []
        pile = there.remains
        room = NPC_CARRY - len(npc.inventory)
        taken = sorted(pile.items, key=lambda item: item.base_value, reverse=True)[
            :room
        ]
        if not taken and not pile.currency:
            return []
        pile.items = [item for item in pile.items if not any(item is t for t in taken)]
        npc.inventory += taken
        npc.taken += taken
        npc.currency += pile.currency
        pile.currency = 0
        if not pile.items:
            there.remains = None
        world.stats.piles_scavenged += 1
        owner = pile.owner
        if owner not in world.players or owner.location is None:
            return []
        squares = _squares(owner.location, there)
        where = GameSpace.bearing(owner.location, there)
        text = (
            f"Someone is going through your things, {squares} square{'s' * (squares != 1)} to the {where}."
            if squares
            else "Someone is going through your things, right here."
        )
        return [_warn(npc, owner, text)]


class Retreat(Action):
    """Hurt past its flee line with prey in sight: keep away, so its kit is something you run down."""

    def score(self, npc, world, prey):
        return 1.0 if prey is not None and npc.brain.hurt else 0.0

    def act(self, npc, world, prey):
        npc.quarry = None  # so coming back is news again
        npc.step(prey.location, toward=False)
        return []


class Wander(Action):
    """Nothing better to do: a random step."""

    def score(self, npc, world, prey):
        return 0.1

    def act(self, npc, world, prey):
        npc.attempt_move(random.choice(list(GameSpace.DIRECTION_VECTORS.values())))
        return []


class UtilityBrain:
    """A roaming raider's brain. `action` is the name of what it last did, for the save and the simulator.
    `grudge` is the player who last drove it off, and `grudge_tick` when (World.ticks; None outside a world).
    """

    ACTIONS = (Retreat(), Hunt(), Regroup(), Scavenge(), Ambush(), Wander())

    def __init__(self, owner: "Actors.NPC"):
        self.owner = owner
        self.action = "Wander"
        self.aggression, self.greed, self.caution = (random.random() for _ in range(3))
        self.retreating = False  # backing off since it crossed its flee line, until healed to RALLY_AT
        self.grudge: Optional["Actors.PlayerCharacter"] = None
        self.grudge_tick: Optional[int] = None
        self.was = self.action  # last tick's action: Hunt springs an Ambush
        # Set while scoring, for act() the same tick: where to lie in wait, who to regroup with, which pile to loot.
        self.spot: Optional[GameSpace.Space] = None
        self.friend: Optional["Actors.NPC"] = None
        self.pile: Optional[GameSpace.Space] = None

    @property
    def flee_at(self) -> float:
        return FLEE_AT * (0.5 + self.caution)

    @property
    def hurt(self) -> bool:
        """Under its flee line, or still healing from it: crossing the line sets `retreating`, RALLY_AT clears it."""
        npc = self.owner
        if npc.hit_points <= npc.hit_points_max * self.flee_at:
            self.retreating = True
        elif npc.hit_points >= npc.hit_points_max * RALLY_AT:
            self.retreating = False
        return self.retreating

    def act(self, world: GameSpace.World) -> List[GameSpace.PlayerActionResponse]:
        npc = self.owner
        if npc.hit_points < npc.hit_points_max:  # the setter caps it at full
            npc.hit_points += max(1, round(npc.hit_points_max * NPC_HEAL_SHARE))
        seen = world.players_in_sight(npc.location, npc)
        prey = next(
            (p for p in seen if p is self.grudge),
            min(seen, key=lambda p: npc.location.distance(p.location), default=None),
        )
        self.was = self.action
        best = max(self.ACTIONS, key=lambda a: a.score(npc, world, prey))
        self.action = type(best).__name__
        return best.act(npc, world, prey)

    def update(self, target: "Actors.Actor") -> Optional[int]:
        """A player on its square: hit them, or None to disengage once hurt, holding it against them."""
        npc = self.owner
        if self.hurt:
            self.action = "Retreat"
            self.grudge = target
            self.grudge_tick = npc.parent_world.ticks if npc.parent_world else None
            npc.quarry = None  # so coming back is news again
            return None
        self.action = "Hunt"
        if target is self.grudge:  # paid back: square again
            self.grudge = self.grudge_tick = None
        target.take_damage(npc.base_attack)
        return npc.base_attack

    def see(self, player: "Actors.PlayerCharacter") -> Optional[str]:
        """After disengaging from `player` on its square: back off."""
        if self.hurt:
            self.action = "Retreat"
            self.owner.step(player.location, toward=False)
            return None
        self.action = "Hunt"
        return _hunt(self.owner, player)
