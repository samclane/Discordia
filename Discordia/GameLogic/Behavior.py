from __future__ import annotations

import random
from abc import ABC
from typing import List, Optional, TYPE_CHECKING

from Discordia.GameLogic import GameSpace

if TYPE_CHECKING:
    from Discordia.GameLogic import Actors

# The share of its hit points at which an NPC stops fighting and backs off.
FLEE_AT = 0.25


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


def _hunt(npc: "Actors.NPC", player: "Actors.PlayerCharacter") -> Optional[str]:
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
        warning = f"{npc.name} has spotted you, {squares} square{'s' * (squares != 1)} to the {where}."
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
# Each tick a raider scores every action and does the best one (the first, on a tie). Hunt, Retreat and Wander
# reproduce the Aggressive -> Fleeing machine above; later steps add actions (ambush, regroup, scavenge) and traits
# that weight the scores. The fight with a player on its square stays update(): hit, or disengage when hurt.


class Action(ABC):
    def score(
        self,
        npc: "Actors.NPC",
        world: GameSpace.World,
        prey: Optional["Actors.PlayerCharacter"],
    ) -> float:
        """How much it wants to do this now, 0 to 1. `prey`: the nearest player in sight, if any."""
        return 0.0

    def act(
        self,
        npc: "Actors.NPC",
        world: GameSpace.World,
        prey: Optional["Actors.PlayerCharacter"],
    ) -> List[GameSpace.PlayerActionResponse]:
        return []


class Hunt(Action):
    """Prey in sight and fit to fight: close in, warning them the first time."""

    def score(self, npc, world, prey):
        return 0.5 if prey is not None and not npc.brain.hurt else 0.0

    def act(self, npc, world, prey):
        warning = _hunt(npc, prey)
        return [_warn(npc, prey, warning)] if warning else []


class Retreat(Action):
    """Hurt past its flee line with prey in sight: keep away, so its kit is something you run down."""

    def score(self, npc, world, prey):
        return 1.0 if prey is not None and npc.brain.hurt else 0.0

    def act(self, npc, world, prey):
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
    """A roaming raider's brain. `action` is the name of what it last did, for the save and the simulator."""

    ACTIONS = (Retreat(), Hunt(), Wander())

    def __init__(self, owner: "Actors.NPC"):
        self.owner = owner
        self.action = "Wander"

    @property
    def hurt(self) -> bool:
        return self.owner.hit_points <= self.owner.hit_points_max * FLEE_AT

    def act(self, world: GameSpace.World) -> List[GameSpace.PlayerActionResponse]:
        npc = self.owner
        prey = world.prey_in_sight(npc.location, npc)
        best = max(self.ACTIONS, key=lambda a: a.score(npc, world, prey))
        self.action = type(best).__name__
        return best.act(npc, world, prey)

    def update(self, target: "Actors.Actor") -> Optional[int]:
        """A player on its square: hit them, or None to disengage once hurt."""
        if self.hurt:
            self.action = "Retreat"
            return None
        self.action = "Hunt"
        target.take_damage(self.owner.base_attack)
        return self.owner.base_attack

    def see(self, player: "Actors.PlayerCharacter") -> Optional[str]:
        """After disengaging from `player` on its square: back off."""
        if self.hurt:
            self.action = "Retreat"
            self.owner.step(player.location, toward=False)
            return None
        self.action = "Hunt"
        return _hunt(self.owner, player)
