from .data import ITEMS
from .entities import Player


def add_item(player: Player, item: str, count: int = 1) -> None:
    if item not in ITEMS:
        raise ValueError(item)
    player.bag[item] = player.bag.get(item, 0) + count


def use_item(player: Player, item: str) -> str:
    """Use one item from the bag; returns a log line."""
    if player.bag.get(item, 0) < 1:
        return f"You have no {item}"
    spec = ITEMS[item]
    if spec["kind"] == "heal":
        player.hp = min(player.max_hp, player.hp + spec["amount"])
    else:
        player.power += spec["bonus"]
    player.bag[item] -= 1
    if player.bag[item] == 0:
        del player.bag[item]
    return f"You use the {item}"


def describe_inventory(player: Player) -> str:
    if not player.bag:
        return "nothing"
    return ", ".join(f"{k} x{v}" for k, v in sorted(player.bag.items()))
