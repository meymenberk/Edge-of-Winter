<div align="center">

# 🍂 Edge of Winter

**A pixel-art, autumn-themed survival, sailing, and co-op action adventure: explore procedurally generated islands, liberate villages, unlock Windstep, and break the Autumn Curse.**

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Pygame](https://img.shields.io/badge/Pygame-2.6-2ea44f)
![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-blue)
![Multiplayer](https://img.shields.io/badge/multiplayer-LAN%20%26%20Co--op-brightgreen)

<img src="docs/images/boss-fight.png" alt="Boss fight against Platanus" width="85%">

</div>

---

## 📖 Table of Contents

- [About & Gameplay Loop](#-about--gameplay-loop)
- [Screenshots](#-screenshots)
- [Combat & Controls](#-combat--controls)
- [Multiplayer & Co-op Guide](#-multiplayer--co-op-guide)
- [How to Play (Releases vs Source)](#-how-to-play-releases-vs-source)
- [Building & Cutting a Release](#-building--cutting-a-release)
- [Configuration & Save Data](#-configuration--save-data)
- [Project Structure](#-project-structure)
- [Documentation](#-documentation)
- [Contributors](#-contributors)

---

## 🌲 About & Gameplay Loop

**Edge of Winter** is set in an archipelago of autumn islands on the brink of winter. Every world is deterministically generated from a seed so the same seed always creates the same islands, villages, harbors, and waterways.

### Core Progression
1. **Survive & Gather:** Chop wood, mine stone, harvest wheat, fish at harbors, hunt wildlife, cook food over village campfires, and craft arrows or upgraded tools and weapons (Axe, Sword, Bow).
2. **Sail the Archipelago:** Board boats at island harbors, trim your sail to the wind, trade with roaming merchant ships, and fend off pirate vessels on the open sea.
3. **Clear Threats & Liberate Villages:** Defeat the monsters threatening each island and deliver winter supplies to liberate its village.
4. **The Wandering Sage (Windstep Unlock):** Liberating your first island summons **The Wandering Sage**, who teaches you **Windstep** (`Shift` dodge/dash with invulnerability frames, partial-charge early dashes, Perfect Dodge refunds, and Wave Dash).
5. **Unseal Crimsonroot Isle:** Liberating distinct villages awards up to **3 Ancient Keys**. Bring them to the ancient stone portal on **Crimsonroot Isle** and insert the **3 Seals** one by one (`1/3` → `2/3` → `3/3`) to unlock the portal.
6. **Defeat Platanus:** Enter the unlocked portal solo or together with teammates in a shared live arena battle against **Platanus**, the multi-phase guardian of the Autumn Curse.

---

## 🖼️ Screenshots

| Boss fight: Platanus | Sailing the open sea |
|:---:|:---:|
| <img src="docs/images/boss-fight.png" alt="Boss fight" width="100%"> | <img src="docs/images/sailing.png" alt="Sailing" width="100%"> |

| Settlement: Merchant of Redwatch |
|:---:|
| <img src="docs/images/village.png" alt="Village" width="60%"> |

---

## ⚔️ Combat & Controls

| Input | Action | Details |
|---|---|---|
| `W` `A` `S` `D` / Arrow Keys | Move / Row & Steer | Walk on land; row and steer while sailing |
| `J` or `Space` | Sword Combo | 3-hit melee combo (`Dash + J` performs **Wave Dash** once Windstep is unlocked) |
| `Hold J` (≥ 0.4s, release) | Charged 360° Whirlwind | Slows movement while charging; unleashes a full circular cleave with heavy radial knockback |
| `K` | Crouch Cleave | Wide horizontal sword sweep |
| `F` | Kick / Board & Disembark | On land: interrupts enemy windups, stuns, and launches targets for **Wall-Slam** (+2 dmg) & **Bowling** (+1 dmg) impacts. At a harbor: board or leave your boat |
| `Right Click` or `L` | Parry & Riposte | Available from the start of the game; negates melee & Platanus arm slash damage, stuns attacking land monsters, and primes a **2x Riposte** on your next melee strike |
| `Shift` (or double-tap move) | Windstep Dodge | Unlocked via **The Wandering Sage** after your first liberated island. 8-way dodge with i-frames, early short dash at ≥ 25% charge, and **Perfect Dodge** 50% cooldown refund |
| `Left Click` | Bow & Arrows | Aim with cursor and shoot arrows in both overworld/naval combat and inside the **Platanus Boss Arena** |
| `E` / `Enter` | Interact / Advance Dialogue | Talk to villagers, gather resources, cook at campfires, fish, trade with merchants, place Ancient Seals, or enter the Boss Portal |
| `C` | Liberate Island | Claim/liberate the current island once its threats are cleared and supplies are ready |
| `R` | Raise / Lower Sail | Toggle sail while steering a boat (mouse aims sail angle to the wind) |
| `H` | Quick Eat | Quickly eat food to restore health |
| `I` / `Tab` | Inventory & Crafting | Manage resources, craft arrows/food, and upgrade weapons |
| `T` | Trade | Open player-to-player trade menu in multiplayer |
| `M` | World Map | Toggle zoomable/pannable archipelago map |
| `ESC` | Pause / Retreat | Opens Pause Menu (pauses simulation offline; keeps live server running online) or retreats from the boss arena |

---

## 🌐 Multiplayer & Co-op Guide

Multiplayer uses a **server-authoritative** architecture running a fixed 30 Hz world simulation:
- **Shared World & Threats:** Land monsters, naval pirate/merchant ships, wildlife, resources, and arrow launches are synchronized across players.
- **Shared Ancient Keys & Boss Fight:** Rescuing villages contributes to a shared 3-key pool and shared 3-seal portal progress. Once unlocked, players enter the live **Platanus** arena independently without force-teleporting teammates who stay in the overworld.
- **Live Online Pause:** Opening the Pause Menu online blocks your local input without freezing the world or other players.

### Option A — Embedded Host Game (Easiest, No Terminal Required)
1. Click **HOST GAME** on the main menu (works in both packaged releases and source runs).
2. Choose a **World Seed** and **Port** (default `5555`) and click **START SERVER**.
3. The Host panel shows your **LAN Address** (`<LAN-IP>:5555`) to share with friends, and automatically connects your local client so you can click **ENTER GAME**.

### Option B — Dedicated Standalone Server
```bash
python server.py --host 0.0.0.0 --port 5555 --seed 42
```

### Connecting or Switching to Offline Mode
Open **Settings** (from the Main Menu or Pause Menu) to configure **Server Address** and **Port**:
- Click **CONNECT / RECONNECT** to connect immediately and sync with the server without needing to restart.
- Click **PLAY OFFLINE / DISCONNECT** to disconnect (or stop your hosted server) and play singleplayer without erasing your saved server address.

### Playing Over LAN vs Internet
- **Same Wi-Fi / LAN:** Friends enter the host's LAN IP (shown in the Host panel) and port `5555` in **Settings**, then click **CONNECT**.
- **Over the Internet:** Either forward **TCP port `5555`** on the host's router to the host machine, or connect all players on a private mesh VPN such as **Tailscale** or **ZeroTier** and use the host's Tailscale/ZeroTier IP with port `5555`.

---

## ▶️ How to Play (Releases vs Source)

### Download Pre-Built Releases (Recommended)
1. Go to the repository's **Releases** page on GitHub.
2. Download the archive for your platform:
   - **Windows:** `EdgeOfWinter-windows-x64.zip` → extract and run `EdgeOfWinter\EdgeOfWinter.exe`
   - **macOS:** `EdgeOfWinter-macos.zip` → extract and open `EdgeOfWinter.app`
   - **Linux:** `EdgeOfWinter-linux-x64.tar.gz` → extract and run `./EdgeOfWinter/EdgeOfWinter`

### Run from Source
Requires **Python 3.10+** and `pip`.

```bash
# 1. Clone the repository
git clone https://github.com/meymenberk/Edge-of-Winter.git
cd Edge-of-Winter

# 2. Create and activate a virtual environment (recommended)
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1

# 3. Install dependencies
pip install -r requirements.txt

# 4. Launch the game
python main.py

# Optional: run a standalone multiplayer server
python server.py
```

---

## 📦 Building & Cutting a Release

### Local PyInstaller Build
```bash
pip install -r requirements.txt pyinstaller
pyinstaller --clean --noconfirm edge_of_winter.spec
```
Outputs are generated in `dist/EdgeOfWinter` (and `dist/EdgeOfWinter.app` on macOS). Build directories (`dist/`, `build/`) are ignored by Git.

### Automated Cross-Platform GitHub Releases
Pushing a version tag matching `v*` triggers [`.github/workflows/release.yml`](.github/workflows/release.yml), which builds Windows, Linux, and macOS binaries via PyInstaller and attaches all archives directly to the GitHub Release:

```bash
git tag v1.0.0
git push origin v1.0.0
```

You can also run test builds without creating a release via **Actions → Build & Release → Run workflow**.

---

## ⚙️ Configuration & Save Data

Bundled assets (`assets/` and `music/`) are read-only. Writable user files (`settings.json`, `savegame.json`, and automatic `.bak` / seed archive backups) are stored per platform:

| Environment | Location |
|---|---|
| **Packaged Windows** | `%APPDATA%\EdgeOfWinter\` |
| **Packaged macOS** | `~/Library/Application Support/EdgeOfWinter/` |
| **Packaged Linux** | `$XDG_DATA_HOME/EdgeOfWinter/` (or `~/.local/share/EdgeOfWinter/`) |
| **Source / Development** | Repository root directory |

You can override the writable data directory in any environment by setting `EDGE_OF_WINTER_DATA_DIR`.

---

## 🗂️ Project Structure

```text
Edge-of-Winter/
├── main.py                      # Game client, menus, rendering & embedded host UI
├── server.py                    # Authoritative 30 Hz TCP server & in-process ServerRunner
├── edge_of_winter.spec          # PyInstaller packaging spec (Windows, Linux, macOS)
├── requirements.txt             # Python dependencies
├── .github/workflows/
│   └── release.yml              # Cross-platform build & GitHub Release workflow
├── assets/                      # Sprites, tilesets, UI, Platanus sheets, menu music
├── music/                       # Gameplay music, ambience & combat SFX
├── modules/                     # Modular game systems (paths, worldgen, combat, boss, net, UI)
├── docs/                        # Architecture docs and screenshots
└── README.md
```

---

## 📚 Documentation

Detailed design notes are in the [`docs/`](docs/) folder:

| Document | Topic |
|---|---|
| [ASSET_STRUCTURE.md](docs/ASSET_STRUCTURE.md) | How game assets are organized |
| [MODULE_STRUCTURE.md](docs/MODULE_STRUCTURE.md) | Code modules and how they fit together |
| [WORLD_RENDERING.md](docs/WORLD_RENDERING.md) | How the world is drawn |
| [CHARACTER_ELEVATION.md](docs/CHARACTER_ELEVATION.md) | Character height on uneven terrain |
| [HUD_MAP_LEAVES.md](docs/HUD_MAP_LEAVES.md) | HUD, minimap and falling leaves |
| [TREANT_INTEGRATION.md](docs/TREANT_INTEGRATION.md) | Platanus encounter architecture and integration |

---

## 👥 Contributors

<table>
  <tr>
    <td align="center">
      <a href="https://github.com/meymenberk">
        <img src="https://github.com/meymenberk.png?size=100" width="100" alt="Eymen Berk"><br>
        <sub><b>Eymen Berk</b></sub><br>
        <sub>@meymenberk</sub>
      </a>
    </td>
    <td align="center">
      <a href="https://github.com/00TheHuman00">
        <img src="https://github.com/00TheHuman00.png?size=100" width="100" alt="İlker Zelyurt"><br>
        <sub><b>İlker Zelyurt</b></sub><br>
        <sub>@00TheHuman00</sub>
      </a>
    </td>
    <td align="center">
      <a href="https://github.com/cevherdonmez">
        <img src="https://github.com/cevherdonmez.png?size=100" width="100" alt="Cevher Dönmez"><br>
        <sub><b>Cevher Dönmez</b></sub><br>
        <sub>@cevherdonmez</sub>
      </a>
    </td>
    <td align="center">
      <a href="https://github.com/MrAaz0">
        <img src="https://github.com/MrAaz0.png?size=100" width="100" alt="Arda Zelyurt"><br>
        <sub><b>Arda Zelyurt</b></sub><br>
        <sub>@MrAaz0</sub>
      </a>
    </td>
  </tr>
</table>

---

<div align="center">

*Made with 🍂 and Python.*

</div>
