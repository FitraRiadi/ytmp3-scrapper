from django.apps import AppConfig

import sys


class ApiConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "api"

    def ready(self):
        # siapkan worker konversi (idempotent)
        from api import jobs, ytdlp

        jobs.bootstrap()

        # Cek versi yt-dlp saat server start: modul yang sudah di-import tidak
        # bisa diganti di tengah jalan, jadi pembaruan harus terjadi di sini.
        serving = (
            "runserver" in sys.argv
            or any(tag in sys.argv[0] for tag in ("wsgi", "asgi", "gunicorn", "uvicorn"))
        )
        if serving:
            ytdlp.startup_check()
