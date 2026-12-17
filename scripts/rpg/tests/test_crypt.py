"""Hidden tests for the Crypt reference. Test names start with the step name so the harness can select one step with -k."""
import json

from rpg import combat, data, inventory, state, world
from rpg.entities import Monster, Player, make_monster, make_player
from rpg.ui import CryptApp


def hero(**kw):
    return Player("Hero", kw.pop("hp", 20), kw.pop("max_hp", 20), kw.pop("power", 5), kw.pop("armor", 1), **kw)


def foe(hp=12, power=6, armor=1, xp=10):
    return Monster("goblin", hp, 12, power, armor, xp)


# ---- combat ----
def test_damage_is_power_minus_armor_at_least_one():
    assert combat.damage(hero(power=9), foe(armor=3)) == 6
    assert combat.damage(hero(power=2), foe(armor=5)) == 1


def test_strike_hurts_the_defender_and_describes_it():
    h, m = hero(power=8), foe(hp=12, armor=1)
    line = combat.strike(h, m)
    assert m.hp == 5 and line == "Hero hits goblin for 7"
    m.hp = 3
    combat.strike(h, m)
    assert m.hp == 0  # never negative


def test_gain_xp_levels_up_and_heals():
    h = hero(hp=3)
    assert combat.gain_xp(h, 5) is False and (h.xp, h.level, h.hp) == (5, 1, 3)
    assert combat.gain_xp(h, 15) is True
    assert (h.level, h.xp, h.max_hp, h.hp, h.power) == (2, 0, 25, 25, 6)


def test_gain_xp_can_level_twice_and_keeps_the_remainder():
    h = hero()
    assert combat.gain_xp(h, 75) is True  # 20 for level 1, then 40 for level 2, 15 left over
    assert (h.level, h.xp) == (3, 15)


def test_fight_round_both_hit_when_the_monster_survives():
    h, m = hero(power=5), foe(hp=12, power=6)
    lines = combat.fight_round(h, m)
    assert lines == ["Hero hits goblin for 4", "goblin hits Hero for 5"] and (m.hp, h.hp) == (8, 15)


def test_fight_round_a_kill_ends_the_round_and_pays_xp():
    h, m = hero(power=20), foe(hp=5, xp=10)
    lines = combat.fight_round(h, m)
    assert lines == ["Hero hits goblin for 19", "goblin dies"] and h.hp == 20 and h.xp == 10


def test_fight_round_reports_a_level_up():
    h, m = hero(power=20, xp=15), foe(hp=5, xp=10)
    assert combat.fight_round(h, m)[-1] == "Hero reaches level 2"


# ---- world ----
def test_move_walks_between_rooms():
    h = make_player("Hero")
    assert world.move(h, "e") == "You enter the Mouldy Cellar" and h.pos == (1, 0)
    assert world.move(h, "w") == "You enter the Entrance Hall" and h.pos == (0, 0)


def test_move_refuses_to_leave_the_map():
    h = make_player("Hero")
    assert world.move(h, "n") == "You cannot go that way" and h.pos == (0, 0)


def test_spawn_monster_builds_the_rooms_monster():
    m = world.spawn_monster((1, 1))
    assert isinstance(m, Monster) and m.name == "skeleton" and m.hp == data.MONSTERS["skeleton"]["hp"]
    assert world.spawn_monster((0, 0)) is None and world.spawn_monster((9, 9)) is None


# ---- inventory ----
def test_use_item_heals_without_overhealing_and_consumes_it():
    h = hero(hp=15)
    h.bag = {"potion": 2}
    assert inventory.use_item(h, "potion") == "You use the potion" and h.hp == 20 and h.bag == {"potion": 1}
    inventory.use_item(h, "potion")
    assert h.bag == {}


def test_use_item_weapon_raises_power_and_missing_item_is_refused():
    h = hero()
    assert inventory.use_item(h, "dagger") == "You have no dagger" and h.power == 5
    h.bag = {"dagger": 1}
    inventory.use_item(h, "dagger")
    assert h.power == 7 and h.bag == {}


# ---- state ----
def test_save_state_writes_json_with_the_current_version(tmp_path):
    s = state.new_game("Ann")
    s.player.pos = (1, 0)
    s.log.append("hello")
    p = tmp_path / "save.json"
    state.save_state(s, str(p))
    d = json.loads(p.read_text())
    assert d["version"] == data.SAVE_VERSION and d["player"]["name"] == "Ann" and d["player"]["pos"] == [1, 0] and d["monster"] is None and d["log"] == ["hello"]


def test_load_state_round_trips_including_tuples_and_monsters(tmp_path):
    s = state.new_game("Ann")
    s.player.pos, s.player.bag, s.monster = (1, 0), {"potion": 2}, make_monster("goblin")
    p = str(tmp_path / "save.json")
    state.save_state(s, p)
    back = state.load_state(p)
    assert back == s and isinstance(back.player.pos, tuple)


def test_load_state_rejects_other_versions(tmp_path):
    p = tmp_path / "old.json"
    p.write_text(json.dumps({"version": 1, "player": {}, "monster": None, "log": []}))
    try:
        state.load_state(str(p))
    except ValueError:
        return
    raise AssertionError("expected ValueError")


# ---- ui ----
async def stats_and_log(app):
    return str(app.query_one("#stats").render()), str(app.query_one("#log").render())


async def test_ui_refresh_stats_shows_hero_bag_and_foe():
    app = CryptApp("Zed")
    async with app.run_test():
        app.state.player.bag = {"potion": 2}
        app.state.monster = make_monster("goblin")
        app.refresh_stats()
        stats, _ = await stats_and_log(app)
        assert "Zed" in stats and "L1" in stats and "HP 20/20" in stats and "potion x2" in stats and "goblin 12/12" in stats


async def test_ui_action_go_moves_and_spawns_and_blocks():
    app = CryptApp()
    async with app.run_test() as pilot:
        await pilot.press("e")
        assert app.state.player.pos == (1, 0) and app.state.monster.name == "goblin"
        await pilot.press("w")  # blocked by the goblin
        assert app.state.player.pos == (1, 0)
        assert "blocks your way" in (await stats_and_log(app))[1]


async def test_ui_action_fight_plays_a_round_and_clears_a_dead_monster():
    app = CryptApp()
    async with app.run_test() as pilot:
        await pilot.press("f")
        assert "Nothing to fight" in (await stats_and_log(app))[1]
        await pilot.press("e")
        app.state.monster.hp = 1
        await pilot.press("f")
        assert app.state.monster is None and "goblin dies" in (await stats_and_log(app))[1] and app.state.player.xp == 10


async def test_ui_action_fight_reports_the_hero_dying():
    app = CryptApp()
    async with app.run_test() as pilot:
        await pilot.press("e")
        app.state.player.hp = 1
        await pilot.press("f")
        assert "You died" in (await stats_and_log(app))[1]


async def test_ui_a_whole_playthrough():
    app = CryptApp()
    async with app.run_test() as pilot:
        await pilot.press("e")
        for _ in range(10):
            if app.state.monster:
                await pilot.press("f")
        assert app.state.monster is None and app.state.player.xp > 0
