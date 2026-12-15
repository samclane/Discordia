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
# it's made, weight the scores: aggression and caution how much it likes its odds and where its flee line sits; greed
# waits for death piles to go for. Once hurt it backs off and heals, holding a grudge against whoever hurt it, and
# healed it hunts them first. Later steps add actions (ambush, regroup, scavenge). The fight with a player on its
# square stays update(): hit, or disengage when hurt.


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


class Hunt(Action):
    """Prey in sight, fit to fight and liking its odds: close in, warning them the first time.

    The odds are its hit points against the prey's (0.5 when even), nudged up by aggression and down by caution, so
    a lone level-1 raider mostly lets a veteran walk past; under Wander's 0.1, it doesn't bother. A grudge adds
    GRUDGE_BONUS."""

    def score(self, npc, world, prey):
        brain = npc.brain
        if prey is None or brain.hurt:
            return 0.0
        odds = npc.hit_points / max(1, npc.hit_points + prey.hit_points)
        score = odds + (brain.aggression - brain.caution) / 2
        if prey is brain.grudge:
            score += GRUDGE_BONUS
        return min(1.0, max(0.0, score))

    def act(self, npc, world, prey):
        back = prey is npc.brain.grudge
        warning = _hunt(npc, prey, "is back for you" if back else "has spotted you")
        return [_warn(npc, prey, warning)] if warning else []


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

    ACTIONS = (Retreat(), Hunt(), Wander())

    def __init__(self, owner: "Actors.NPC"):
        self.owner = owner
        self.action = "Wander"
        self.aggression, self.greed, self.caution = (random.random() for _ in range(3))
        self.retreating = False  # backing off since it crossed its flee line, until healed to RALLY_AT
        self.grudge: Optional["Actors.PlayerCharacter"] = None
        self.grudge_tick: Optional[int] = None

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
