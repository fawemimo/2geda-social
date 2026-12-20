import os

bind = '0.0.0.0:8000'  # Bind to a specific address and port
workers = 2            # Number of worker processes
worker_class = "gthread"  # docker-compose overrides this with -k uvicorn.workers.UvicornWorker
accesslog = '-'        # Log access requests
errorlog = '-'         # Log errors
loglevel = 'info'
wsgi_app = 'core.wsgi:application'

# Large uploads (music, video) over slow mobile links take far longer than the
# 30 s default; a worker killed mid-upload drops the connection, which the app
# reports as "no internet connection". Keep these >= nginx's proxy timeouts.
timeout = int(os.getenv("GUNICORN_TIMEOUT", "300"))
graceful_timeout = int(os.getenv("GUNICORN_GRACEFUL_TIMEOUT", "60"))
# Longer than nginx's upstream keepalive so gunicorn never closes first.
keepalive = int(os.getenv("GUNICORN_KEEPALIVE", "75"))
