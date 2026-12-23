from __future__ import annotations

__all__ = ["app", "create_app", "create_marketguard_hub_app", "MarketGuardHubSettings"]


def __getattr__(name: str):
    if name == "MarketGuardHubSettings":
        from .config import MarketGuardHubSettings

        return MarketGuardHubSettings
    if name in {"app", "create_app", "create_marketguard_hub_app"}:
        from .main import create_app, create_marketguard_hub_app

        if name == "app":
            return create_marketguard_hub_app()
        return create_app if name == "create_app" else create_marketguard_hub_app
    raise AttributeError(name)
