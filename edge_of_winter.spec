# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for Edge of Winter (Windows, Linux, macOS)."""

import sys
from PyInstaller.utils.hooks import collect_data_files

block_cipher = None

datas = [
    ("assets", "assets"),
    ("music", "music"),
] + collect_data_files("pygame")

hiddenimports = [
    "server",
    "modules",
    "modules.audio_manager",
    "modules.autumn_leaves",
    "modules.character_animation",
    "modules.display",
    "modules.economy",
    "modules.elevation",
    "modules.game_ui",
    "modules.gameplay_systems",
    "modules.localization",
    "modules.multiplayer",
    "modules.paths",
    "modules.pixel_sprites",
    "modules.progression",
    "modules.save_game",
    "modules.settings",
    "modules.terrain_render",
    "modules.treant_boss",
    "modules.worldgen",
    "pygame._sdl2",
    "pygame._sdl2.video",
    "pygame.surfarray",
    "numpy",
]

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tkinter", "unittest"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="EdgeOfWinter",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="EdgeOfWinter",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="EdgeOfWinter.app",
        bundle_identifier="com.edgeofwinter.game",
        info_plist={
            "NSHighResolutionCapable": True,
            "CFBundleName": "Edge of Winter",
            "CFBundleDisplayName": "Edge of Winter",
            "CFBundleShortVersionString": "1.0.0",
        },
    )
