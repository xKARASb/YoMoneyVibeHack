"""ASGI entry for the one app: python3 -m uvicorn ranshe.asgi:app"""


from ranshe.app import create_app

from ranshe.config import server_env

settings = server_env()
app = create_app(settings.get("RANSHE_DB", "ranshe.sqlite"), env=settings)
