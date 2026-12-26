"""ASGI entrypoint for the brass-web container."""

from .app import create_app

app = create_app()
