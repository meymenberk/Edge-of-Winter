"""Player relay plus authoritative resource cooldowns, using the shared world seed.

Legacy clients retain the original player-dictionary response. Updated clients
negotiate protocol 2 and receive sparse depleted-resource snapshots and harvest
acknowledgements. The server owns respawn deadlines, including during client pause.
"""
import argparse
import errno
import json
import math
import random
import socket
import sys
import threading
import time
from types import SimpleNamespace

from modules.worldgen import WORLD_VERSION, SpawnPool, can_stand, make_world, stable_random
from modules.economy import inflation_multiplier
from modules.settings import stable_seed
from modules.gameplay_systems import AnimalSystem, EnemyAISystem, NavalEncounterSystem, QuestSystem
from modules.treant_boss import (BOSS_DAMAGED, ENCOUNTER_COMPLETED, PLAYER_HIT,
                                 BossPlayerState, EncounterResult, PlayerAttack,
                                 TreantBossEncounter, TreantConfig)

HOST = '127.0.0.1'
PORT = 5555
WORLD_SEED = 42
TICK_RATE = 30.0

ZONE_OVERWORLD = 'overworld'
ZONE_BOSS_ARENA = 'boss_arena'

ARROW_LAUNCH_TTL = 1.5
ARROW_LAUNCH_CAP = 64
ARROW_OVERWORLD_SYNC_RADIUS = 32.0

STATE_STOPPED = 'stopped'
STATE_STARTING = 'starting'
STATE_RUNNING = 'running'
STATE_ERROR = 'error'


class _ServerStopped(Exception):
    """Internal sentinel raised to abort world generation on stop()."""


