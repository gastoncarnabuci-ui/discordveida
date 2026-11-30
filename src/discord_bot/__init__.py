"""Discord bot with a sarcastic but accuracy-focused Spanish persona."""

try:
    from .bot import main
    __all__ = ["main"]
except ModuleNotFoundError:
    __all__ = []
