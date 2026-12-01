"""Native Codex @personal plugin installer and uninstaller."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Optional

from . import MARKETPLACE_NAME, PLUGIN_NAME, __version__
from .toml_edit import (
    default_codex_dir,
    default_config_path,
    remove_section,
    upsert_section_keys,
    write_config_safely,
)


def default_agents_plugins_dir() -> Path:
    return Path.home() / ".agents" / "plugins"


def _copy_plugin_tree(src_root: Path, dst_root: Path) -> None:
    if src_root.resolve() == dst_root.resolve():
        return
    if dst_root.exists():
        shutil.rmtree(dst_root)
    dst_root.mkdir(parents=True, exist_ok=True)
    for rel in (".codex-plugin", "skills", "scripts", "assets"):
        s = src_root / rel
        if s.exists():
            shutil.copytree(
                s,
                dst_root / rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache"),
            )
    for doc in ("README.md", "CHANGELOG.md", "LICENSE"):
        f = src_root / doc
        if f.exists():
            shutil.copy2(f, dst_root / doc)


def _upsert_marketplace(marketplace_json: Path, plugin_name: str = PLUGIN_NAME) -> None:
    marketplace_json.parent.mkdir(parents=True, exist_ok=True)
    if marketplace_json.exists():
        data = json.loads(marketplace_json.read_text(encoding="utf-8"))
    else:
        data = {
            "name": MARKETPLACE_NAME,
            "interface": {"displayName": "Personal"},
            "plugins": [],
        }

    plugins = data.setdefault("plugins", [])
    entry = {
        "name": plugin_name,
        "source": {
            "source": "local",
            "path": f"./plugins/{plugin_name}",
        },
        "policy": {
            "installation": "AVAILABLE",
            "authentication": "ON_INSTALL",
        },
        "category": "Developer Tools",
    }

    replaced = False
    for idx, item in enumerate(plugins):
        if isinstance(item, dict) and item.get("name") == plugin_name:
            plugins[idx] = entry
            replaced = True
            break
    if not replaced:
        plugins.append(entry)

    marketplace_json.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _remove_from_marketplace(marketplace_json: Path, plugin_name: str = PLUGIN_NAME) -> bool:
    if not marketplace_json.exists():
        return False
    data = json.loads(marketplace_json.read_text(encoding="utf-8"))
    plugins = data.get("plugins") or []
    new_plugins = [p for p in plugins if not (isinstance(p, dict) and p.get("name") == plugin_name)]
    if len(new_plugins) == len(plugins):
        return False
    data["plugins"] = new_plugins
    marketplace_json.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def install_plugin(
    source_root: Path,
    *,
    agents_plugins_dir: Optional[Path] = None,
    codex_dir: Optional[Path] = None,
    enable_in_config: bool = True,
) -> dict:
    """Install codex-memory-guard into ~/.agents/plugins, ~/.codex/plugins/cache, and ~/.codex/config.toml."""
    agents_dir = agents_plugins_dir or default_agents_plugins_dir()
    c_dir = codex_dir or default_codex_dir()
    cfg_path = c_dir / "config.toml"

    local_plugin_dst = agents_dir / "plugins" / PLUGIN_NAME
    cache_plugin_dst = c_dir / "plugins" / "cache" / MARKETPLACE_NAME / PLUGIN_NAME / __version__
    marketplace_file = agents_dir / "marketplace.json"

    _copy_plugin_tree(source_root, local_plugin_dst)
    _copy_plugin_tree(source_root, cache_plugin_dst)
    _upsert_marketplace(marketplace_file, PLUGIN_NAME)

    backup_path = ""
    if enable_in_config:
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
        updated = upsert_section_keys(
            existing,
            ["plugins", f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"],
            {"enabled": True},
        )
        if updated != existing:
            bak = write_config_safely(cfg_path, updated, create_backup=True)
            if bak:
                backup_path = str(bak)

    return {
        "installed": True,
        "plugin": f"{PLUGIN_NAME}@{MARKETPLACE_NAME}",
        "version": __version__,
        "agents_plugin_dir": str(local_plugin_dst),
        "codex_cache_dir": str(cache_plugin_dst),
        "marketplace_file": str(marketplace_file),
        "config_path": str(cfg_path),
        "enabled_in_config": enable_in_config,
        "config_backup": backup_path,
    }


def uninstall_plugin(
    *,
    agents_plugins_dir: Optional[Path] = None,
    codex_dir: Optional[Path] = None,
) -> dict:
    """Cleanly remove codex-memory-guard from ~/.agents/plugins, ~/.codex/plugins/cache, and ~/.codex/config.toml."""
    agents_dir = agents_plugins_dir or default_agents_plugins_dir()
    c_dir = codex_dir or default_codex_dir()
    cfg_path = c_dir / "config.toml"

    removed_paths = []
    for p in (
        agents_dir / "plugins" / PLUGIN_NAME,
        c_dir / "plugins" / "cache" / MARKETPLACE_NAME / PLUGIN_NAME,
    ):
        if p.exists():
            shutil.rmtree(p)
            removed_paths.append(str(p))

    marketplace_updated = _remove_from_marketplace(agents_dir / "marketplace.json", PLUGIN_NAME)

    backup_path = ""
    if cfg_path.exists():
        text = cfg_path.read_text(encoding="utf-8")
        new_text = remove_section(text, ["plugins", f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"])
        if new_text != text:
            bak = write_config_safely(cfg_path, new_text, create_backup=True)
            if bak:
                backup_path = str(bak)

    return {
        "uninstalled": True,
        "plugin": f"{PLUGIN_NAME}@{MARKETPLACE_NAME}",
        "removed_paths": removed_paths,
        "marketplace_updated": marketplace_updated,
        "config_backup": backup_path,
    }
