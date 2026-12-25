import socket
import threading
from modules.worldgen import make_world
from server import GameServer

PORT = 5555
SEED = 42

world = make_world(SEED)
game = GameServer(world)

# 3/3 anahtar hazır (portal açma senkronizasyonunu da görmek için)
game.shared_ancient_keys = 3
game.shared_portal_unlocked = False

# Bağlanan herkesi doğrudan boss portalının yanına spawnla
def _boss_spawn(player_id):
    idx = world.boss_island_index
    game.spawn_islands[player_id] = idx
    return idx, tuple(world.boss_return)

game.allocate_spawn = _boss_spawn
game.start_simulation()

print(f"[DEV BOSS SERVER] 127.0.0.1:{PORT} | Seed={SEED} | Spawn={world.boss_return}")
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", PORT))
    s.listen(8)
    s.settimeout(0.5)
    pid = 0
    try:
        while True:
            try:
                conn, addr = s.accept()
            except socket.timeout:
                continue
            threading.Thread(
                target=game.handle_client, args=(conn, addr, pid), daemon=True
            ).start()
            pid += 1
    except KeyboardInterrupt:
        pass
    finally:
        game.stop_simulation()
