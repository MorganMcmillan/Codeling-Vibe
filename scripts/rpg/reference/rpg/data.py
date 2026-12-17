XP_PER_LEVEL = 20
SAVE_VERSION = 2

MONSTERS = {
    "goblin": {"hp": 12, "power": 6, "armor": 1, "xp_reward": 10},
    "skeleton": {"hp": 16, "power": 7, "armor": 2, "xp_reward": 14},
    "ogre": {"hp": 30, "power": 10, "armor": 3, "xp_reward": 30},
}

ITEMS = {
    "potion": {"kind": "heal", "amount": 8},
    "elixir": {"kind": "heal", "amount": 20},
    "dagger": {"kind": "weapon", "bonus": 2},
}

DIRECTIONS = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0)}

ROOMS = {
    (0, 0): {"title": "Entrance Hall", "monster": None},
    (1, 0): {"title": "Mouldy Cellar", "monster": "goblin"},
    (1, 1): {"title": "Bone Pit", "monster": "skeleton"},
    (0, 1): {"title": "Ogre Den", "monster": "ogre"},
}
