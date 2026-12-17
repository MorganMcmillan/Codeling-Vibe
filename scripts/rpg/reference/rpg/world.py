from .data import DIRECTIONS, ROOMS
from .entities import Monster, Player, make_monster


def move(player: Player, key: str) -> str:
    """Walk one step; returns a log line."""
    dx, dy = DIRECTIONS[key]
    new = (player.pos[0] + dx, player.pos[1] + dy)
    if new not in ROOMS:
        return "You cannot go that way"
    player.pos = new
    return f"You enter the {ROOMS[new]['title']}"


def spawn_monster(pos: tuple) -> Monster | None:
    """The monster living in a room, or None."""
    kind = ROOMS.get(pos, {}).get("monster")
    return make_monster(kind) if kind else None