def get_local_lan_ip():
    """Return this machine's best-effort LAN IPv4 address (never raises)."""
    for target in (('192.0.2.1', 80), ('8.8.8.8', 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.settimeout(0.2)
                probe.connect(target)
                ip = probe.getsockname()[0]
                if ip and not ip.startswith('127.'):
                    return ip
        except OSError:
            continue
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and not ip.startswith('169.254.'):
                return ip
    except OSError:
        pass
    return '127.0.0.1'


class ResourceAuthority:
    def __init__(self, world, clock=time.monotonic):
        self.nodes = {node.id: node for node in world.nodes}
        self.depleted = {}
        self.clock = clock
        self.seed = world.seed

    def harvest(self, uid, player):
        node = self.nodes.get(uid)
        now = self.clock()
        if (node is None or self.depleted.get(uid, 0) > now or player.get('sailing', False)
                or not player.get('in_game', False)
                or player.get('boss_active', False)
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or math.hypot(player['x'] - node.x, player['y'] - node.y) >= 1.65):
            return False
        self.depleted[uid] = now + 30 + stable_random(int(node.x * 100), int(node.y * 100), 83) * 10
        return True

    def snapshot(self):
        now = self.clock()
        self.depleted = {uid: deadline for uid, deadline in self.depleted.items() if deadline > now}
        return {uid: round(deadline - now, 3) for uid, deadline in self.depleted.items()}


class GameServer:
    def __init__(self, world, tick_rate=TICK_RATE):
        self.world = world
        self.resources = ResourceAuthority(world)
        self.players = {}
        self.island_owners = {}
        self.capture_count = 0
        self.winner = None
        self.trades = {}  # trade_id -> dict
        self.next_trade_id = 1
        self.start_time = time.monotonic()
        self.lock = threading.Lock()
        self.spawn_islands = {}
        self.spawn_cursor = 0
        self.spawn_pool = SpawnPool(world)
        self.shared_spawn_island = None
        self.shared_spawn_pos = None
        self._init_shared_spawn()
        self.animal_system = AnimalSystem(world)
        self.quest_system = QuestSystem(world)
        self.enemy_ai = EnemyAISystem()
        self.naval_system = NavalEncounterSystem(
            world, world.seed, lambda x, y: can_stand(world, x, y, True))
        self.world_loot = {}
        self.next_world_loot_id = 1
        self.pickup_events = {}
        self.combat_events = {}
        self._loot_rng = random.Random(world.seed + 44017)
        self._player_swing_hits = {}
        self._player_pvp_swing_hits = {}
        self.last_animal_update = time.monotonic()
        self._last_sim_time = time.monotonic()
        self.tick_rate = max(1.0, float(tick_rate))
        self._sim_stop = threading.Event()
        self._sim_thread = None
        # World-shared Ancient Key / portal progression and single live Platanus instance.
        self.shared_rescued_villages = []
        self.shared_ancient_keys = 0
        self.shared_portal_keys_placed = 0
        self.shared_portal_unlocked = False
        self.shared_boss_defeated = False
        self.shared_boss_encounter = None
        self.shared_boss_last_update = time.monotonic()
        self.shared_boss_completion_deadline = None
        self.arrow_launches = []
        self._next_arrow_seq = 1
        self._entity_attack_handlers = {
            'animal': self._apply_animal_attack,
            'monster': self._apply_monster_attack,
            'ship': self._apply_ship_attack,
        }

    @property
    def is_simulation_running(self):
        thread = self._sim_thread
        return thread is not None and thread.is_alive() and not self._sim_stop.is_set()

    def start_simulation(self):
        with self.lock:
            if self._sim_thread is not None and self._sim_thread.is_alive():
                return False
            self._sim_stop.clear()
            now = time.monotonic()
            self._last_sim_time = now
            self.last_animal_update = now
            thread = threading.Thread(
                target=self._simulation_loop,
                name='edge-world-sim',
                daemon=True,
            )
            self._sim_thread = thread
        thread.start()
        return True

    def stop_simulation(self, timeout=2.0):
        self._sim_stop.set()
        thread = self._sim_thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=max(0.0, float(timeout)))
        self._sim_thread = None

    def _simulation_loop(self):
        interval = 1.0 / self.tick_rate
        last = time.monotonic()
        while not self._sim_stop.is_set():
            now = time.monotonic()
            dt = min(0.1, max(0.0, now - last))
            last = now
            with self.lock:
                self._step_simulation_locked(dt)
            elapsed = time.monotonic() - now
            wait_time = max(0.0, interval - elapsed)
            self._sim_stop.wait(wait_time)

    def step_simulation(self, dt=None):
        """Advance authoritative world simulation by one tick (thread-safe)."""
        with self.lock:
            now = time.monotonic()
            if dt is None:
                dt = min(0.1, max(0.0, now - self._last_sim_time))
            else:
                dt = min(0.1, max(0.0, float(dt)))
            self._last_sim_time = now
            self._step_simulation_locked(dt)

    def _step_simulation_locked(self, dt):
        dt = min(0.1, max(0.0, float(dt)))
        self._last_sim_time = time.monotonic()
        self.update_player_knockbacks(dt)
        self.update_animals(dt)
        self.update_monsters(dt)
        self.update_naval(dt)
        self.update_shared_treant_boss(dt)
        now = time.monotonic()
        if self.arrow_launches:
            self.arrow_launches = [
                a for a in self.arrow_launches
                if now - a.get('created_at', now) < ARROW_LAUNCH_TTL
            ]
        if self.world_loot:
            self.world_loot = {
                uid: drop for uid, drop in self.world_loot.items()
                if now - drop.get('created_at', now) < 90.0
            }
        now_t = time.time()
        if self.trades:
            self.trades = {
                tid: t for tid, t in self.trades.items()
                if now_t - t.get('time', 0) < 180
            }

    def get_inflation(self):
        # Real elapsed time, shared by every client; slow growth is capped at 35%.
        return inflation_multiplier(time.monotonic() - self.start_time)

    def _init_shared_spawn(self):
        if self.shared_spawn_island is not None and self.shared_spawn_pos is not None:
            return
        boss_idx = getattr(self.world, 'boss_island_index', -1)
        occupied = {boss_idx} if (
            boss_idx >= 0 and any(idx != boss_idx for idx, _ in self.spawn_pool.entries)
        ) else set()
        island_idx, spawn = self.spawn_pool.acquire(occupied)
        self.shared_spawn_island = island_idx
        self.shared_spawn_pos = tuple(spawn)

    def _shared_spawn_position(self, player_id):
        self._init_shared_spawn()
        bx, by = self.shared_spawn_pos
        island_idx = self.shared_spawn_island
        rows = len(self.world.owners)
        cols = len(self.world.owners[0]) if rows else 0
        offsets = (
            (0.0, 0.0),
            (0.85, 0.0), (-0.85, 0.0), (0.0, 0.85), (0.0, -0.85),
            (0.7, 0.7), (-0.7, 0.7), (0.7, -0.7), (-0.7, -0.7),
            (1.4, 0.0), (-1.4, 0.0), (0.0, 1.4), (0.0, -1.4),
            (1.2, 1.2), (-1.2, 1.2), (1.2, -1.2), (-1.2, -1.2),
        )
        valid = []
        for ox, oy in offsets:
            cx, cy = bx + ox, by + oy
            tx, ty = int(cx), int(cy)
            if (0 <= ty < rows and 0 <= tx < cols
                    and self.world.owners[ty][tx] == island_idx
                    and can_stand(self.world, cx, cy, False)):
                valid.append((cx, cy))
        if not valid:
            return (bx, by)
        other_positions = [
            (p['x'], p['y']) for pid, p in self.players.items()
            if pid != player_id and p.get('in_game', False)
        ]
        if not other_positions:
            self.spawn_cursor += 1
            return valid[0]
        start = self.spawn_cursor % len(valid)
        ordered = valid[start:] + valid[:start]
        for candidate in ordered:
            if all(math.hypot(candidate[0] - ox, candidate[1] - oy) >= 0.65
                   for ox, oy in other_positions):
                self.spawn_cursor += 1
                return candidate
        self.spawn_cursor += 1
        return max(
            valid,
            key=lambda pt: min(math.hypot(pt[0] - ox, pt[1] - oy) for ox, oy in other_positions),
        )

    def allocate_spawn(self, player_id):
        """Place every joining player on the server's fixed initial starting island."""
        spawn = self._shared_spawn_position(player_id)
        self.spawn_islands[player_id] = self.shared_spawn_island
        return self.shared_spawn_island, spawn

    def allocate_respawn(self, player_id):
        """Respawn a defeated player on a safe island, falling back to the shared start."""
        occupied = set(self.spawn_islands.values())
        boss_idx = getattr(self.world, 'boss_island_index', -1)
        if boss_idx >= 0:
            occupied.add(boss_idx)
        try:
            island_idx, spawn = self.spawn_pool.acquire(occupied)
        except RuntimeError:
            return self.allocate_spawn(player_id)
        self.spawn_islands[player_id] = island_idx
        return island_idx, spawn

    def _active_overworld_players(self):
        return [
            SimpleNamespace(x=p['x'], y=p['y'])
            for p in self.players.values()
            if (p.get('in_game', False) and p.get('spawn_confirmed') and not p.get('sailing')
                and p.get('zone', ZONE_OVERWORLD) == ZONE_OVERWORLD
                and not p.get('boss_active') and p.get('health', 0) > 0)
        ]

    def update_animals(self, dt=None):
        now = time.monotonic()
        if dt is None:
            dt = min(.1, max(0.0, now - self.last_animal_update))
        else:
            dt = min(.1, max(0.0, float(dt)))
        self.last_animal_update = now
        for animal in self.animal_system.animals:
            animal.hit_flash = max(0.0, animal.hit_flash - dt)
        self.animal_system.update(dt, self._active_overworld_players(),
                                  lambda x, y: can_stand(self.world, x, y, False))

    def _push_combat_event(self, player_id, **event):
        events = self.combat_events.setdefault(player_id, [])
        if len(events) < 32:
            events.append(event)

    def apply_combat_action(self, player_id, request):
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or player.get('sailing') or player.get('health', 0) <= 0):
            return False
        action = request.get('action')
        now = time.monotonic()
        if action == 'unlock_dash':
            if any(owner == player_id for owner in self.island_owners.values()):
                player['dash_unlocked'] = True
                return True
            return False
        if action == 'dodge':
            if not player.get('dash_unlocked', False):
                return False
            elapsed = now - player.get('last_dodge_at', -100.0)
            had_refund = bool(player.get('perfect_dodge_used', False))
            min_interval = 0.25 if had_refund else 0.70
            if elapsed < min_interval:
                return False
            try:
                claimed_power = max(0.25, min(1.0, float(request.get('power', 1.0))))
            except (TypeError, ValueError):
                claimed_power = 1.0
            refund_bonus = 0.5 if had_refund else 0.0
            max_trusted_power = min(1.0, elapsed / 3.0 + refund_bonus)
            effective_power = max(0.25, min(claimed_power, max_trusted_power))
            iframe_dur = 0.22 * (0.40 + 0.60 * effective_power)
            player['last_dodge_at'] = now
            # Scaled i-frames + 0.08s network latency grace; prevents partial-dash i-frame spam.
            player['dodge_invuln_until'] = now + iframe_dur + 0.08
            player['perfect_dodge_used'] = False
            return True
        if action == 'parry':
            if now < player.get('parry_cooldown_until', 0.0):
                return False
            # 0.25s active window + 0.06s network latency grace; 0.85s cooldown.
            player['parry_active_until'] = now + 0.31
            player['parry_cooldown_until'] = now + 0.85
            player['parry_active'] = True
            return True
        return False

    def _check_player_defense(self, player_id, player, now, *, allow_parry=True,
                              attack_source='monster', attacker_entity=None):
        """Resolve authoritative parry or dodge i-frames against an incoming hit."""
        if allow_parry and now < player.get('parry_active_until', 0.0):
            player['parry_active_until'] = 0.0
            player['parry_active'] = False
            player['riposte_until'] = now + 2.5
            player['riposte_active'] = True
            player['invulnerable_until'] = max(player.get('invulnerable_until', 0.0), now + 0.25)
            stunned = False
            ex, ey = player.get('x', 0.0), player.get('y', 0.0)
            target_id = None
            if attacker_entity is not None and hasattr(attacker_entity, 'stun_timer'):
                attacker_entity.stun_timer = 1.2
                if hasattr(attacker_entity, 'aggro_timer'):
                    attacker_entity.aggro_timer = max(attacker_entity.aggro_timer, 7.5)
                attacker_entity.attack_timer = 0.0
                attacker_entity.state = 'stunned'
                dx = attacker_entity.x - player['x']
                dy = attacker_entity.y - player['y']
                dist = max(0.001, math.hypot(dx, dy))
                attacker_entity.vx = dx / dist * 3.8
                attacker_entity.vy = dy / dist * 3.8
                stunned = True
                ex, ey = attacker_entity.x, attacker_entity.y
                target_id = attacker_entity.id
            self._push_combat_event(
                player_id, type='parry', source=attack_source,
                target_id=target_id, stunned=stunned,
                x=round(ex, 3), y=round(ey, 3),
            )
            return 'parry'
        if now < player.get('dodge_invuln_until', 0.0):
            if not player.get('perfect_dodge_used', False):
                player['perfect_dodge_used'] = True
                self._push_combat_event(
                    player_id, type='perfect_dodge', source=attack_source,
                    x=round(player.get('x', 0.0), 3), y=round(player.get('y', 0.0), 3),
                )
            return 'dodge'
        return None

    def _on_monster_defeated(self, monster):
        self.quest_system.monster_defeated(monster)
        self._spawn_monster_loot(monster)

    def _broadcast_overworld_combat_event(self, x, y, **event):
        for pid, p in self.players.items():
            if (p.get('in_game', False) and p.get('zone', ZONE_OVERWORLD) == ZONE_OVERWORLD
                    and math.hypot(p.get('x', 0.0) - x, p.get('y', 0.0) - y) <= 16.0):
                self._push_combat_event(pid, **event)

    def update_player_knockbacks(self, dt):
        """Step authoritative overworld knockback velocity while awaiting victim ack."""
        dt = min(0.05, max(0.0, float(dt)))
        if dt <= 0.0:
            return
        now = time.monotonic()
        for player in self.players.values():
            if (not player.get('in_game', False)
                    or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                    or player.get('sailing')):
                player['kb_vx'] = 0.0
                player['kb_vy'] = 0.0
                continue
            kvx = float(player.get('kb_vx', 0.0))
            kvy = float(player.get('kb_vy', 0.0))
            if (abs(kvx) + abs(kvy)) <= 0.05:
                player['kb_vx'] = 0.0
                player['kb_vy'] = 0.0
                continue
            # Once the client has acknowledged the knockback revision, the client
            # drives the remainder of the knockback slide locally (avoiding double movement).
            if player.get('knockback_acked', 0) >= player.get('knockback_revision', 0):
                player['kb_vx'] = 0.0
                player['kb_vy'] = 0.0
                continue
            speed = math.hypot(kvx, kvy)
            steps = max(1, min(10, int(math.ceil(speed * dt / 0.10))))
            sub_dt = dt / steps
            for _ in range(steps):
                nx = player['x'] + kvx * sub_dt
                ny = player['y'] + kvy * sub_dt
                if can_stand(self.world, nx, player['y'], False):
                    player['x'] = nx
                else:
                    kvx = 0.0
                if can_stand(self.world, player['x'], ny, False):
                    player['y'] = ny
                else:
                    kvy = 0.0
                decay = math.exp(-6.5 * sub_dt)
                kvx *= decay
                kvy *= decay
            if (abs(kvx) + abs(kvy)) <= 0.05 or now >= player.get('knockback_lock_until', 0.0):
                kvx = kvy = 0.0
            player['kb_vx'] = kvx
            player['kb_vy'] = kvy

    def _apply_player_knockback(self, player, dx, dy, initial_push, kb_speed, now=None):
        """Apply authoritative overworld knockback and lock stale pre-hit positions until ack."""
        if player.get('sailing') or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD:
            return
        now = time.monotonic() if now is None else now
        dist = math.hypot(dx, dy)
        if dist <= 1e-4:
            return
        nx, ny = dx / dist, dy / dist
        if initial_push > 0.0:
            steps = max(1, min(8, int(math.ceil(initial_push / 0.10))))
            step_x = nx * (initial_push / steps)
            step_y = ny * (initial_push / steps)
            for _ in range(steps):
                tx, ty = player['x'] + step_x, player['y'] + step_y
                if can_stand(self.world, tx, player['y'], False):
                    player['x'] = tx
                if can_stand(self.world, player['x'], ty, False):
                    player['y'] = ty
        player['kb_vx'] = nx * float(kb_speed)
        player['kb_vy'] = ny * float(kb_speed)
        player['knockback_revision'] = player.get('knockback_revision', 0) + 1
        player['knockback_lock_until'] = now + 0.45

    def update_monsters(self, dt):
        can_walk = lambda x, y: can_stand(self.world, x, y, False)
        physics_events = self.enemy_ai.step_physics(
            self.quest_system.monsters, dt, can_walk, on_defeat=self._on_monster_defeated
        )
        for ev in physics_events:
            monster = ev['monster']
            attacker_id = ev.get('attacker')
            damage = int(ev.get('damage', 1))
            if attacker_id in self.players:
                attacker = self.players[attacker_id]
                attacker['combat_xp'] = attacker.get('combat_xp', 0) + damage
                attacker['combat_revision'] = attacker.get('combat_revision', 0) + 1
            self._broadcast_overworld_combat_event(
                monster.x, monster.y,
                type=ev['type'], damage=damage,
                defeated=bool(ev.get('defeated', False)),
                x=round(monster.x, 3), y=round(monster.y, 3),
            )
        hits = self.enemy_ai.update_multiplayer(
            dt, self.players, self.quest_system.monsters, self.world.owners, can_walk
        )
        now = time.monotonic()
        for enemy, target_pid in hits:
            player = self.players.get(target_pid)
            if (player is None or not player.get('in_game', False)
                    or not player.get('spawn_confirmed')
                    or player.get('sailing') or player.get('boss_active')
                    or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                    or player.get('health', 0) <= 0
                    or now < player.get('invulnerable_until', 0.0)):
                continue
            defense = self._check_player_defense(
                target_pid, player, now, allow_parry=True,
                attack_source='monster', attacker_entity=enemy,
            )
            if defense is not None:
                continue
            damage = max(1, int(enemy.damage))
            player['health'] = max(0, player.get('health', 8) - damage)
            player['invulnerable_until'] = now + 0.62
            player['last_damage_source'] = {
                'type': 'monster', 'kind': enemy.kind, 'damage': damage,
            }
            player['combat_revision'] = player.get('combat_revision', 0) + 1
            player['damage_revision'] = player.get('damage_revision', 0) + 1
            dx, dy = player['x'] - enemy.x, player['y'] - enemy.y
            if player['health'] <= 0:
                self.respawn_combat_player(target_pid, player)
            else:
                self._apply_player_knockback(player, dx, dy, initial_push=0.18, kb_speed=5.2, now=now)

    def update_naval(self, dt):
        is_water = lambda x, y: can_stand(self.world, x, y, True)
        events = self.naval_system.update_multiplayer(dt, self.players, is_water)
        now = time.monotonic()
        for pid, hit_count in events['cannon_hits'].items():
            player = self.players.get(pid)
            if (player is None or not player.get('in_game', False)
                    or not player.get('spawn_confirmed')
                    or not player.get('sailing') or player.get('boss_active')
                    or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                    or player.get('health', 0) <= 0
                    or now < player.get('invulnerable_until', 0.0)):
                continue
            damage = min(4, max(1, int(hit_count)) * 2)
            player['health'] = max(0, player.get('health', 8) - damage)
            player['invulnerable_until'] = now + 0.75
            player['last_damage_source'] = {'type': 'cannonball', 'damage': damage}
            player['combat_revision'] = player.get('combat_revision', 0) + 1
            player['damage_revision'] = player.get('damage_revision', 0) + 1
            if player['health'] <= 0:
                self.respawn_combat_player(pid, player)
        for pid in events['ram_hits']:
            player = self.players.get(pid)
            if (player is None or not player.get('in_game', False)
                    or not player.get('spawn_confirmed')
                    or not player.get('sailing') or player.get('boss_active')
                    or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                    or player.get('health', 0) <= 0
                    or now < player.get('invulnerable_until', 0.0)):
                continue
            damage = 1
            player['health'] = max(0, player.get('health', 8) - damage)
            player['invulnerable_until'] = now + 0.70
            player['last_damage_source'] = {'type': 'pirate_ram', 'damage': damage}
            player['combat_revision'] = player.get('combat_revision', 0) + 1
            player['damage_revision'] = player.get('damage_revision', 0) + 1
            if player['health'] <= 0:
                self.respawn_combat_player(pid, player)

    def animal_snapshot(self):
        return [dict(id=a.id, island_index=a.island_index, kind=a.kind,
                     x=round(a.x, 3), y=round(a.y, 3), health=a.health,
                     max_health=a.max_health, alive=a.alive, facing=a.facing,
                     walk_phase=round(a.walk_phase, 2))
                for a in self.animal_system.animals]

    def monster_snapshot(self):
        return [dict(id=m.id, island_index=m.island_index, kind=m.kind,
                     x=round(m.x, 3), y=round(m.y, 3),
                     vx=round(m.vx, 2), vy=round(m.vy, 2),
                     health=m.health, max_health=m.max_health,
                     alive=m.alive, state=m.state,
                     attack_timer=round(m.attack_timer, 3),
                     attack_windup=round(m.attack_windup, 3),
                     stun_timer=round(getattr(m, 'stun_timer', 0.0), 3),
                     facing=m.facing, walk_phase=round(m.walk_phase, 2))
                for m in self.quest_system.monsters]

    def island_threats_snapshot(self):
        threats = {}
        for quest in self.quest_system.quests.values():
            idx = quest.island_index
            island_monsters = [m for m in self.quest_system.monsters if m.island_index == idx]
            alive = sum(1 for m in island_monsters if m.alive)
            total = len(island_monsters) if island_monsters else quest.required
            cleared = alive == 0
            defeated = quest.required if cleared else min(quest.required, max(0, total - alive))
            threats[str(idx)] = {
                'defeated': defeated,
                'required': quest.required,
                'cleared': cleared,
            }
        return threats

    def is_island_threat_cleared(self, island_index):
        quest = next((q for q in self.quest_system.quests.values()
                      if q.island_index == island_index), None)
        if quest is None:
            return True
        return not any(m.alive and m.island_index == island_index
                       for m in self.quest_system.monsters)

    def naval_snapshot(self):
        return {
            'ships': [
                dict(id=s.id, kind=s.kind, x=round(s.x, 3), y=round(s.y, 3),
                     angle=round(s.angle, 3), health=s.health, max_health=s.max_health,
                     alive=s.alive, aggro_timer=round(s.aggro_timer, 2))
                for s in self.naval_system.ships
            ],
            'cannonballs': [
                dict(x=round(b['x'], 3), y=round(b['y'], 3),
                     vx=round(b['vx'], 2), vy=round(b['vy'], 2),
                     life=round(b['life'], 2), owner=b.get('owner'))
                for b in self.naval_system.cannonballs
            ],
        }

    def loot_snapshot(self):
        return [
            dict(id=drop['id'], x=drop['x'], y=drop['y'],
                 item=drop['item'], count=drop['count'])
            for drop in self.world_loot.values()
        ]

    def _spawn_world_loot(self, prefix, x, y, item, count):
        drop_id = f"{prefix}:{self.next_world_loot_id}"
        self.next_world_loot_id += 1
        self.world_loot[drop_id] = dict(
            id=drop_id, x=round(x, 3), y=round(y, 3),
            item=item, count=int(count), created_at=time.monotonic(),
        )
        return drop_id

    def _spawn_monster_loot(self, monster):
        tables = {
            'wolf': (('Çiğ Et', 1, .55), ('Tahil', 1, .18)),
            'boar': (('Çiğ Et', 2, .72), ('Tas', 1, .12)),
            'pirate': (('Balik', 2, .50), ('Odun', 2, .42), ('Tas', 1, .24)),
            'bandit': (('Odun', 2, .52), ('Tahil', 2, .35), ('Tas', 1, .22)),
            'thief': (('Tahil', 2, .48), ('Balik', 1, .30), ('Tas', 1, .18)),
        }
        made = 0
        for item, count, chance in tables.get(monster.kind, (('Odun', 1, .4),)):
            if self._loot_rng.random() < chance and made < 2:
                self._spawn_world_loot('monster-loot', monster.x + made * .18, monster.y, item, count)
                made += 1
        if made == 0 and self._loot_rng.random() < .35:
            self._spawn_world_loot('monster-loot', monster.x, monster.y, 'Odun', 1)

    def _consume_entity_attack_cooldown(self, player_id, player, cooldown, attack_id, target_id, kind=None):
        now = time.monotonic()
        if attack_id is not None:
            attack_id = str(attack_id)[:80]
            if attack_id == player.get('last_entity_attack_id'):
                hits = self._player_swing_hits.setdefault(player_id, set())
                if target_id in hits or len(hits) >= 12:
                    return False
                hits.add(target_id)
                return True
        if kind == 'kick':
            cd_key = 'last_kick_at'
        elif kind == 'bow':
            cd_key = 'last_bow_at'
        else:
            cd_key = 'last_entity_attack_at'
        if now - player.get(cd_key, -100.0) < cooldown:
            return False
        player[cd_key] = now
        player['last_entity_attack_id'] = attack_id
        self._player_swing_hits[player_id] = {target_id} if attack_id is not None else set()
        return True

    def _resolve_entity_target_type(self, target_id, explicit_type):
        if explicit_type in self._entity_attack_handlers:
            return explicit_type
        if any(a.id == target_id for a in self.animal_system.animals):
            return 'animal'
        if any(m.id == target_id for m in self.quest_system.monsters):
            return 'monster'
        if any(s.id == target_id for s in self.naval_system.ships):
            return 'ship'
        return None

    def apply_entity_attack(self, player_id, request):
        """Extensible entity combat entrypoint supporting animals, monsters, and ships."""
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or player.get('boss_active')
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or not player.get('spawn_confirmed') or player.get('health', 0) <= 0):
            return False
        target_id = str(request.get('target_id', ''))
        kind = request.get('kind')
        if kind not in ('normal', 'crouch', 'dash', 'kick', 'charged', 'bow'):
            return False
        target_type = self._resolve_entity_target_type(target_id, request.get('target_type'))
        handler = self._entity_attack_handlers.get(target_type)
        if handler is None:
            return False
        try:
            weapon_level = max(1, min(4, int(request.get('weapon_level', 1))))
        except (TypeError, ValueError):
            weapon_level = 1
        try:
            combo_step = max(1, min(3, int(request.get('combo_step', 1))))
        except (TypeError, ValueError):
            combo_step = 1
        try:
            power = max(0.1, min(1.0, float(request.get('power', 1.0))))
        except (TypeError, ValueError):
            power = 1.0
        attack_id = request.get('attack_id')
        return handler(player_id, player, target_id, kind, weapon_level, combo_step, power, attack_id, request)

    def _apply_animal_attack(self, player_id, player, target_id, kind, weapon_level, combo_step, power, attack_id, request):
        rules = {'normal': (1.85, 1, .18), 'crouch': (2.15, 2, .34),
                 'dash': (3.25, 3, .42), 'kick': (1.75, 1, .60),
                 'charged': (2.55, 4, .44), 'bow': (18.0, 2, .32)}
        target = next((a for a in self.animal_system.animals if a.id == target_id), None)
        if target is None or not target.alive or player.get('sailing'):
            return False
        reach, damage, cooldown = rules[kind]
        if kind != 'kick':
            damage += weapon_level - 1
        if kind == 'bow':
            reach *= 1.0 + .15 * (weapon_level - 1)
            cooldown /= 1.0 + .12 * (weapon_level - 1)
        elif kind != 'kick':
            reach *= 1.0 + .06 * (weapon_level - 1)
            cooldown /= 1.0 + .08 * (weapon_level - 1)
        dx, dy = target.x - player['x'], target.y - player['y']
        distance = math.hypot(dx, dy)
        if distance > reach:
            return False
        if kind not in ('bow', 'charged'):
            fx, fy = {'up': (0, -1), 'down': (0, 1), 'left': (-1, 0),
                      'right': (1, 0)}.get(player.get('facing'), (0, 1))
            if distance > .001 and (dx / distance) * fx + (dy / distance) * fy < -.12:
                return False
        if not self._consume_entity_attack_cooldown(player_id, player, cooldown, attack_id, target_id, kind=kind):
            return False
        now = time.monotonic()
        riposte = (kind not in ('bow', 'kick') and now < player.get('riposte_until', 0.0))
        if riposte:
            damage *= 2
            player['riposte_until'] = 0.0
            player['riposte_active'] = False
        target.health = max(0, target.health - damage)
        player['combat_xp'] = player.get('combat_xp', 0) + 1
        player['combat_revision'] = player.get('combat_revision', 0) + 1
        self._push_combat_event(
            player_id, type='hit_dealt', damage=damage,
            crit=bool(riposte or kind in ('dash', 'charged') or combo_step == 3),
            riposte=riposte, defeated=(target.health <= 0),
            x=round(target.x, 3), y=round(target.y, 3),
        )
        if distance > .001:
            force = .95 if kind == 'kick' else (.78 if kind == 'charged' else (.58 if kind == 'dash' else .38))
            nx, ny = target.x + dx / distance * force, target.y + dy / distance * force
            if self.animal_system.suitable_step(
                    target, nx, target.y, lambda x, y: can_stand(self.world, x, y, False)):
                target.x = nx
            if self.animal_system.suitable_step(
                    target, target.x, ny, lambda x, y: can_stand(self.world, x, y, False)):
                target.y = ny
        self.animal_system.flee(target, player['x'], player['y'])
        if target.health <= 0:
            target.alive = False
            target.death_handled = True
            base = 2 if target.kind == 'cow' else 1
            extra_range = 3 if target.kind == 'cow' else 2
            extra = int(stable_random(int(target.x * 100), int(target.y * 100), self.world.seed + 919)
                        * extra_range)
            self._spawn_world_loot('animal-loot', target.x, target.y, 'Çiğ Et', base + extra)
        return True

    def _apply_monster_attack(self, player_id, player, target_id, kind, weapon_level, combo_step, power, attack_id, request):
        target = next((m for m in self.quest_system.monsters if m.id == target_id), None)
        if target is None or not target.alive or player.get('sailing'):
            return False
        if kind == 'normal':
            base_damage = (1, 1, 3)[combo_step - 1]
            reach, cooldown = 1.95, .16
        elif kind == 'crouch':
            base_damage, reach, cooldown = 2, 2.20, .32
        elif kind == 'dash':
            base_damage, reach, cooldown = 3, 3.30, .40
        elif kind == 'kick':
            base_damage, reach, cooldown = 1, 2.25, .55
        elif kind == 'charged':
            base_damage, reach, cooldown = 4, 2.55, .44
        else:  # bow
            base_damage, reach, cooldown = 2, 20.0, .32

        damage = base_damage if kind == 'kick' else (base_damage + (weapon_level - 1))
        if kind == 'dash':
            damage = max(1, round(damage * power))
        if kind == 'bow':
            reach *= 1.0 + .15 * (weapon_level - 1)
            cooldown /= 1.0 + .12 * (weapon_level - 1)
        elif kind != 'kick':
            reach *= 1.0 + .08 * (weapon_level - 1)
            cooldown /= 1.0 + .08 * (weapon_level - 1)

        dx, dy = target.x - player['x'], target.y - player['y']
        distance = math.hypot(dx, dy)
        if distance > reach:
            return False
        fx, fy = {'up': (0, -1), 'down': (0, 1), 'left': (-1, 0),
                  'right': (1, 0)}.get(player.get('facing'), (0, 1))
        if kind not in ('bow', 'charged'):
            min_dot = -.45 if kind == 'kick' else -.25
            if distance > .35 and (dx / distance) * fx + (dy / distance) * fy < min_dot:
                return False
        if not self._consume_entity_attack_cooldown(player_id, player, cooldown, attack_id, target_id, kind=kind):
            return False

        now = time.monotonic()
        riposte = (kind not in ('bow', 'kick') and now < player.get('riposte_until', 0.0))
        if riposte:
            damage *= 2
            player['riposte_until'] = 0.0
            player['riposte_active'] = False
        target.health = max(0, target.health - damage)
        target.hit_flash = 0.16
        if hasattr(target, 'aggro_timer'):
            target.aggro_timer = max(target.aggro_timer, 7.5)
        defeated = target.health <= 0
        player['combat_xp'] = player.get('combat_xp', 0) + max(1, damage)
        player['combat_revision'] = player.get('combat_revision', 0) + 1
        self._push_combat_event(
            player_id, type='hit_dealt', damage=damage,
            crit=bool(riposte or kind in ('dash', 'charged') or combo_step == 3 or (defeated and kind != 'kick')),
            riposte=riposte, kick=(kind == 'kick'), defeated=defeated,
            x=round(target.x, 3), y=round(target.y, 3),
        )
        if kind == 'kick':
            kx, ky = fx, fy
            if distance > 0.05:
                bx, by = fx * 0.65 + (dx / distance) * 0.35, fy * 0.65 + (dy / distance) * 0.35
                blen = max(0.001, math.hypot(bx, by))
                kx, ky = bx / blen, by / blen
            target.vx, target.vy = kx * 12.8, ky * 12.8
            target.attack_timer = 0.0
            target.stun_timer = max(getattr(target, 'stun_timer', 0.0), 0.75)
            target.state = 'stunned'
            target.launched_timer = 0.42
            target.launched_by = player_id
            target.bowled_ids.clear()
        elif kind == 'charged' and distance > .001:
            target.vx = dx / distance * 8.2
            target.vy = dy / distance * 8.2
        elif kind != 'bow' and distance > .001:
            kb = 6.5 if (kind == 'dash' or combo_step == 3) else 4.5
            target.vx = dx / distance * kb
            target.vy = dy / distance * kb
        if target.health <= 0:
            target.alive = False
            if not target.death_handled:
                target.death_handled = True
                self._on_monster_defeated(target)
        return True

    def _apply_ship_attack(self, player_id, player, target_id, kind, weapon_level, combo_step, power, attack_id, request):
        target = next((s for s in self.naval_system.ships if s.id == target_id), None)
        if (target is None or not target.alive or target.kind != 'pirate'
                or kind != 'bow' or not player.get('sailing')):
            return False
        reach = 20.0 * (1.0 + .15 * (weapon_level - 1))
        cooldown = .32 / (1.0 + .12 * (weapon_level - 1))
        damage = 2 + (weapon_level - 1)
        if math.hypot(target.x - player['x'], target.y - player['y']) > reach:
            return False
        if not self._consume_entity_attack_cooldown(player_id, player, cooldown, attack_id, target_id, kind=kind):
            return False
        target.health = max(0, target.health - damage)
        target.hit_flash = 0.16
        player['combat_xp'] = player.get('combat_xp', 0) + max(1, damage)
        player['combat_revision'] = player.get('combat_revision', 0) + 1
        self._push_combat_event(
            player_id, type='hit_dealt', damage=damage, crit=(target.health <= 0), riposte=False,
            defeated=(target.health <= 0),
            x=round(target.x, 3), y=round(target.y, 3),
        )
        if target.health <= 0:
            target.alive = False
            reward_item = self._loot_rng.choice(('Odun', 'Tas', 'Balik'))
            self.pickup_events.setdefault(player_id, []).append({
                'id': f'ship-reward:{target.id}',
                'item': reward_item,
                'count': 3,
                'reason': 'pirate_sunk',
            })
        return True

    def apply_pickup(self, player_id, request):
        player = self.players.get(player_id)
        drop_id = str(request.get('id'))
        drop = self.world_loot.get(drop_id)
        if (player is None or not player.get('in_game', False)
                or player.get('boss_active')
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or drop is None or not player.get('spawn_confirmed')
                or math.hypot(player['x'] - drop['x'], player['y'] - drop['y']) > .95):
            return False
        self.world_loot.pop(drop_id, None)
        self.pickup_events.setdefault(player_id, []).append({
            'id': drop_id, 'item': drop['item'], 'count': drop['count'],
        })
        return True

    def apply_village_rescue(self, player_id, island_index, require_cleared=False):
        """Validate a village rescue and advance world-shared Ancient Key progress."""
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or player.get('boss_active')
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or not isinstance(island_index, int)
                or not 0 <= island_index < len(self.world.islands)):
            return False
        island = self.world.islands[island_index]
        tx, ty = int(player['x']), int(player['y'])
        if island_index in self.island_owners:
            return self.island_owners[island_index] == player_id
        if require_cleared and not self.is_island_threat_cleared(island_index):
            return False
        self.island_owners[island_index] = player_id
        self.capture_count += 1
        quest = next((q for q in self.quest_system.quests.values()
                      if q.island_index == island_index), None)
        if quest is not None:
            quest.state = 'completed'
        key_eligible = (player.get('spawn_confirmed') and not player.get('sailing')
                        and island.village is not None
                        and 0 <= tx < len(self.world.owners[0])
                        and 0 <= ty < len(self.world.owners)
                        and self.world.owners[ty][tx] == island_index)
        if (key_eligible and not self.shared_portal_unlocked and not self.shared_boss_defeated
                and island_index not in self.shared_rescued_villages
                and len(self.shared_rescued_villages) < 3):
            self.shared_rescued_villages.append(island_index)
            max_holdable = max(0, 3 - self.shared_portal_keys_placed)
            self.shared_ancient_keys = min(max_holdable, self.shared_ancient_keys + 1)
        owned = sum(1 for owner in self.island_owners.values() if owner == player_id)
        if owned >= 6 and self.winner is None:
            self.winner = player_id
        return True

    def apply_portal_key_placement(self, player_id):
        """Insert one shared Ancient Key into the portal; unlocks globally on 3/3."""
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or not player.get('spawn_confirmed') or player.get('sailing')
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or player.get('boss_active')):
            return False
        if self.shared_portal_unlocked:
            return True
        px, py = self.world.boss_portal
        if (self.shared_ancient_keys < 1 or self.shared_portal_keys_placed >= 3
                or math.hypot(player['x'] - px, player['y'] - py) > 2.75):
            return False
        self.shared_ancient_keys -= 1
        self.shared_portal_keys_placed += 1
        if self.shared_portal_keys_placed >= 3:
            self.shared_portal_unlocked = True
        return True

    def apply_portal_unlock(self, player_id):
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or not player.get('spawn_confirmed') or player.get('sailing')
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or player.get('boss_active')):
            return False
        if self.shared_portal_unlocked:
            return True
        px, py = self.world.boss_portal
        if math.hypot(player['x'] - px, player['y'] - py) > 2.75:
            return False
        if self.shared_portal_keys_placed + self.shared_ancient_keys >= 3:
            needed = 3 - self.shared_portal_keys_placed
            self.shared_ancient_keys = max(0, self.shared_ancient_keys - needed)
            self.shared_portal_keys_placed = 3
            self.shared_portal_unlocked = True
            return True
        return self.apply_portal_key_placement(player_id)

    def _boss_arena_players(self):
        return [
            (pid, p) for pid, p in self.players.items()
            if p.get('in_game', False) and p.get('zone') == ZONE_BOSS_ARENA
        ]

    def _arena_spawn_position(self, encounter, player_id):
        bx, by = encounter.portal_spawn
        offsets = (
            (0.0, 0.0), (-0.7, 0.0), (0.7, 0.0),
            (0.0, -0.7), (-0.7, -0.7), (0.7, -0.7),
            (0.0, -1.4), (-0.7, -1.4), (0.7, -1.4),
        )
        other_positions = [
            (p['x'], p['y']) for pid, p in self._boss_arena_players()
            if pid != player_id
        ]
        valid = [
            (bx + ox, by + oy) for ox, oy in offsets
            if encounter.can_stand(bx + ox, by + oy, 0.18)
        ]
        if not valid:
            return (bx, by)
        if not other_positions:
            return valid[0]
        for candidate in valid:
            if all(math.hypot(candidate[0] - ox, candidate[1] - oy) >= 0.55
                   for ox, oy in other_positions):
                return candidate
        return max(
            valid,
            key=lambda pt: min(math.hypot(pt[0] - ox, pt[1] - oy) for ox, oy in other_positions),
        )

    def _reset_shared_boss_encounter(self):
        if self.shared_boss_encounter is not None:
            self.shared_boss_encounter.cleanup()
        self.shared_boss_encounter = None
        self.shared_boss_completion_deadline = None
        self.arrow_launches = [
            a for a in self.arrow_launches if a.get('zone') != ZONE_BOSS_ARENA
        ]

    def _return_player_from_boss(self, player_id, result, reason=None, now=None):
        player = self.players.get(player_id)
        if player is None:
            return
        now = time.monotonic() if now is None else now
        victory = result == EncounterResult.VICTORY
        return_position = tuple(player.get('boss_return') or self.world.boss_return)
        player.update(
            x=return_position[0], y=return_position[1],
            zone=ZONE_OVERWORLD, boss_active=False,
            sailing=False, moving=False,
            boss_result=result.value,
            boss_exit_reason=reason,
            last_damage_source=None,
            health=(max(1, player.get('health', 0)) if victory
                    else player.get('max_health', 8)),
            invulnerable_until=now + .7,
        )

    def start_treant_boss(self, player_id):
        """Enter (or start) the single shared Platanus encounter for this player only."""
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or player.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or player.get('boss_active') or self.shared_boss_defeated
                or not self.shared_portal_unlocked or player.get('sailing')
                or not player.get('spawn_confirmed')):
            return False
        px, py = self.world.boss_portal
        if math.hypot(player['x'] - px, player['y'] - py) > 2.75:
            return False
        now = time.monotonic()
        if self.shared_boss_encounter is None:
            encounter = TreantBossEncounter(config=TreantConfig(auto_start=True))
            snapshot = BossPlayerState(
                str(player_id), player['x'], player['y'], health=player.get('health', 8),
                max_health=player.get('max_health', 8),
            )
            spawn = encounter.start(snapshot)
            self.shared_boss_encounter = encounter
            self.shared_boss_last_update = now
            self.shared_boss_completion_deadline = None
        else:
            encounter = self.shared_boss_encounter
            if (self.shared_boss_completion_deadline is not None
                    or encounter.get_result() != EncounterResult.IN_PROGRESS):
                return False
            spawn = self._arena_spawn_position(encounter, player_id)
        player.update(
            x=spawn[0], y=spawn[1], sailing=False, moving=False,
            zone=ZONE_BOSS_ARENA, boss_active=True,
            boss_result=EncounterResult.IN_PROGRESS.value,
            boss_exit_reason=None,
            boss_return=tuple(self.world.boss_return),
            last_boss_move_at=now,
            invulnerable_until=max(player.get('invulnerable_until', 0.0), now + .5),
        )
        return True

    @staticmethod
    def _boss_attack_profile(kind, combo=1, level=1):
        combo = max(1, min(3, int(combo)))
        level = max(1, min(4, int(level)))
        if kind == 'normal':
            base = ((1.45, 1.15, 1), (1.55, 1.25, 1), (1.85, 1.55, 3))[combo - 1]
        elif kind == 'crouch':
            base = (1.30, 1.85, 2)
        elif kind == 'dash':
            base = (2.45, 2.15, 3)
        elif kind == 'kick':
            return (1.45, 1.35, 1, 'kick')
        elif kind == 'charged':
            range_multiplier = (1.0, 1.06, 1.12, 1.20)[level - 1]
            radius = 2.30 * range_multiplier
            return (radius, radius, 3 + level, 'charged')
        else:
            return None
        range_multiplier = (1.0, 1.06, 1.12, 1.20)[level - 1]
        return (base[0] * range_multiplier, base[1] * range_multiplier,
                base[2] + level - 1, kind)

    def record_arrow_launch(self, player_id, request):
        """Record a compact arrow launch event for visual replication to nearby peers."""
        player = self.players.get(player_id)
        if (player is None or not player.get('in_game', False)
                or player.get('health', 0) <= 0):
            return False
        player_zone = player.get('zone', ZONE_OVERWORLD)
        zone = request.get('zone', player_zone)
        if zone not in (ZONE_OVERWORLD, ZONE_BOSS_ARENA) or zone != player_zone:
            return False
        if zone == ZONE_BOSS_ARENA:
            if (self.shared_boss_encounter is None
                    or not player.get('boss_active')
                    or self.shared_boss_completion_deadline is not None):
                return False
        now = time.monotonic()
        raw_id = request.get('arrow_id')
        if raw_id is not None and str(raw_id).strip():
            arrow_id = f"{player_id}:{str(raw_id).strip()[:48]}"
        else:
            arrow_id = f"{player_id}:s{self._next_arrow_seq}"
            self._next_arrow_seq += 1
        if any(a.get('arrow_id') == arrow_id for a in self.arrow_launches):
            return True
        if now - player.get('last_arrow_launch_at', -100.0) < 0.14:
            return False
        try:
            ax = float(request.get('x', player['x']))
            ay = float(request.get('y', player['y']))
            vx = float(request.get('vx', 0.0))
            vy = float(request.get('vy', 0.0))
            max_range = float(request.get('max_range', 18.0))
        except (TypeError, ValueError):
            return False
        if not all(math.isfinite(v) for v in (ax, ay, vx, vy, max_range)):
            return False
        speed = math.hypot(vx, vy)
        if speed < 1.0 or speed > 24.0:
            return False
        if math.hypot(ax - player.get('x', ax), ay - player.get('y', ay)) > 4.5:
            return False
        max_range = max(2.0, min(26.0, max_range))
        player['last_arrow_launch_at'] = now
        self.arrow_launches.append({
            'arrow_id': arrow_id,
            'owner_id': player_id,
            'zone': zone,
            'x': round(ax, 3),
            'y': round(ay, 3),
            'vx': round(vx, 2),
            'vy': round(vy, 2),
            'max_range': round(max_range, 2),
            'created_at': now,
        })
        self.arrow_launches = [
            a for a in self.arrow_launches
            if now - a.get('created_at', now) < ARROW_LAUNCH_TTL
        ]
        if len(self.arrow_launches) > ARROW_LAUNCH_CAP:
            self.arrow_launches = self.arrow_launches[-ARROW_LAUNCH_CAP:]
        return True

    def arrow_launches_snapshot(self, player_id):
        """Return compact recent arrow launch events relevant to this recipient's zone/proximity."""
        player = self.players.get(player_id)
        if player is None or not player.get('in_game', False):
            return []
        now = time.monotonic()
        if self.arrow_launches:
            self.arrow_launches = [
                a for a in self.arrow_launches
                if now - a.get('created_at', now) < ARROW_LAUNCH_TTL
            ]
        if not self.arrow_launches:
            return []
        zone = player.get('zone', ZONE_OVERWORLD)
        px, py = float(player.get('x', 0.0)), float(player.get('y', 0.0))
        out = []
        for a in self.arrow_launches:
            if a.get('owner_id') == player_id or a.get('zone') != zone:
                continue
            if zone == ZONE_OVERWORLD:
                if math.hypot(a['x'] - px, a['y'] - py) > ARROW_OVERWORLD_SYNC_RADIUS:
                    continue
            out.append({
                'arrow_id': a['arrow_id'],
                'owner_id': a['owner_id'],
                'zone': a['zone'],
                'x': a['x'],
                'y': a['y'],
                'vx': a['vx'],
                'vy': a['vy'],
                'max_range': a['max_range'],
            })
        return out

    def record_boss_arrow(self, player_id, request):
        """Legacy compatibility wrapper routing boss_arrow into unified arrow_launches."""
        compat = dict(request)
        compat['zone'] = ZONE_BOSS_ARENA
        compat.setdefault('max_range', 22.0)
        return self.record_arrow_launch(player_id, compat)

    def apply_treant_boss_attack(self, player_id, request):
        """Derive hitbox and damage server-side; client damage/hitboxes are ignored."""
        player = self.players.get(player_id)
        encounter = self.shared_boss_encounter
        kind = request.get('kind')
        if (player is None or encounter is None
                or not player.get('in_game', False)
                or player.get('zone') != ZONE_BOSS_ARENA or not player.get('boss_active')
                or player.get('health', 0) <= 0
                or self.shared_boss_completion_deadline is not None
                or kind not in ('normal', 'crouch', 'dash', 'kick', 'charged', 'bow')
                or encounter.get_result() != EncounterResult.IN_PROGRESS):
            return False
        now = time.monotonic()
        supplied_id = str(request.get('attack_id', request.get('seq', 0)))[:80]
        attack_id = f"net:{player_id}:{supplied_id}"

        if kind == 'bow':
            try:
                bow_level = max(1, min(4, int(request.get('weapon_level', 1))))
            except (TypeError, ValueError):
                bow_level = 1
            bow_cd = 0.28 / (1.0 + 0.10 * (bow_level - 1))
            if now - player.get('last_boss_bow_at', -100.0) < bow_cd:
                return False
            if math.hypot(player['x'] - encounter.boss_x, player['y'] - encounter.boss_y) > 22.0:
                return False
            hb = encounter.boss_hitbox
            bcx, bcy = hb.center
            impact = request.get('impact_pos')
            if isinstance(impact, (list, tuple)) and len(impact) == 2:
                try:
                    ix, iy = float(impact[0]), float(impact[1])
                except (TypeError, ValueError):
                    return False
                if not (math.isfinite(ix) and math.isfinite(iy)):
                    return False
                if math.hypot(ix - bcx, iy - bcy) > max(hb.width, hb.height) + 1.35:
                    return False
            damage = 2 + (bow_level - 1)
            accepted = encounter.register_player_attack(
                PlayerAttack(attack_id, str(player_id), bcx - 0.35, bcy - 0.35, 0.7, 0.7, damage)
            )
            if accepted:
                player['last_boss_bow_at'] = now
                self._push_combat_event(
                    player_id, type='hit_dealt', damage=damage,
                    crit=False, riposte=False, zone=ZONE_BOSS_ARENA,
                    x=round(encounter.boss_x, 3), y=round(encounter.boss_y - 0.7, 3),
                )
            return accepted

        cooldown = {'normal': .16, 'crouch': .34, 'dash': 1.2, 'kick': .60, 'charged': .44}[kind]
        if now - player.get('last_boss_attack_at', -100.0) < cooldown:
            return False
        combo = (min(3, player.get('boss_combo_step', 0) + 1)
                 if kind == 'normal' and now - player.get('last_boss_attack_at', -100.0) <= .65
                 else 1)
        try:
            weapon_level = max(1, min(4, int(request.get('weapon_level', player.get('sword_level', 1)))))
        except (TypeError, ValueError):
            weapon_level = player.get('sword_level', 1)
        profile = self._boss_attack_profile(kind, combo, weapon_level)
        reach, width, damage, kind = profile
        riposte = (kind != 'kick' and now < player.get('riposte_until', 0.0))
        if riposte:
            damage *= 2
        if kind == 'charged':
            x, y, hit_w, hit_h = player['x'] - reach, player['y'] - reach, reach * 2, reach * 2
        else:
            facing = {'up': (0, -1), 'down': (0, 1), 'left': (-1, 0), 'right': (1, 0)}
            dx, dy = facing.get(player.get('facing'), (0, 1))
            cx, cy = player['x'] + dx * reach * .65, player['y'] + dy * reach * .65
            if dx:
                x, y, hit_w, hit_h = cx - reach / 2, cy - width / 2, reach, width
            else:
                x, y, hit_w, hit_h = cx - width / 2, cy - reach / 2, width, reach
        accepted = encounter.register_player_attack(
            PlayerAttack(attack_id, str(player_id), x, y, hit_w, hit_h, damage)
        )
        if accepted:
            if riposte:
                player['riposte_until'] = 0.0
                player['riposte_active'] = False
            player['last_boss_attack_at'] = now
            player['boss_combo_step'] = combo if kind == 'normal' else 0
            self._push_combat_event(
                player_id, type='hit_dealt', damage=damage,
                crit=bool(riposte or kind in ('dash', 'charged') or combo == 3),
                riposte=riposte, zone=ZONE_BOSS_ARENA,
                x=round(encounter.boss_x, 3), y=round(encounter.boss_y - 0.7, 3),
            )
        return accepted

    def retreat_treant_boss(self, player_id):
        player = self.players.get(player_id)
        if (player is None or player.get('zone') != ZONE_BOSS_ARENA
                or not player.get('boss_active')):
            return False
        if self.shared_boss_completion_deadline is not None:
            return False
        self._return_player_from_boss(player_id, EncounterResult.DEFEAT, reason='retreat')
        if not self._boss_arena_players():
            self._reset_shared_boss_encounter()
        return True

    def update_shared_treant_boss(self, dt=None):
        encounter = self.shared_boss_encounter
        if encounter is None:
            return
        now = time.monotonic()
        if dt is None:
            dt = min(.05, max(0.0, now - self.shared_boss_last_update))
        else:
            dt = min(.05, max(0.0, float(dt)))
        self.shared_boss_last_update = now

        arena_players = self._boss_arena_players()
        if not arena_players:
            self._reset_shared_boss_encounter()
            return

        facing_map = {'up': (0.0, -1.0), 'down': (0.0, 1.0),
                      'left': (-1.0, 0.0), 'right': (1.0, 0.0)}

        if self.shared_boss_completion_deadline is not None:
            snapshots = [
                BossPlayerState(
                    str(pid), p['x'], p['y'], health=p.get('health', 8),
                    max_health=p.get('max_health', 8),
                    facing=facing_map.get(p.get('facing'), (0.0, 1.0)),
                    invulnerable=True,
                )
                for pid, p in arena_players
            ]
            encounter.update(dt, snapshots)
            encounter.consume_events()
            if now >= self.shared_boss_completion_deadline:
                final_result = encounter.get_result()
                reason = 'victory' if final_result == EncounterResult.VICTORY else 'defeat'
                for pid, _ in list(arena_players):
                    self._return_player_from_boss(pid, final_result, reason=reason, now=now)
                self._reset_shared_boss_encounter()
            return

        snapshots = [
            BossPlayerState(
                str(pid), p['x'], p['y'], health=p.get('health', 8),
                max_health=p.get('max_health', 8),
                facing=facing_map.get(p.get('facing'), (0.0, 1.0)),
                invulnerable=now < p.get('invulnerable_until', 0.0),
            )
            for pid, p in arena_players
        ]
        encounter.update(dt, snapshots)

        players_by_str = {str(pid): (pid, p) for pid, p in arena_players}
        newly_defeated = []
        victory_completed = False
        defeat_completed = False

        for event in encounter.consume_events():
            if event.type == PLAYER_HIT:
                entry = players_by_str.get(str(event.data.get('player_id')))
                if entry is None:
                    continue
                pid, player = entry
                if now < player.get('invulnerable_until', 0.0):
                    continue
                attack_kind = event.data.get('attack', 'arm')
                defense = self._check_player_defense(
                    pid, player, now,
                    allow_parry=(attack_kind == 'arm'),
                    attack_source=f'boss:{attack_kind}',
                )
                if defense is not None:
                    continue
                player['health'] = max(0, player.get('health', 8) - event.data.get('damage', 0))
                player['invulnerable_until'] = now + float(event.data.get('invulnerability', .7))
                player['damage_revision'] = player.get('damage_revision', 0) + 1
                player['combat_revision'] = player.get('combat_revision', 0) + 1
                knock_x, knock_y = event.data.get('knockback', (0.0, 0.0))
                nx, ny = encounter.constrain_motion(
                    (player['x'], player['y']),
                    (player['x'] + float(knock_x) * .08, player['y'] + float(knock_y) * .08),
                )
                player['x'], player['y'] = nx, ny
                if player['health'] <= 0:
                    newly_defeated.append(pid)
            elif event.type == BOSS_DAMAGED:
                entry = players_by_str.get(str(event.data.get('player_id')))
                if entry is not None:
                    _, attacker = entry
                    attacker['combat_xp'] = attacker.get('combat_xp', 0) + max(
                        1, round(event.data.get('damage', 1))
                    )
                    attacker['combat_revision'] = attacker.get('combat_revision', 0) + 1
            elif event.type == ENCOUNTER_COMPLETED:
                result = EncounterResult(event.data['result'])
                if result == EncounterResult.VICTORY:
                    victory_completed = True
                else:
                    defeat_completed = True

        if victory_completed:
            self.shared_boss_defeated = True
            for _, player in arena_players:
                player['boss_result'] = EncounterResult.VICTORY.value
                player['boss_exit_reason'] = 'victory'
            self.shared_boss_completion_deadline = now + 1.8
            return

        if newly_defeated or defeat_completed:
            living_remaining = [
                pid for pid, p in arena_players if p.get('health', 0) > 0
            ]
            if living_remaining:
                for pid in newly_defeated:
                    self._return_player_from_boss(
                        pid, EncounterResult.DEFEAT, reason='defeat', now=now
                    )
            else:
                if encounter.get_result() == EncounterResult.IN_PROGRESS:
                    encounter.forfeit()
                    encounter.consume_events()
                for _, player in arena_players:
                    player['boss_result'] = EncounterResult.DEFEAT.value
                    player['boss_exit_reason'] = 'defeat'
                self.shared_boss_completion_deadline = now + 1.0

    def update_treant_boss(self, player_id=None):
        """Compatibility wrapper advancing the shared boss encounter."""
        self.update_shared_treant_boss()

    def treant_state(self, player_id):
        player = self.players[player_id]
        in_arena = player.get('zone') == ZONE_BOSS_ARENA
        encounter = self.shared_boss_encounter if in_arena else None
        return dict(
            rescued_villages=list(self.shared_rescued_villages),
            ancient_keys=self.shared_ancient_keys,
            portal_keys_placed=self.shared_portal_keys_placed,
            portal_unlocked=self.shared_portal_unlocked,
            boss_defeated=self.shared_boss_defeated,
            boss_active=in_arena,
            zone=player.get('zone', ZONE_OVERWORLD),
            boss_result=player.get('boss_result', EncounterResult.IN_PROGRESS.value),
            boss_exit_reason=player.get('boss_exit_reason'),
            boss=(encounter.get_state_snapshot() if encounter is not None else None),
            boss_arrows=[],
            player_position=[player.get('x', 0), player.get('y', 0)],
            damage_revision=player.get('damage_revision', 0),
            health=player.get('health', 8),
            max_health=player.get('max_health', 8),
        )

    def respawn_combat_player(self, player_id, player):
        self.spawn_islands.pop(player_id, None)
        new_island, new_spawn = self.allocate_respawn(player_id)
        player.update(x=new_spawn[0], y=new_spawn[1], sailing=False, sail_raised=True,
                      health=player.get('max_health', 8), spawn_confirmed=False,
                      spawn_revision=player.get('spawn_revision', 0) + 1,
                      combat_revision=player.get('combat_revision', 0) + 1,
                      kb_vx=0.0, kb_vy=0.0,
                      knockback_acked=player.get('knockback_revision', 0),
                      knockback_lock_until=0.0,
                      invulnerable_until=time.monotonic() + 1.0)

    def apply_pvp_attack(self, attacker_id, request):
        attacker = self.players.get(attacker_id)
        try:
            target_id = int(request.get('target_id'))
        except (TypeError, ValueError):
            return False
        target = self.players.get(target_id)
        kind = request.get('kind')
        rules = {
            'normal': (1.85, 1, .18),
            'crouch': (2.15, 2, .34),
            'dash': (3.25, 3, .42),
            'kick': (2.15, 1, .55),
            'charged': (2.55, 4, .44),
            'bow': (18.0, 2, .32),
        }
        if (attacker is None or target is None or target_id == attacker_id or kind not in rules
                or not attacker.get('in_game', False) or not target.get('in_game', False)
                or attacker.get('boss_active') or target.get('boss_active')
                or attacker.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or target.get('zone', ZONE_OVERWORLD) != ZONE_OVERWORLD
                or not attacker.get('spawn_confirmed') or not target.get('spawn_confirmed')):
            return False
        reach, damage, cooldown = rules[kind]
        try:
            weapon_level = max(1, min(4, int(request.get('weapon_level', 1))))
        except (TypeError, ValueError):
            weapon_level = 1
        if kind != 'kick':
            damage += weapon_level - 1
        if kind == 'bow':
            reach *= 1.0 + .15 * (weapon_level - 1)
            cooldown /= 1.0 + .12 * (weapon_level - 1)
        elif kind != 'kick':
            reach *= 1.0 + .06 * (weapon_level - 1)
            cooldown /= 1.0 + .08 * (weapon_level - 1)
        # A sailor cannot perform a grounded sword attack.  The target's last
        # relayed sail flag is not an invulnerability toggle: a boat beside a
        # dock can still be struck, and stale movement packets cannot cancel a hit.
        if kind != 'bow' and attacker.get('sailing'):
            return False
        if kind == 'bow' and bool(attacker.get('sailing')) != bool(target.get('sailing')):
            return False
        if math.hypot(attacker['x'] - target['x'], attacker['y'] - target['y']) > reach:
            return False
        if kind not in ('bow', 'charged'):
            facing = {'up': (0, -1), 'down': (0, 1), 'left': (-1, 0), 'right': (1, 0)}
            fx, fy = facing.get(attacker.get('facing'), (0, 1))
            dx, dy = target['x'] - attacker['x'], target['y'] - attacker['y']
            distance = max(.001, math.hypot(dx, dy))
            min_dot = -.45 if kind == 'kick' else -.12
            if distance > .35 and (dx / distance) * fx + (dy / distance) * fy < min_dot:
                return False
        now = time.monotonic()
        attack_id = request.get('attack_id')
        same_swing = False
        if attack_id is not None:
            attack_id = str(attack_id)[:80]
            if attack_id == attacker.get('last_pvp_attack_id'):
                seen = self._player_pvp_swing_hits.setdefault(attacker_id, set())
                if target_id in seen or len(seen) >= 8:
                    return False
                seen.add(target_id)
                same_swing = True
        cd_key = ('last_pvp_kick_at' if kind == 'kick'
                  else ('last_pvp_bow_at' if kind == 'bow' else 'last_attack_at'))
        if not same_swing and now - attacker.get(cd_key, -100.0) < cooldown:
            return False
        if now < target.get('invulnerable_until', 0.0):
            return False
        if not same_swing:
            attacker[cd_key] = now
            attacker['last_pvp_attack_id'] = attack_id
            self._player_pvp_swing_hits[attacker_id] = {target_id} if attack_id is not None else set()
        defense = self._check_player_defense(
            target_id, target, now, allow_parry=(kind != 'bow'), attack_source='pvp',
        )
        if defense is not None:
            return True
        riposte = (kind not in ('bow', 'kick') and now < attacker.get('riposte_until', 0.0))
        if riposte:
            damage *= 2
            attacker['riposte_until'] = 0.0
            attacker['riposte_active'] = False
        target['health'] = max(0, target.get('health', 8) - damage)
        target['last_hit_by'] = attacker_id
        target['last_damage_source'] = {'type': 'player', 'id': attacker_id, 'damage': damage}
        target['combat_revision'] = target.get('combat_revision', 0) + 1
        target['damage_revision'] = target.get('damage_revision', 0) + 1
        attacker['combat_xp'] = attacker.get('combat_xp', 0) + (2 if kind == 'bow' else max(1, damage))
        attacker['combat_revision'] = attacker.get('combat_revision', 0) + 1
        self._push_combat_event(
            attacker_id, type='hit_dealt', damage=damage,
            crit=bool(riposte or kind in ('dash', 'charged')), riposte=riposte,
            kick=(kind == 'kick'), defeated=(target['health'] <= 0),
            x=round(target['x'], 3), y=round(target['y'], 3),
        )
        if target['health'] <= 0:
            attacker['kills'] = attacker.get('kills', 0) + 1
            target['deaths'] = target.get('deaths', 0) + 1
            self.respawn_combat_player(target_id, target)
        else:
            if kind != 'bow':
                facing_map = {'up': (0, -1), 'down': (0, 1), 'left': (-1, 0), 'right': (1, 0)}
                fx, fy = facing_map.get(attacker.get('facing'), (0, 1))
                dx, dy = target['x'] - attacker['x'], target['y'] - attacker['y']
                dist = math.hypot(dx, dy)
                if kind == 'kick':
                    if dist > 0.05:
                        dx = fx * 0.65 + (dx / dist) * 0.35
                        dy = fy * 0.65 + (dy / dist) * 0.35
                    else:
                        dx, dy = fx, fy
                    self._apply_player_knockback(target, dx, dy, initial_push=0.32, kb_speed=10.8, now=now)
                elif kind == 'charged':
                    self._apply_player_knockback(target, dx, dy, initial_push=0.24, kb_speed=8.2, now=now)
                elif kind == 'dash':
                    self._apply_player_knockback(target, dx, dy, initial_push=0.18, kb_speed=6.4, now=now)
                else:
                    self._apply_player_knockback(target, dx, dy, initial_push=0.12, kb_speed=4.6, now=now)
            target['invulnerable_until'] = now + .42
        return True

    def handle_client(self, conn, addr, player_id, stop_event=None):
        with self.lock:
            spawn_island, spawn = self.allocate_spawn(player_id)
            self.players[player_id] = dict(x=spawn[0], y=spawn[1], facing='down', moving=False,
                                           sailing=False, sail_raised=True, spawn_confirmed=False,
                                           spawn_revision=0, health=8, max_health=8,
                                           in_game=False,
                                           combat_revision=0, kills=0, deaths=0,
                                           combat_xp=0,
                                           damage_revision=0,
                                           knockback_revision=0,
                                           knockback_acked=0,
                                           knockback_lock_until=0.0,
                                           kb_vx=0.0, kb_vy=0.0,
                                           last_hit_by=None, last_damage_source=None,
                                           last_attack_at=-100.0,
                                           last_pvp_kick_at=-100.0,
                                           last_pvp_bow_at=-100.0,
                                           invulnerable_until=0.0,
                                           dash_unlocked=False,
                                           dodge_invuln_until=0.0, last_dodge_at=-100.0,
                                           perfect_dodge_used=False,
                                           parry_active_until=0.0, parry_cooldown_until=0.0,
                                           riposte_until=0.0,
                                           parry_active=False, riposte_active=False,
                                           attack_kind=None,
                                           attack_timer=0.0, combo_step=0,
                                           last_entity_attack_at=-100.0,
                                           last_kick_at=-100.0,
                                           last_bow_at=-100.0,
                                           last_arrow_launch_at=-100.0,
                                           last_entity_attack_id=None,
                                           zone=ZONE_OVERWORLD,
                                           boss_active=False,
                                           boss_result=EncounterResult.IN_PROGRESS.value,
                                           boss_exit_reason=None,
                                           last_boss_attack_at=-100.0,
                                           last_boss_bow_at=-100.0,
                                           last_pvp_attack_id=None,
                                           last_boss_move_at=time.monotonic(),
                                           boss_combo_step=0, sword_level=1)
        last_sequence = 0
        last_combat_sequence = 0
        last_entity_sequence = 0
        last_progress_sequence = 0
        last_combat_action_sequence = 0
        last_arrow_sequence = 0
        last_animal_snapshot_at = 0.0
        try:
            if stop_event is not None:
                conn.settimeout(0.25)
            with self.lock:
                hello = dict(id=player_id, seed=self.world.seed, world_version=WORLD_VERSION, resources=True,
                             pvp=True, animal_authority=True, enemy_authority=True, naval_authority=True,
                             defensive_combat=True, arrow_replication=True,
                             treant_progress=True, treant_boss_authority=True, shared_treant_boss=True,
                             islands={str(k): v for k, v in self.island_owners.items()}, winner=self.winner,
                             inflation=self.get_inflation(), capture_count=self.capture_count,
                             spawn=list(spawn), spawn_island=spawn_island,
                             health=8, max_health=8, combat_revision=0, damage_revision=0,
                             knockback_revision=0, knockback_vel=[0.0, 0.0], combat_xp=0,
                             kills=0, deaths=0,
                             treant=self.treant_state(player_id),
                             animals=self.animal_snapshot(),
                             monsters=self.monster_snapshot(),
                             naval=self.naval_snapshot(),
                             island_threats=self.island_threats_snapshot(),
                             world_loot=self.loot_snapshot())
            conn.sendall((json.dumps(hello) + '\n').encode())
            buffer = b''
            while stop_event is None or not stop_event.is_set():
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    break
                buffer += data
                if len(buffer) > 2_000_000:
                    break
                while b'\n' in buffer:
                    line, buffer = buffer.split(b'\n', 1)
                    if not line:
                        continue
                    update = json.loads(line)
                    modern = update.get('protocol') == 2
                    if modern and update.get('world_version') != WORLD_VERSION:
                        return
                    with self.lock:
                        if not self.is_simulation_running:
                            now = time.monotonic()
                            dt = min(0.1, max(0.0, now - self._last_sim_time))
                            self._step_simulation_locked(dt)
                        player = self.players[player_id]
                        was_in_game = player.get('in_game', False)
                        if isinstance(update.get('in_game'), bool):
                            player['in_game'] = update['in_game']
                        elif not modern or 'in_game' not in update:
                            # Legacy clients only send updates once inside gameplay.
                            player['in_game'] = True
                        if was_in_game and not player['in_game']:
                            player['moving'] = False
                            if player.get('zone') == ZONE_BOSS_ARENA:
                                self._return_player_from_boss(
                                    player_id, EncounterResult.DEFEAT, reason='retreat'
                                )
                                if not self._boss_arena_players():
                                    self._reset_shared_boss_encounter()

                        was_spawn_confirmed = player.get('spawn_confirmed', False)
                        client_zone = update.get('zone')
                        if (player['in_game'] and update.get('respawn')
                                and player.get('spawn_confirmed')
                                and player.get('zone', ZONE_OVERWORLD) == ZONE_OVERWORLD):
                            player['last_damage_source'] = None
                            self.respawn_combat_player(player_id, player)
                        sent_x, sent_y = update.get('x'), update.get('y')
                        spawn_confirmed = (player['in_game']
                                           and bool(update.get('spawn_confirmed'))
                                           and player.get('zone', ZONE_OVERWORLD) == ZONE_OVERWORLD
                                           and client_zone != ZONE_BOSS_ARENA
                                           and isinstance(sent_x, (int, float))
                                           and isinstance(sent_y, (int, float))
                                           and math.hypot(sent_x - player['x'], sent_y - player['y']) < 0.5)
                        if spawn_confirmed:
                            player['spawn_confirmed'] = True
                        raw_kb_ack = update.get('knockback_ack')
                        if isinstance(raw_kb_ack, int) and raw_kb_ack > player.get('knockback_acked', 0):
                            player['knockback_acked'] = min(raw_kb_ack, player.get('knockback_revision', 0))
                            if player['knockback_acked'] >= player.get('knockback_revision', 0):
                                player['kb_vx'] = 0.0
                                player['kb_vy'] = 0.0
                                player['knockback_lock_until'] = 0.0
                        now_pos = time.monotonic()
                        knockback_locked = (
                            player.get('knockback_acked', 0) < player.get('knockback_revision', 0)
                            and now_pos < player.get('knockback_lock_until', 0.0)
                        )
                        for key in ('x', 'y', 'boat_angle', 'sail_angle'):
                            value = update.get(key, player.get(key, 0))
                            if isinstance(value, (int, float)) and math.isfinite(value):
                                if key in ('x', 'y') and (
                                        player.get('zone') == ZONE_BOSS_ARENA
                                        or client_zone == ZONE_BOSS_ARENA
                                        or knockback_locked):
                                    continue
                                if key not in ('x', 'y') or (player.get('spawn_confirmed') and player['in_game']):
                                    player[key] = value
                        if (player['in_game'] and player.get('zone') == ZONE_BOSS_ARENA
                                and self.shared_boss_completion_deadline is None
                                and isinstance(sent_x, (int, float)) and math.isfinite(sent_x)
                                and isinstance(sent_y, (int, float)) and math.isfinite(sent_y)):
                            encounter = self.shared_boss_encounter
                            if encounter is not None:
                                in_arena_packet = (
                                    client_zone == ZONE_BOSS_ARENA
                                    or (client_zone is None
                                        and 0.0 <= sent_x <= encounter.config.arena_width
                                        and 0.0 <= sent_y <= encounter.config.arena_height)
                                )
                                if in_arena_packet:
                                    now = time.monotonic()
                                    move_dt = min(0.5, max(0.05, now - player.get('last_boss_move_at', now - 0.1)))
                                    player['last_boss_move_at'] = now
                                    max_step = min(5.5, max(2.4, move_dt * 20.0 + 1.2))
                                    dx, dy = sent_x - player['x'], sent_y - player['y']
                                    distance = math.hypot(dx, dy)
                                    if distance > max_step:
                                        dx, dy = dx / distance * max_step, dy / distance * max_step
                                    player['x'], player['y'] = encounter.constrain_motion(
                                        (player['x'], player['y']),
                                        (player['x'] + dx, player['y'] + dy),
                                    )
                        facing = update.get('facing')
                        if facing in ('up', 'down', 'left', 'right'):
                            player['facing'] = facing
                        for key in ('moving', 'sailing', 'sail_raised'):
                            if isinstance(update.get(key), bool):
                                player[key] = update[key]
                        if not player['in_game']:
                            player['moving'] = False
                        if player.get('zone') == ZONE_BOSS_ARENA:
                            player['sailing'] = False
                        attack_kind = update.get('attack_kind')
                        player['attack_kind'] = (attack_kind if attack_kind in ('normal', 'crouch', 'dash', 'kick', 'charged')
                                                 else None)
                        attack_timer = update.get('attack_timer', 0.0)
                        player['attack_timer'] = (max(0.0, min(1.0, attack_timer))
                                                  if isinstance(attack_timer, (int, float)) else 0.0)
                        combo_step = update.get('combo_step', 0)
                        player['combo_step'] = max(0, min(3, combo_step)) if isinstance(combo_step, int) else 0
                        ran_entity_attack = False
                        ran_treant_action = False
                        client_enemy_authority = bool(update.get('enemy_authority', False))
                        if modern and player['in_game']:
                            for request in update.get('harvests', []):
                                seq = request.get('seq', 0)
                                if isinstance(seq, int) and seq > last_sequence and was_spawn_confirmed:
                                    self.resources.harvest(request.get('id'), player)
                                    last_sequence = seq
                            for request in update.get('captures', []):
                                seq = request.get('seq', 0)
                                island_idx = request.get('island_index')
                                if isinstance(seq, int) and seq > last_sequence and isinstance(island_idx, int):
                                    self.apply_village_rescue(
                                        player_id, island_idx, require_cleared=client_enemy_authority
                                    )
                                    last_sequence = seq
                            for request in update.get('combat_actions', []):
                                if not isinstance(request, dict):
                                    continue
                                seq = request.get('seq', 0)
                                if isinstance(seq, int) and seq > last_combat_action_sequence:
                                    self.apply_combat_action(player_id, request)
                                    last_combat_action_sequence = seq
                            for request in update.get('arrow_launches', []):
                                if not isinstance(request, dict):
                                    continue
                                seq = request.get('seq', 0)
                                if isinstance(seq, int) and seq > last_arrow_sequence:
                                    self.record_arrow_launch(player_id, request)
                                    last_arrow_sequence = seq
                            for request in update.get('treant_actions', []):
                                if not isinstance(request, dict):
                                    continue
                                seq = request.get('seq', 0)
                                if isinstance(seq, int) and seq > last_progress_sequence:
                                    action = request.get('action')
                                    if action == 'place_portal_key':
                                        self.apply_portal_key_placement(player_id)
                                    elif action == 'unlock_portal':
                                        self.apply_portal_unlock(player_id)
                                    elif action == 'enter_boss':
                                        self.start_treant_boss(player_id)
                                    elif action == 'boss_attack':
                                        self.apply_treant_boss_attack(player_id, request)
                                    elif action == 'boss_arrow':
                                        self.record_boss_arrow(player_id, request)
                                    elif action == 'retreat_boss':
                                        self.retreat_treant_boss(player_id)
                                    ran_treant_action = True
                                    last_progress_sequence = seq
                            for request in update.get('pvp_attacks', []):
                                if not isinstance(request, dict):
                                    continue
                                seq = request.get('seq', 0)
                                if isinstance(seq, int) and seq > last_combat_sequence:
                                    self.apply_pvp_attack(player_id, request)
                                    last_combat_sequence = seq
                            entity_actions = [(req.get('seq', 0), 'attack', req)
                                              for req in update.get('entity_attacks', []) if isinstance(req, dict)]
                            entity_actions += [(req.get('seq', 0), 'pickup', req)
                                               for req in update.get('pickups', []) if isinstance(req, dict)]
                            for seq, action, request in sorted(entity_actions, key=lambda entry: entry[0]):
                                if not isinstance(seq, int) or seq <= last_entity_sequence:
                                    continue
                                if action == 'attack':
                                    if self.apply_entity_attack(player_id, request):
                                        ran_entity_attack = True
                                else:
                                    self.apply_pickup(player_id, request)
                                last_entity_sequence = seq
                            # Trade requests
                            for treq in update.get('trade_actions', []):
                                action = treq.get('action')
                                if action == 'create':
                                    tid = str(self.next_trade_id)
                                    self.next_trade_id += 1
                                    self.trades[tid] = {
                                        'id': tid,
                                        'from_pid': player_id,
                                        'to_pid': treq.get('to_pid'),
                                        'offer': treq.get('offer', {}),
                                        'request': treq.get('request', {}),
                                        'status': 'pending',
                                        'time': time.time(),
                                    }
                                elif action == 'accept':
                                    tid = str(treq.get('trade_id'))
                                    trade = self.trades.get(tid)
                                    if trade and trade.get('status') == 'pending':
                                        trade['status'] = 'accepted'
                                elif action == 'cancel':
                                    tid = str(treq.get('trade_id'))
                                    trade = self.trades.get(tid)
                                    if trade and trade.get('status') == 'pending':
                                        trade['status'] = 'cancelled'

                        if ran_treant_action:
                            self.update_shared_treant_boss(0.0)

                        now_resp = time.monotonic()
                        player['parry_active'] = now_resp < player.get('parry_active_until', 0.0)
                        player['riposte_active'] = now_resp < player.get('riposte_until', 0.0)
                        for p in self.players.values():
                            p['parry_active'] = now_resp < p.get('parry_active_until', 0.0)
                            p['riposte_active'] = now_resp < p.get('riposte_until', 0.0)

                        others = {
                            pid: dict(p) for pid, p in self.players.items()
                            if pid != player_id and p.get('in_game', False)
                        }
                        response = (dict(players=others, resources=self.resources.snapshot(), ack=last_sequence,
                                         combat_ack=last_combat_sequence,
                                         entity_ack=last_entity_sequence,
                                         progress_ack=last_progress_sequence,
                                         combat_action_ack=last_combat_action_sequence,
                                         arrow_ack=last_arrow_sequence,
                                         arrow_launches=self.arrow_launches_snapshot(player_id),
                                         combat_events=self.combat_events.pop(player_id, []),
                                         parry_active=player['parry_active'],
                                         riposte_remaining=round(max(0.0, player.get('riposte_until', 0.0) - now_resp), 3),
                                         world_loot=self.loot_snapshot(),
                                         pickup_events=self.pickup_events.pop(player_id, []),
                                         islands={str(k): v for k, v in self.island_owners.items()}, winner=self.winner,
                                         inflation=self.get_inflation(), capture_count=self.capture_count,
                                         spawn=list((player['x'], player['y'])) if not player.get('spawn_confirmed') else None,
                                         spawn_island=self.spawn_islands.get(player_id),
                                         spawn_revision=player.get('spawn_revision', 0),
                                         spawn_confirmed=player.get('spawn_confirmed', False),
                                         health=player.get('health', 8), max_health=player.get('max_health', 8),
                                         combat_revision=player.get('combat_revision', 0),
                                         damage_revision=player.get('damage_revision', 0),
                                         knockback_revision=player.get('knockback_revision', 0),
                                         knockback_vel=[round(player.get('kb_vx', 0.0), 2),
                                                        round(player.get('kb_vy', 0.0), 2)],
                                         combat_xp=player.get('combat_xp', 0),
                                         authoritative_position=[player.get('x', 0), player.get('y', 0)],
                                         kills=player.get('kills', 0), deaths=player.get('deaths', 0),
                                         last_hit_by=player.get('last_hit_by'),
                                         last_damage_source=player.get('last_damage_source'),
                                         monsters=self.monster_snapshot(),
                                         naval=self.naval_snapshot(),
                                         island_threats=self.island_threats_snapshot(),
                                         treant=self.treant_state(player_id),
                                         trades=[t for t in self.trades.values() if t.get('to_pid') == player_id or t.get('from_pid') == player_id or t.get('to_pid') is None])
                                    if modern else others)
                        if modern and (ran_entity_attack or time.monotonic() - last_animal_snapshot_at >= .10):
                            response['animals'] = self.animal_snapshot()
                            last_animal_snapshot_at = time.monotonic()
                    conn.sendall((json.dumps(response) + '\n').encode())
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        finally:
            with self.lock:
                self.players.pop(player_id, None)
                self.spawn_islands.pop(player_id, None)
                self._player_swing_hits.pop(player_id, None)
                self._player_pvp_swing_hits.pop(player_id, None)
                self.pickup_events.pop(player_id, None)
                self.combat_events.pop(player_id, None)
                if self.shared_boss_encounter is not None and not self._boss_arena_players():
                    self._reset_shared_boss_encounter()
                # Cancel pending trades by this player
                for t in self.trades.values():
                    if t.get('from_pid') == player_id and t.get('status') == 'pending':
                        t['status'] = 'cancelled'
            try:
                conn.close()
            except OSError:
                pass


