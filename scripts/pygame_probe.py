"""Run a Pygame file headless for ~150 frames with the accelerate key held (then steer right), and report what happened.
usage: python scripts/pygame_probe.py GAME.py OUT_PREFIX   -> writes OUT_PREFIX.json and OUT_PREFIX.png (the last frame)"""
import hashlib, json, os, runpy, sys, traceback
os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ["SDL_AUDIODRIVER"] = "dummy"
import pygame

game, out = sys.argv[1], sys.argv[2]
state = {"frames": 0, "hashes": []}
HOLD = lambda f: {pygame.K_UP, pygame.K_w} | ({pygame.K_RIGHT, pygame.K_d} if f > 60 else set())


class Keys:
    def __getitem__(self, k):
        return k in HOLD(state["frames"])


def tick(real):
    def f(*a, **k):
        r = real(*a, **k)
        state["frames"] += 1
        surf = pygame.display.get_surface()
        if surf and state["frames"] in (10, 100, 150):
            state["hashes"].append(hashlib.md5(pygame.image.tostring(surf, "RGB")).hexdigest())
        if surf and state["frames"] == 150:
            pygame.image.save(surf, out + ".png")
            raise SystemExit(0)
        return r
    return f


pygame.key.get_pressed = lambda: Keys()
pygame.display.flip = tick(pygame.display.flip)
pygame.display.update = tick(pygame.display.update)
result = {"status": "ok", "error": ""}
sys.argv = [game]
try:
    runpy.run_path(game, run_name="__main__")
    result["status"] = "exited_early" if state["frames"] < 150 else "ok"
except SystemExit:
    result["status"] = "ok" if state["frames"] >= 150 else "exited_early"
except BaseException as e:
    result = {"status": "crash", "error": "".join(traceback.format_exception_only(type(e), e)).strip()[:300]}
result |= {"frames": state["frames"], "animated": len(set(state["hashes"])) > 1}
json.dump(result, open(out + ".json", "w"))
