"""essdive-mcp package for querying ESS-DIVE API."""

from importlib.metadata import PackageNotFoundError, version

try:
    # pyproject.toml is the one place the version is set.
    __version__ = version("essdive-mcp")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"