class ServerRunner:
    """Thread-safe, in-process TCP multiplayer server runner.

    Runs the TCP server in a background daemon thread with a 0.25s socket
    timeout and a ``threading.Event`` stop flag so the game can host
    multiplayer directly from the menu (and inside packaged executables)
    without spawning an external Python subprocess.
    """

    STOPPED = STATE_STOPPED
    STARTING = STATE_STARTING
    RUNNING = STATE_RUNNING
    ERROR = STATE_ERROR

    def __init__(self, host='0.0.0.0', port=PORT, seed=WORLD_SEED, *, quiet=False):
        self.host = str(host)
        self.port = int(port)
        self.seed = seed if isinstance(seed, int) else stable_seed(seed)
        self._quiet = bool(quiet)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._state = STATE_STOPPED
        self._error = None
        self._progress = 0.0
        self._lan_ip = get_local_lan_ip()
        self._thread = None
        self._listener = None
        self._game = None
        self._clients = set()
        self._client_threads = set()

    @staticmethod
    def get_local_lan_ip():
        return get_local_lan_ip()

    @property
    def state(self):
        with self._lock:
            return self._state

    @property
    def is_running(self):
        with self._lock:
            return self._state == STATE_RUNNING

    @property
    def is_active(self):
        with self._lock:
            return self._state in (STATE_STARTING, STATE_RUNNING)

    @property
    def error(self):
        with self._lock:
            return self._error

    @property
    def progress(self):
        with self._lock:
            return self._progress

    @property
    def lan_ip(self):
        with self._lock:
            return self._lan_ip

    @property
    def join_address(self):
        with self._lock:
            display_host = self._lan_ip if self.host in ('0.0.0.0', '') else self.host
            return f'{display_host}:{self.port}'

    @property
    def player_count(self):
        with self._lock:
            game = self._game
        if game is None:
            return 0
        with game.lock:
            return sum(1 for p in game.players.values() if p.get('in_game', False))

    def _log(self, message):
        if not self._quiet and sys.stdout is not None:
            try:
                print(message, flush=True)
            except OSError:
                pass

    def _format_bind_error(self, exc):
        err_no = getattr(exc, 'errno', None)
        win_err = getattr(exc, 'winerror', None)
        if err_no == errno.EADDRINUSE or win_err == 10048:
            return f'Port {self.port} is already in use.'
        if err_no == errno.EACCES or win_err == 10013:
            return f'Permission denied while binding port {self.port}.'
        if err_no == errno.EADDRNOTAVAIL or win_err == 10049:
            return f'Cannot bind address {self.host}:{self.port}.'
        return str(exc)

    def start(self):
        with self._lock:
            if self._state in (STATE_STARTING, STATE_RUNNING):
                return False
            self._stop_event.clear()
            self._ready_event.clear()
            self._error = None
            self._progress = 0.0
            self._lan_ip = get_local_lan_ip()
            self._game = None
            self._listener = None
            self._clients.clear()
            self._client_threads.clear()
            self._state = STATE_STARTING
            thread = threading.Thread(
                target=self._run,
                name=f'edge-server-{self.port}',
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return True

    def wait_until_ready(self, timeout=None):
        self._ready_event.wait(timeout)
        return self.is_running

    @staticmethod
    def _close_socket(sock):
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _close_all_sockets(self):
        with self._lock:
            listener = self._listener
            self._listener = None
            clients = list(self._clients)
            self._clients.clear()
        self._close_socket(listener)
        for conn in clients:
            self._close_socket(conn)

    def _handle_client_wrapper(self, game, conn, addr, player_id):
        try:
            game.handle_client(conn, addr, player_id, stop_event=self._stop_event)
        finally:
            with self._lock:
                self._clients.discard(conn)
                self._client_threads.discard(threading.current_thread())

    def _run(self):
        listener = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.settimeout(0.25)
            listener.bind((self.host, self.port))
            bound_port = listener.getsockname()[1]
            with self._lock:
                self._listener = listener
                self.port = bound_port
        except OSError as exc:
            self._close_socket(listener)
            with self._lock:
                self._listener = None
                self._error = self._format_bind_error(exc)
                self._state = STATE_ERROR
            self._ready_event.set()
            return

        game = None
        try:
            if self._stop_event.is_set():
                return

            self._log(f'[SERVER] Generating shared world {self.seed}...')

            def on_progress(p):
                if self._stop_event.is_set():
                    raise _ServerStopped()
                with self._lock:
                    self._progress = max(0.0, min(1.0, float(p)))

            world = make_world(self.seed, on_progress)
            if self._stop_event.is_set():
                return

            game = GameServer(world)
            listener.listen(8)
            with self._lock:
                if self._stop_event.is_set():
                    return
                self._game = game
                self._progress = 1.0
                game.start_simulation()
                self._state = STATE_RUNNING
            self._log(f'[SERVER] Ready on {self.host}:{self.port}')
            self._ready_event.set()

            player_id = 0
            while not self._stop_event.is_set():
                try:
                    conn, addr = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        break
                    raise
                if self._stop_event.is_set():
                    self._close_socket(conn)
                    break
                thread = threading.Thread(
                    target=self._handle_client_wrapper,
                    args=(game, conn, addr, player_id),
                    name=f'edge-client-{player_id}',
                    daemon=True,
                )
                with self._lock:
                    if self._stop_event.is_set():
                        self._close_socket(conn)
                        break
                    self._clients.add(conn)
                    self._client_threads.add(thread)
                thread.start()
                player_id += 1
        except _ServerStopped:
            pass
        except Exception as exc:
            if not self._stop_event.is_set():
                with self._lock:
                    self._error = str(exc)
                    self._state = STATE_ERROR
                self._ready_event.set()
        finally:
            if game is not None:
                game.stop_simulation(timeout=1.5)
            self._close_all_sockets()
            with self._lock:
                self._game = None
                if self._state != STATE_ERROR or self._stop_event.is_set():
                    self._state = STATE_STOPPED
            self._ready_event.set()

    def stop(self, timeout=2.0):
        with self._lock:
            self._stop_event.set()
            game = self._game
            thread = self._thread
            client_threads = list(self._client_threads)
        if game is not None:
            game.stop_simulation(timeout=min(1.0, max(0.0, float(timeout))))
        self._close_all_sockets()
        current = threading.current_thread()
        deadline = time.monotonic() + max(0.0, float(timeout))
        if thread is not None and thread is not current and thread.is_alive():
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
        for cthread in client_threads:
            if cthread is not current and cthread.is_alive():
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0.0:
                    break
                cthread.join(timeout=remaining)
        with self._lock:
            self._thread = None
            self._client_threads.clear()
            self._state = STATE_STOPPED
        self._ready_event.set()


def serve(host=HOST, port=PORT, seed=WORLD_SEED):
    runner = ServerRunner(host=host, port=port, seed=seed)
    runner.start()
    try:
        while runner.is_active:
            time.sleep(0.25)
        if runner.state == STATE_ERROR:
            raise OSError(runner.error or 'Server failed to start')
    except KeyboardInterrupt:
        runner.stop()
        raise
    finally:
        runner.stop()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='EDGE OF WINTER multiplayer server')
    parser.add_argument('--host', default=HOST,
                        help='address to listen on (use 0.0.0.0 for LAN play; default %(default)s)')
    parser.add_argument('--port', type=int, default=PORT, help='TCP port (default %(default)s)')
    parser.add_argument('--seed', default=str(WORLD_SEED),
                        help='world seed, a number or any text (default %(default)s)')
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error('--port must be between 1 and 65535')
    try:
        args.seed = stable_seed(args.seed)
    except ValueError as exc:
        parser.error(str(exc))
    return args


if __name__ == '__main__':
    options = parse_args()
    try:
        serve(options.host, options.port, options.seed)
    except KeyboardInterrupt:
        print('\n[SERVER] Stopped.', flush=True)
