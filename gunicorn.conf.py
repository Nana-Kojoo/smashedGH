# Gunicorn settings (loaded automatically by `gunicorn app:app`).
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
# One process (SQLite works best with a single writer) with several threads, so a slow
# Paystack call or the payment page's status checks never block other customers.
workers = int(os.environ.get("WEB_CONCURRENCY", "1"))
threads = int(os.environ.get("GUNICORN_THREADS", "8"))
timeout = 60
accesslog = "-"
