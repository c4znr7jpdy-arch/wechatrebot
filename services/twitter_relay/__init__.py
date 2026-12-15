"""Lightweight, stateless-auth Twitter relay service for paid WeChatReBot licenses."""
from __future__ import annotations

__all__ = ["create_app"]


def create_app(*args, **kwargs):
    from .app import create_app as _create_app

    return _create_app(*args, **kwargs)
