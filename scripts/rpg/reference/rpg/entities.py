from dataclasses import dataclass, field

from .data import MONSTERS


@dataclass
class Character:
    name: str
    hp: int
    max_hp: int
    power: int
    armor: int


@dataclass
class Player(Character):
    pos: tuple = (0, 0)
    xp: int = 0
    level: int = 1
    bag: dict = field(default_factory=dict)


@dataclass
class Monster(Character):
    xp_reward: int = 0


def make_player(name: str) -> Player:
    """A level 1 hero in the entrance room."""
    return Player(name, 20, 20, 5, 1)


def make_monster(kind: str) -> Monster:
    """A fresh monster of a kind listed in the monster table."""
    m = MONSTERS[kind]
    return Monster(kind, m["hp"], m["hp"], m["power"], m["armor"], m["xp_reward"])
