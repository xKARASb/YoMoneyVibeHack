"""ASGI entry for the one app: python3 -m uvicorn ranshe.asgi:app"""

import os

from ranshe.app import create_app

app = create_app(os.environ.get("RANSHE_DB", "ranshe.sqlite"))
