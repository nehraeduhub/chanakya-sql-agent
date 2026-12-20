"""Entry point for gunicorn:  gunicorn 'sutra.wsgi:app'  (data folder from SUTRA_DATA_DIR)."""
from .web import create_app

app = create_app()
