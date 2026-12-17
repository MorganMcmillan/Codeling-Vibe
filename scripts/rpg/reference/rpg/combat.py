from .data import XP_PER_LEVEL
from .entities import Monster, Player


def is_dead(c) -> bool:
    return c.hp <= 0


def damage(attacker, defender) -> int:
    """Damage one hit does."""
    return max(1, attacker.power - defender.armor)


def strike(attacker, defender) -> str:
    """The attacker hits the defender; returns a log line."""
    dmg = damage(attacker, defender)
    defender.hp = max(0, defender.hp - dmg)
    return f"{attacker.name} hits {defender.name} for {dmg}"


def gain_xp(player: Player, amount: int) -> bool:
    """Give the player experience; returns True if they gained a level."""
    player.xp += amount
    leveled = False
    while player.xp >= XP_PER_LEVEL * player.level:
        player.xp -= XP_PER_LEVEL * player.level
        player.level += 1
        player.max_hp += 5
        player.hp = player.max_hp
        player.power += 1
        leveled = True
    return leveled


def fight_round(player: Player, monster: Monster) -> list[str]:
    """One exchange of blows; returns the log lines."""
    lines = [strike(player, monster)]
    if is_dead(monster):
        lines.append(f"{monster.name} dies")
        if gain_xp(player, monster.xp_reward):
            lines.append(f"{player.name} reaches level {player.level}")
    else:
        lines.append(strike(monster, player))
    return lines
