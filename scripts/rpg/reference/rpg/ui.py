from textual.app import App, ComposeResult
from textual.widgets import Footer, Static

from .combat import fight_round, is_dead
from .inventory import describe_inventory, use_item
from .state import new_game
from .world import move, spawn_monster


class CryptApp(App):
    BINDINGS = [("n", "go('n')", "North"), ("s", "go('s')", "South"), ("e", "go('e')", "East"), ("w", "go('w')", "West"),
                ("f", "fight", "Fight"), ("u", "use", "Use potion"), ("q", "quit", "Quit")]

    def __init__(self, name="Hero"):
        super().__init__()
        self.state = new_game(name)

    def compose(self) -> ComposeResult:
        yield Static(id="stats")
        yield Static(id="log")
        yield Footer()

    def on_mount(self) -> None:
        self.say("You stand in the Entrance Hall.")

    def say(self, text: str) -> None:
        self.state.log.append(text)
        self.query_one("#log", Static).update("\n".join(self.state.log[-8:]))
        self.refresh_stats()

    def refresh_stats(self) -> None:
        """Show the hero's status line."""
        p = self.state.player
        foe = f"  vs {self.state.monster.name} {self.state.monster.hp}/{self.state.monster.max_hp}" if self.state.monster else ""
        self.query_one("#stats", Static).update(f"{p.name} L{p.level} HP {p.hp}/{p.max_hp} XP {p.xp} at {p.pos}  bag: {describe_inventory(p)}{foe}")

    def action_go(self, key: str) -> None:
        """Walk, unless a monster blocks the way."""
        if self.state.monster:
            return self.say(f"The {self.state.monster.name} blocks your way")
        self.say(move(self.state.player, key))
        self.state.monster = spawn_monster(self.state.player.pos)

    def action_fight(self) -> None:
        """Fight the monster in the room."""
        s = self.state
        if not s.monster:
            return self.say("Nothing to fight")
        for line in fight_round(s.player, s.monster):
            self.say(line)
        if is_dead(s.monster):
            s.monster = None
        if is_dead(s.player):
            self.say("You died")

    def action_use(self) -> None:
        self.say(use_item(self.state.player, "potion"))
        self.refresh_stats()
