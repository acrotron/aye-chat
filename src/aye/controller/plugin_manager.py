import importlib.util
import sys
from pathlib import Path
from typing import Dict, List, Optional, Any
from rich import print as rprint
from aye.plugins.plugin_base import Plugin
from aye.model.auth import get_user_config

def _is_debug():
    return get_user_config("debug", "off").lower() == "on"

class PluginManager:
    def __init__(self, tier: str = "free", verbose: bool = False) -> None:
        self.tier = tier
        self.verbose = verbose
        self.registry: Dict[str, List[Plugin]] = {}
        self.failed_plugins: Dict[str, str] = {}  # plugin name -> error message

        if _is_debug():
            rprint(f"[bold yellow]Plugin Manager initialized with tier: {self.tier}[/]")

    def _load(self, file: Path):
        try:
            module_name = f"aye.plugins.{file.stem}"
            spec = importlib.util.spec_from_file_location(module_name, file)
            if not spec or not spec.loader:
                return

            mod = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = mod
            spec.loader.exec_module(mod)

            for n, m in vars(mod).items():
                if isinstance(m, type) and issubclass(m, Plugin) and m is not Plugin:
                    plug = m()
                    if self._allowed(plug.premium):
                        plug.init({"verbose": self.verbose, "debug": _is_debug()})
                        self.registry.setdefault(plug.name, []).append(plug)
        except Exception as e:
            self.failed_plugins[file.stem] = str(e)
            if self.verbose:
                rprint(f"[red]Failed to load plugin {file.name}: {e}[/]")

    def _allowed(self, plugin_tier: str) -> bool:
        # For now, all plugins are allowed
        return True

    def discover(self) -> None:
        # Plugins are now packaged, so we discover them relative to this file.
        plugin_dir = Path(__file__).parent.parent / "plugins"
        if not plugin_dir.is_dir():
            if self.verbose:
                rprint(f"[yellow]Plugin directory not found: {plugin_dir}[/]")
            return

        for f in plugin_dir.glob("*.py"):
            if f.name.startswith("__") or f.name == "plugin_base.py":
                continue
            self._load(f)

        if self.registry and self.verbose:
            plugins = ", ".join(self.registry.keys())
            rprint(f"[bold cyan]Plugins loaded: {plugins}[/]")

        if self.failed_plugins:
            failed = ", ".join(self.failed_plugins.keys())
            rprint(f"[bold red]Plugins not loaded: {failed}[/]")

    def all(self) -> List[Plugin]:
        return [plug for plugins in self.registry.values() for plug in plugins]

    def handle_command(self, command_name: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Let plugins handle a command, return the first non-None response."""
        params = params or {}
        for plugin in self.all():
            response = plugin.on_command(command_name, params)
            if response is not None:
                return response
        return None
