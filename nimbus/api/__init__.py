"""HTTP applications for the support agent and domain service."""

__all__ = ["app", "create_app", "load_config", "main"]


def __getattr__(name):
    # Keep agent configuration loading independent of the domain service.
    if name in __all__:
        from . import agent_app

        return getattr(agent_app, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
