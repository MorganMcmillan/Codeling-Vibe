import json
from dataclasses import asdict, dataclass, field

from .data import SAVE_VERSION
from .entities import Monster, Player, make_player
from .world import spawn_monster


@dataclass
class GameState:
    player: Player
    monster: Monster | None = None
    log: list = field(default_factory=list)


def new_game(name: str) -> GameState:
    player = make_player(name)
    return GameState(player, spawn_monster(player.pos))


def save_state(state: GameState, path: str) -> None:
    """Write the game to a JSON file."""
    data = {"version": SAVE_VERSION, "player": asdict(state.player), "monster": asdict(state.monster) if state.monster else None, "log": state.log}
    with open(path, "w") as f:
        json.dump(data, f)


def load_state(path: str) -> GameState:
    """Read a game written by save_state."""
    with open(path) as f:
        data = json.load(f)
    if data["version"] != SAVE_VERSION:
        raise ValueError("incompatible save")
    p = data["player"]
    p["pos"] = tuple(p["pos"])
    return GameState(Player(**p), Monster(**data["monster"]) if data["monster"] else None, data["log"])
