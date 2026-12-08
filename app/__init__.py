from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("brass-section")
except PackageNotFoundError:  # pragma: no cover - only when running uninstalled
    __version__ = "0.0.0"
