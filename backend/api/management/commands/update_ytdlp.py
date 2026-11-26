from django.conf import settings
from django.core.management.base import BaseCommand

from api import ytdlp


class Command(BaseCommand):
    help = "Perbarui yt-dlp (paket in-process + binary bin/)"

    def handle(self, *args, **options):
        ok, detail = ytdlp.update_module()
        if ok:
            self.stdout.write(self.style.SUCCESS(f"modul yt-dlp: {detail or 'diperbarui'}"))
        else:
            self.stdout.write(self.style.ERROR(f"modul yt-dlp gagal diperbarui: {detail}"))

        path = ytdlp.ensure_ytdlp(force=True)
        self.stdout.write(self.style.SUCCESS(f"binary yt-dlp tersimpan di {path}"))
        self.stdout.write(f"versi: {ytdlp.version() or 'tidak diketahui'}")
        ffmpeg = ytdlp.find_ffmpeg()
        self.stdout.write(f"ffmpeg: {ffmpeg or 'TIDAK DITEMUKAN (install: winget install Gyan.FFmpeg)'}")
        self.stdout.write(f"download dir: {settings.DOWNLOAD_DIR}")
        self.stdout.write("restart server agar versi modul baru dipakai.")
