"""Nonblocking newline-JSON client; v2 adds authoritative resource snapshots.

Partial writes/reads are retained. Harvest requests are retried until acknowledged,
so a busy socket or coalesced movement packets cannot lose a chopped tree.
"""
import json
import socket
import threading
from .worldgen import WORLD_VERSION


class NetworkClient:
    def __init__(self, host='127.0.0.1', port=5555, offline_seed=42):
        self.host, self.port = host, int(port)
        self.offline_seed = int(offline_seed)
        self.client = None
        self.connected = False
        self.id, self.seed = None, self.offline_seed
        self.expected_seed = None
        self.other_players = {}
        self.buffer = b''
        self.outgoing = b''
        self.status, self.error_msg = 'DISCONNECTED', ''
        self.lock = threading.RLock()
        self.resource_sync = False
        self.resource_states = {}
        self.resource_revision = 0
        self.pending_harvests = {}
        self.pending_captures = {}
        self.island_owners = {}
        self.winner = None
        self.inflation = 1.0
        self.capture_count = 0
        self.spawn = None
        self.spawn_island = None
        self.spawn_confirmed = False
        self.spawn_revision = 0
        self.pending_respawn = False
        self.trades = []
        self.pending_trade_actions = []
        self.next_sequence = 1
        self.pending_pvp_attacks = {}
        self.next_combat_sequence = 1
        self.health = 8
        self.max_health = 8
        self.combat_revision = 0
        self.damage_revision = 0
        self.knockback_revision = 0
        self.knockback_ack = 0
        self.knockback_vel = (0.0, 0.0)
        self.combat_xp = 0
        self.in_game = False
        self.authoritative_position = None
        self.kills = 0
        self.deaths = 0
        self.last_hit_by = None
        self.last_damage_source = None
        self.pvp_supported = False
        self.animal_authority = False
        self.enemy_authority = False
        self.naval_authority = False
        self.defensive_combat = False
        self.arrow_replication = False
        self.animals = {}
        self.monsters = {}
        self.naval_ships = {}
        self.naval_cannonballs = []
        self.island_threats = {}
        self.world_loot = {}
        self.pickup_events = []
        self.combat_events = []
        self.arrow_launches = []
        self.riposte_remaining = 0.0
        self.parry_active_server = False
        self.pending_entity_attacks = {}
        self.pending_pickups = {}
        self.next_entity_sequence = 1
        self.pending_combat_actions = {}
        self.next_combat_action_sequence = 1
        self.pending_arrow_launches = {}
        self.next_arrow_sequence = 1
        self.treant_progress_supported = False
        self.treant_boss_authority = False
        self.shared_treant_boss = False
        self.treant_progress = {}
        self.pending_treant_actions = {}
        self.next_progress_sequence = 1

    def try_connect(self, timeout=0.8):
        sock = None
        try:
            self.status = 'CONNECTING'
            sock = socket.create_connection((self.host, self.port), timeout)
            buffer = b''
            while b'\n' not in buffer:
                data = sock.recv(4096)
                if not data:
                    raise ConnectionError('Server closed before handshake')
                buffer += data
            line, buffer = buffer.split(b'\n', 1)
            hello = json.loads(line)
            if self.expected_seed is not None and hello.get('seed', 42) != self.expected_seed:
                raise ValueError('Server seed differs from the loaded world; restart the game to join it')
            version = hello.get('world_version')
            if version is not None and version != WORLD_VERSION:
                raise ValueError(f'World version mismatch: client {WORLD_VERSION}, server {version}')
            with self.lock:
                if self.client:
                    self.client.close()
                self.client = sock
                self.id, self.seed = hello.get('id', 0), hello.get('seed', 42)
                self.resource_sync = hello.get('resources', False)
                self.connected, self.status = True, 'CONNECTED'
                self.buffer, self.outgoing = buffer, b''
                self.pending_harvests.clear()
                self.pending_captures.clear()
                self.pending_trade_actions.clear()
                self.pending_pvp_attacks.clear()
                self.pending_entity_attacks.clear()
                self.pending_pickups.clear()
                self.pending_combat_actions.clear()
                self.pending_arrow_launches.clear()
                self.next_sequence = 1
                self.next_combat_sequence = 1
                self.next_entity_sequence = 1
                self.next_combat_action_sequence = 1
                self.next_arrow_sequence = 1
                self.pending_treant_actions.clear()
                self.next_progress_sequence = 1
                self.resource_states = {}
                self.resource_revision = 0
                self.island_owners = {int(k): v for k, v in hello.get('islands', {}).items()}
                self.winner = hello.get('winner')
                self.inflation = hello.get('inflation', 1.0)
                self.capture_count = hello.get('capture_count', 0)
                raw_spawn = hello.get('spawn')
                self.spawn = tuple(raw_spawn) if isinstance(raw_spawn, list) and len(raw_spawn) == 2 else None
                self.spawn_island = hello.get('spawn_island')
                self.spawn_confirmed = False
                self.spawn_revision = hello.get('spawn_revision', 0)
                self.pending_respawn = False
                self.trades = []
                self.health = hello.get('health', 8)
                self.max_health = hello.get('max_health', 8)
                self.combat_revision = hello.get('combat_revision', 0)
                self.damage_revision = hello.get('damage_revision', 0)
                self.knockback_revision = hello.get('knockback_revision', 0)
                self.knockback_ack = self.knockback_revision
                self.knockback_vel = (0.0, 0.0)
                self.combat_xp = hello.get('combat_xp', 0)
                self.in_game = False
                self.authoritative_position = None
                self.kills = hello.get('kills', 0)
                self.deaths = hello.get('deaths', 0)
                self.last_hit_by = None
                self.last_damage_source = None
                self.pvp_supported = bool(hello.get('pvp', False))
                self.animal_authority = bool(hello.get('animal_authority', False))
                self.enemy_authority = bool(hello.get('enemy_authority', False))
                self.naval_authority = bool(hello.get('naval_authority', self.enemy_authority))
                self.defensive_combat = bool(hello.get('defensive_combat', False))
                self.arrow_replication = bool(hello.get('arrow_replication', False))
                self.animals = {a['id']: a for a in hello.get('animals', []) if isinstance(a, dict) and 'id' in a}
                self.monsters = {m['id']: m for m in hello.get('monsters', []) if isinstance(m, dict) and 'id' in m}
                naval_data = hello.get('naval', {}) or {}
                self.naval_ships = {s['id']: s for s in naval_data.get('ships', []) if isinstance(s, dict) and 'id' in s}
                self.naval_cannonballs = [dict(b) for b in naval_data.get('cannonballs', []) if isinstance(b, dict)]
                self.island_threats = {
                    int(k): dict(v) for k, v in (hello.get('island_threats', {}) or {}).items()
                    if isinstance(v, dict)
                }
                self.world_loot = {d['id']: d for d in hello.get('world_loot', []) if isinstance(d, dict) and 'id' in d}
                self.pickup_events = []
                self.combat_events = []
                self.arrow_launches = []
                self.riposte_remaining = 0.0
                self.parry_active_server = False
                self.treant_progress_supported = bool(hello.get('treant_progress', False))
                self.treant_boss_authority = bool(hello.get('treant_boss_authority', False))
                self.shared_treant_boss = bool(hello.get('shared_treant_boss', False))
                self.treant_progress = dict(hello.get('treant', {}))
                sock.setblocking(False)
            print(f'[NET] Connected: player {self.id}, seed {self.seed}, resource sync={self.resource_sync}')
            return True
        except Exception as exc:
            if sock:
                sock.close()
            self.disconnect()
            self.error_msg = str(exc)
            self.id, self.seed = 0, self.offline_seed
            print(f'[NET] Offline: {exc}')
            return False

    def harvest(self, node_id):
        with self.lock:
            if node_id not in self.pending_harvests:
                self.pending_harvests[node_id] = self.next_sequence
                self.next_sequence += 1

    def capture_island(self, island_idx):
        with self.lock:
            if island_idx not in self.pending_captures:
                self.pending_captures[island_idx] = self.next_sequence
                self.next_sequence += 1

    def request_respawn(self):
        with self.lock:
            self.pending_respawn = True

    def place_treant_portal_key(self):
        if not self.treant_progress_supported:
            return False
        return self._queue_treant_action('place_portal_key')

    def unlock_treant_portal(self):
        if not self.treant_progress_supported:
            return False
        return self._queue_treant_action('unlock_portal')

    def _queue_treant_action(self, action, **data):
        if not self.treant_progress_supported:
            return False
        with self.lock:
            sequence = self.next_progress_sequence
            self.next_progress_sequence += 1
            request = {'seq': sequence, 'action': action}
            request.update(data)
            self.pending_treant_actions[sequence] = request
        return True

    def enter_treant_boss(self):
        if not self.treant_boss_authority:
            return False
        return self._queue_treant_action('enter_boss')

    def attack_treant_boss(self, attack_id, kind, combo_step=1, weapon_level=1, impact_pos=None):
        if not self.treant_boss_authority or kind not in ('normal', 'crouch', 'dash', 'kick', 'charged', 'bow'):
            return False
        extra = {}
        if isinstance(impact_pos, (tuple, list)) and len(impact_pos) == 2:
            extra['impact_pos'] = [round(float(impact_pos[0]), 3), round(float(impact_pos[1]), 3)]
        return self._queue_treant_action(
            'boss_attack', attack_id=str(attack_id), kind=kind,
            combo_step=max(1, min(3, int(combo_step))),
            weapon_level=max(1, min(4, int(weapon_level))),
            **extra,
        )

    def launch_arrow(self, arrow_id, zone, x, y, vx, vy, max_range):
        if not (self.connected and self.resource_sync):
            return False
        if not self.arrow_replication:
            if zone == 'boss_arena' and self.treant_boss_authority:
                return self.shoot_boss_arrow(x, y, vx, vy)
            return False
        with self.lock:
            sequence = self.next_arrow_sequence
            self.next_arrow_sequence += 1
            self.pending_arrow_launches[sequence] = {
                'seq': sequence,
                'arrow_id': str(arrow_id)[:48],
                'zone': str(zone),
                'x': round(float(x), 3),
                'y': round(float(y), 3),
                'vx': round(float(vx), 2),
                'vy': round(float(vy), 2),
                'max_range': round(float(max_range), 2),
            }
        return True

    def shoot_boss_arrow(self, x, y, vx, vy):
        if not self.treant_boss_authority:
            return False
        return self._queue_treant_action(
            'boss_arrow',
            x=round(float(x), 3), y=round(float(y), 3),
            vx=round(float(vx), 2), vy=round(float(vy), 2),
        )

    def retreat_treant_boss(self):
        if not self.treant_boss_authority:
            return False
        return self._queue_treant_action('retreat_boss')

    def propose_trade(self, to_pid, offer, request):
        with self.lock:
            self.pending_trade_actions.append({
                'action': 'create',
                'to_pid': to_pid,
                'offer': offer,
                'request': request,
            })

    def accept_trade(self, trade_id):
        with self.lock:
            self.pending_trade_actions.append({
                'action': 'accept',
                'trade_id': trade_id,
            })

    def cancel_trade(self, trade_id):
        with self.lock:
            self.pending_trade_actions.append({
                'action': 'cancel',
                'trade_id': trade_id,
            })

    def pvp_attack(self, target_id, kind, weapon_level=1, attack_id=None):
        if not self.pvp_supported or kind not in ('normal', 'crouch', 'dash', 'kick', 'charged', 'bow'):
            return False
        try:
            target_id = int(target_id)
        except (TypeError, ValueError):
            return False
        with self.lock:
            sequence = self.next_combat_sequence
            self.next_combat_sequence += 1
            req = {
                'seq': sequence, 'target_id': target_id, 'kind': kind,
                'weapon_level': max(1, min(4, int(weapon_level))),
            }
            if attack_id is not None:
                req['attack_id'] = str(attack_id)[:80]
            self.pending_pvp_attacks[sequence] = req
        return True

    def entity_attack(self, target_id, kind, weapon_level=1, target_type=None,
                      combo_step=1, power=1.0, attack_id=None, meta=None):
        if kind not in ('normal', 'crouch', 'dash', 'kick', 'charged', 'bow'):
            return False
        if target_type == 'ship':
            if not self.naval_authority:
                return False
        elif target_type == 'monster':
            if not self.enemy_authority:
                return False
        elif not (self.animal_authority or self.enemy_authority):
            return False
        with self.lock:
            sequence = self.next_entity_sequence
            self.next_entity_sequence += 1
            request = {
                'seq': sequence,
                'target_id': str(target_id),
                'kind': kind,
                'weapon_level': max(1, min(4, int(weapon_level))),
                'combo_step': max(1, min(3, int(combo_step))),
                'power': round(max(0.1, min(1.0, float(power))), 3),
            }
            if target_type is not None:
                request['target_type'] = str(target_type)
            if attack_id is not None:
                request['attack_id'] = str(attack_id)[:80]
            if isinstance(meta, dict) and meta:
                request['meta'] = dict(meta)
            self.pending_entity_attacks[sequence] = request
        return True

    def send_combat_action(self, action, **data):
        if not self.defensive_combat or action not in ('dodge', 'parry', 'unlock_dash'):
            return False
        with self.lock:
            sequence = self.next_combat_action_sequence
            self.next_combat_action_sequence += 1
            request = {'seq': sequence, 'action': action}
            request.update(data)
            self.pending_combat_actions[sequence] = request
        return True

    def unlock_dash(self):
        return self.send_combat_action('unlock_dash')

    def trigger_dodge(self, power=1.0):
        clamped = round(max(0.25, min(1.0, float(power))), 3)
        return self.send_combat_action('dodge', power=clamped)

    def trigger_parry(self):
        return self.send_combat_action('parry')

    def pickup(self, drop_id):
        if not (self.animal_authority or self.enemy_authority):
            return False
        with self.lock:
            if drop_id in self.pending_pickups:
                return False
            sequence = self.next_entity_sequence
            self.next_entity_sequence += 1
            self.pending_pickups[str(drop_id)] = sequence
        return True

    def set_knockback_ack(self, revision):
        with self.lock:
            self.knockback_ack = max(self.knockback_ack, int(revision))

    def set_in_game(self, in_game, x=0.0, y=0.0, facing='down', zone='overworld'):
        with self.lock:
            self.in_game = bool(in_game)
            if not self.connected or not self.client:
                return
            if not self.in_game:
                payload = dict(
                    x=x, y=y, facing=facing, moving=False, sailing=False,
                    boat_angle=0.0, sail_angle=0.0, sail_raised=True,
                    attack_kind=None, attack_timer=0.0, combo_step=0,
                    spawn_confirmed=False, respawn=False,
                    in_game=False, zone=str(zone),
                )
                if self.resource_sync:
                    payload.update(
                        protocol=2, world_version=WORLD_VERSION,
                        enemy_authority=self.enemy_authority,
                        harvests=[], captures=[], pvp_attacks=[],
                        entity_attacks=[], pickups=[], treant_actions=[],
                        combat_actions=[], arrow_launches=[], trade_actions=[],
                    )
                self.outgoing += (json.dumps(payload) + '\n').encode('utf-8')
                self._flush_outgoing_locked()

    def _flush_outgoing_locked(self):
        if not self.connected or not self.client or not self.outgoing:
            return
        try:
            sent = self.client.send(self.outgoing)
            self.outgoing = self.outgoing[sent:]
        except BlockingIOError:
            pass
        except OSError:
            self.disconnect()

    def flush_outgoing(self):
        with self.lock:
            self._flush_outgoing_locked()

    def send_and_receive(self, x, y, facing, moving, sailing, boat_angle=0.0,
                         sail_angle=0.0, sail_raised=True, attack_kind=None,
                         attack_timer=0.0, combo_step=0, in_game=None, zone=None):
        with self.lock:
            if not self.connected or not self.client:
                return
            if in_game is not None:
                self.in_game = bool(in_game)
            if not self.spawn_confirmed and self.spawn and zone != 'boss_arena':
                x, y = self.spawn
                moving, sailing = False, False
            payload = dict(x=x, y=y, facing=facing,
                           moving=(moving if self.in_game else False),
                           sailing=sailing,
                           boat_angle=boat_angle, sail_angle=sail_angle, sail_raised=bool(sail_raised),
                           attack_kind=(attack_kind if self.in_game else None),
                           attack_timer=(attack_timer if self.in_game else 0.0),
                           combo_step=(combo_step if self.in_game else 0),
                           in_game=self.in_game,
                           spawn_confirmed=self.in_game,
                           knockback_ack=self.knockback_ack,
                           respawn=(self.pending_respawn if self.in_game else False))
            if zone is not None:
                payload['zone'] = str(zone)
            if self.resource_sync:
                active = self.in_game and self.spawn_confirmed
                actions = list(self.pending_trade_actions) if self.in_game else []
                if self.in_game:
                    self.pending_trade_actions.clear()
                payload.update(protocol=2, world_version=WORLD_VERSION,
                               enemy_authority=self.enemy_authority,
                               harvests=([{'id': uid, 'seq': seq} for uid, seq in self.pending_harvests.items()]
                                         if active else []),
                               captures=([{'island_index': idx, 'seq': seq} for idx, seq in self.pending_captures.items()]
                                         if active else []),
                               pvp_attacks=(list(self.pending_pvp_attacks.values())
                                            if active else []),
                               entity_attacks=(list(self.pending_entity_attacks.values())
                                               if active else []),
                               pickups=([{'id': uid, 'seq': seq} for uid, seq in self.pending_pickups.items()]
                                        if active else []),
                               treant_actions=(list(self.pending_treant_actions.values())
                                                if active else []),
                               combat_actions=(list(self.pending_combat_actions.values())
                                               if self.in_game else []),
                               arrow_launches=(list(self.pending_arrow_launches.values())
                                               if self.in_game else []),
                               trade_actions=actions)
            # Finish a partial packet before scheduling the next position snapshot.
            if not self.outgoing:
                self.outgoing = (json.dumps(payload) + '\n').encode('utf-8')
            try:
                sent = self.client.send(self.outgoing)
                self.outgoing = self.outgoing[sent:]
            except BlockingIOError:
                pass
            except OSError:
                self.disconnect()
                return
            urgent_reply = (not self.outgoing and
                            bool(self.pending_pvp_attacks or self.pending_entity_attacks
                                 or self.pending_pickups or self.pending_treant_actions
                                 or self.pending_combat_actions or self.pending_arrow_launches))
            if urgent_reply and hasattr(self.client, 'settimeout'):
                self.client.settimeout(.012)
            try:
                while True:
                    data = self.client.recv(65536)
                    if not data:
                        self.disconnect()
                        return
                    self.buffer += data
                    while b'\n' in self.buffer:
                        line, self.buffer = self.buffer.split(b'\n', 1)
                        if not line:
                            continue
                        response = json.loads(line)
                        if self.resource_sync and 'players' in response:
                            self.other_players = response['players']
                            ack = response.get('ack', 0)
                            self.pending_harvests = {uid: seq for uid, seq in self.pending_harvests.items() if seq > ack}
                            self.pending_captures = {idx: seq for idx, seq in self.pending_captures.items() if seq > ack}
                            combat_ack = response.get('combat_ack', 0)
                            self.pending_pvp_attacks = {
                                seq: attack for seq, attack in self.pending_pvp_attacks.items()
                                if seq > combat_ack
                            }
                            entity_ack = response.get('entity_ack', 0)
                            self.pending_entity_attacks = {
                                seq: attack for seq, attack in self.pending_entity_attacks.items()
                                if seq > entity_ack
                            }
                            self.pending_pickups = {
                                uid: seq for uid, seq in self.pending_pickups.items() if seq > entity_ack
                            }
                            progress_ack = response.get('progress_ack', 0)
                            self.pending_treant_actions = {
                                seq: action for seq, action in self.pending_treant_actions.items()
                                if seq > progress_ack
                            }
                            combat_action_ack = response.get('combat_action_ack', 0)
                            self.pending_combat_actions = {
                                seq: action for seq, action in self.pending_combat_actions.items()
                                if seq > combat_action_ack
                            }
                            arrow_ack = response.get('arrow_ack', 0)
                            self.pending_arrow_launches = {
                                seq: launch for seq, launch in self.pending_arrow_launches.items()
                                if seq > arrow_ack
                            }
                            if 'arrow_launches' in response and isinstance(response.get('arrow_launches'), list):
                                self.arrow_launches.extend(response['arrow_launches'])
                                if len(self.arrow_launches) > 64:
                                    self.arrow_launches = self.arrow_launches[-64:]
                            if 'combat_events' in response and isinstance(response.get('combat_events'), list):
                                self.combat_events.extend(response['combat_events'])
                            if 'riposte_remaining' in response:
                                self.riposte_remaining = max(0.0, float(response.get('riposte_remaining', 0.0)))
                            if 'parry_active' in response:
                                self.parry_active_server = bool(response.get('parry_active', False))
                            if 'treant' in response:
                                self.treant_progress = dict(response.get('treant', {}))
                            if 'animals' in response:
                                self.animals = {a['id']: a for a in response.get('animals', [])
                                                if isinstance(a, dict) and 'id' in a}
                            if 'monsters' in response:
                                self.monsters = {m['id']: m for m in response.get('monsters', [])
                                                 if isinstance(m, dict) and 'id' in m}
                            if 'naval' in response and isinstance(response.get('naval'), dict):
                                naval_data = response['naval']
                                self.naval_ships = {
                                    s['id']: s for s in naval_data.get('ships', [])
                                    if isinstance(s, dict) and 'id' in s
                                }
                                self.naval_cannonballs = [
                                    dict(b) for b in naval_data.get('cannonballs', [])
                                    if isinstance(b, dict)
                                ]
                            if 'island_threats' in response and isinstance(response.get('island_threats'), dict):
                                self.island_threats = {
                                    int(k): dict(v) for k, v in response['island_threats'].items()
                                    if isinstance(v, dict)
                                }
                            if 'world_loot' in response:
                                self.world_loot = {d['id']: d for d in response.get('world_loot', [])
                                                   if isinstance(d, dict) and 'id' in d}
                            self.pickup_events.extend(response.get('pickup_events', []))
                            self.resource_states = response.get('resources', {})
                            self.resource_revision += 1
                            if 'islands' in response:
                                self.island_owners = {int(k): v for k, v in response['islands'].items()}
                            if 'winner' in response:
                                self.winner = response.get('winner')
                            if 'inflation' in response:
                                self.inflation = response.get('inflation', 1.0)
                            if 'capture_count' in response:
                                self.capture_count = response.get('capture_count', 0)
                            if 'spawn_revision' in response and response['spawn_revision'] > self.spawn_revision:
                                raw_spawn = response.get('spawn')
                                if isinstance(raw_spawn, list) and len(raw_spawn) == 2:
                                    self.spawn = tuple(raw_spawn)
                                    self.spawn_island = response.get('spawn_island')
                                    self.spawn_revision = response['spawn_revision']
                                    self.spawn_confirmed = False
                                    self.pending_respawn = False
                            if response.get('spawn_confirmed'):
                                self.spawn_confirmed = True
                            if 'trades' in response:
                                self.trades = response.get('trades', [])
                            if 'health' in response:
                                self.health = response.get('health', self.health)
                                self.max_health = response.get('max_health', self.max_health)
                                self.combat_revision = response.get('combat_revision', self.combat_revision)
                                if 'damage_revision' in response:
                                    self.damage_revision = response.get('damage_revision', self.damage_revision)
                                if 'knockback_revision' in response:
                                    self.knockback_revision = int(
                                        response.get('knockback_revision', self.knockback_revision)
                                    )
                                raw_kb_vel = response.get('knockback_vel')
                                if isinstance(raw_kb_vel, list) and len(raw_kb_vel) == 2:
                                    self.knockback_vel = (float(raw_kb_vel[0]), float(raw_kb_vel[1]))
                                self.combat_xp = response.get('combat_xp', self.combat_xp)
                                raw_position = response.get('authoritative_position')
                                if isinstance(raw_position, list) and len(raw_position) == 2:
                                    self.authoritative_position = tuple(raw_position)
                                self.kills = response.get('kills', self.kills)
                                self.deaths = response.get('deaths', self.deaths)
                                self.last_hit_by = response.get('last_hit_by')
                                if 'last_damage_source' in response:
                                    self.last_damage_source = response.get('last_damage_source')
                        else:
                            self.other_players = response
                    if len(self.buffer) > 2_000_000:
                        raise ValueError('Oversized network frame')
            except (BlockingIOError, socket.timeout):
                pass
            except (OSError, ValueError):
                self.disconnect()
            finally:
                if urgent_reply and self.client and hasattr(self.client, 'setblocking'):
                    self.client.setblocking(False)

    def disconnect(self):
        with self.lock:
            if self.client:
                self.client.close()
            self.client = None
            self.connected, self.status = False, 'DISCONNECTED'
            self.other_players = {}
            self.outgoing, self.buffer = b'', b''
            self.pending_harvests.clear()
            self.pending_captures.clear()
            self.pending_pvp_attacks.clear()
            self.pending_entity_attacks.clear()
            self.pending_pickups.clear()
            self.pending_treant_actions.clear()
            self.pending_combat_actions.clear()
            self.pending_arrow_launches.clear()
            self.pvp_supported = False
            self.animal_authority = False
            self.enemy_authority = False
            self.naval_authority = False
            self.defensive_combat = False
            self.arrow_replication = False
            self.animals = {}
            self.monsters = {}
            self.naval_ships = {}
            self.naval_cannonballs = []
            self.island_threats = {}
            self.world_loot = {}
            self.pickup_events = []
            self.combat_events = []
            self.arrow_launches = []
            self.riposte_remaining = 0.0
            self.parry_active_server = False
            self.last_damage_source = None
            self.treant_progress_supported = False
            self.treant_boss_authority = False
            self.shared_treant_boss = False
            self.treant_progress = {}
            self.island_owners = {}
            self.winner = None
            self.spawn = None
            self.spawn_island = None
            self.spawn_confirmed = False
            self.pending_respawn = False
            self.in_game = False
            self.damage_revision = 0
            self.knockback_revision = 0
            self.knockback_ack = 0
            self.knockback_vel = (0.0, 0.0)

    def close(self):
        self.disconnect()
