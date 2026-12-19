"""Entry point for gunicorn:  gunicorn 'chanakya.wsgi:app'  (data folder from CHANAKYA_DATA_DIR)."""
from .web import create_app

app = create_app()
