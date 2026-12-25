"""Central bundled-resource and writable user-data path resolution.

Read-only assets resolve via ``resource_path(...)`` from either the repository
root (normal Python execution) or ``sys._MEIPASS`` (PyInstaller frozen builds).
Writable user files (``settings.json``, ``savegame.json`` and save backups)
resolve via ``user_data_dir()`` to an OS-standard application data folder when
frozen, while staying in the repository root during unfrozen development unless
``EDGE_OF_WINTER_DATA_DIR`` is set.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

APP_DATA_DIR_NAME = "EdgeOfWinter"
DATA_DIR_ENV_VAR = "EDGE_OF_WINTER_DATA_DIR"

_SOURCE_ROOT = Path(__file__).resolve().parent.parent


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller frozen bundle."""
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def bundle_root() -> Path:
    """Return the root directory containing read-only bundled project assets."""
    if is_frozen():
        return Path(sys._MEIPASS).resolve()
    return _SOURCE_ROOT


def resource_path(*parts: str | Path) -> Path:
    """Resolve a read-only bundled asset path for both source and frozen runs."""
    base = bundle_root()
    return base.joinpath(*parts) if parts else base


def user_data_dir(app_name: str = APP_DATA_DIR_NAME, *, create: bool = True) -> Path:
    """Return the writable directory for settings, saves and backups.

    - If ``EDGE_OF_WINTER_DATA_DIR`` is set, always use that directory.
    - When running frozen (PyInstaller), use the platform's standard user data
      directory (``%APPDATA%`` on Windows, ``~/Library/Application Support`` on
      macOS, ``$XDG_DATA_HOME`` or ``~/.local/share`` on Linux).
    - When running unfrozen from source, keep using the repository root so
      existing development workflows and local saves remain unchanged.
    """
    override = os.environ.get(DATA_DIR_ENV_VAR, "").strip()
    if override:
        target = Path(override).expanduser().resolve()
    elif is_frozen():
        if sys.platform == "win32":
            base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        elif sys.platform == "darwin":
            base = Path.home() / "Library" / "Application Support"
        else:
            xdg = os.environ.get("XDG_DATA_HOME", "").strip()
            base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
        target = base / app_name
    else:
        target = _SOURCE_ROOT

    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


# Backwards-compatible alias for bundled read-only project root.
PROJECT_ROOT = bundle_root()
ASSETS_DIR = resource_path("assets")
MUSIC_DIR = resource_path("music")

MAIN_MENU_BACKGROUND_ASSET = resource_path("assets", "backgrounds", "main_menu", "bg.jpeg")
PLAYER_CHARACTER_DIR = resource_path("assets", "characters", "player")
PLAYER_CHARACTER_ASSET = resource_path("assets", "characters", "player", "manchar.jpeg")
VILLAGER_ATLAS_ASSET = resource_path("assets", "characters", "villagers", "villager.png")
MENU_CHARACTER_ASSET = resource_path("assets", "characters", "player", "menu_character_preview.png")
MENU_BUTTONS_ASSET = resource_path("assets", "ui", "menus", "main_menu_buttons.png")
# Optional: the menu falls back to the text title / silence when these are absent.
GAME_LOGO_ASSET = resource_path("assets", "ui", "menus", "edge_of_winter_logo.png")
MENU_MUSIC_ASSET = resource_path("assets", "audio", "music", "main_menu.wav")
HAIR_SKIN_ASSET = resource_path("assets", "ui", "character_customization", "hair_and_skin_options.png")
CLOTHING_ASSET = resource_path("assets", "ui", "character_customization", "clothing_options.png")
OVERWORLD_TILESET_ASSET = resource_path("assets", "terrain", "overworld", "Fall Tile Set.png")
PLATANUS_ASSET_DIR = resource_path("assets", "bosses", "platanus")
SAILBOAT_HULL_ASSET = resource_path("assets", "vehicles", "sailboat_hull.png")


def require_asset(path: Path) -> Path:
    """Return one explicit runtime asset or fail without selecting a fallback."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Required game asset not found: {path}")
    return path
