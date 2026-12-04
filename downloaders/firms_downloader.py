"""Downloader hotspot kebakaran NASA FIRMS (area CSV API)."""

import csv
import io
import os
import tempfile
from datetime import datetime, timedelta

from .cancel import (
    DownloadCancelled,
    check_cancel,
    read_response,
    register_response,
    unregister_response,
)
from ..params import FIRMS_BASE_URL, FIRMS_SOURCES, INDONESIA_BBOX


class FIRMSDownloader:
    def __init__(self, map_key=None, output_dir=None):
        self.map_key = map_key
        self.output_dir = output_dir or tempfile.mkdtemp()

    def download_hotspot(self, area_coords=None, day_range=1, source="VIIRS_SNPP_NRT",
                         date=None, progress_callback=None, cancel_event=None):
        import requests

        check_cancel(cancel_event)
        if not self.map_key:
            return {
                "error": "NASA FIRMS MAP_KEY belum dikonfigurasi!\n\n"
                         "Cara mendapatkan MAP_KEY:\n"
                         "1. Buka https://firms.modaps.eosdis.nasa.gov/api/map_key\n"
                         "2. Daftar atau login\n"
                         "3. Generate MAP_KEY\n"
                         "4. Masukkan melalui menu Pantau Langit > Pengaturan API"
            }

        if area_coords is None:
            area_coords = INDONESIA_BBOX

        area_str = ",".join(str(c) for c in area_coords)

        if date:
            url = f"{FIRMS_BASE_URL}/csv/{self.map_key}/{source}/{area_str}/{day_range}/{date}"
        else:
            url = f"{FIRMS_BASE_URL}/csv/{self.map_key}/{source}/{area_str}/{day_range}"

        try:
            if progress_callback:
                progress_callback(10, "Menghubungi NASA FIRMS API...")

            response = requests.get(url, stream=True, timeout=180)
            register_response(response)
            try:
                if response.status_code == 400:
                    return {"error": f"Permintaan tidak valid: "
                                     f"{response.text[:200]} "
                                     f"(rentang hari FIRMS NRT: 1-5)"}
                if response.status_code == 401:
                    return {"error": "MAP_KEY tidak valid. Silakan periksa "
                                     "MAP_KEY Anda."}
                if response.status_code == 429:
                    return {"error": "Batas request tercapai. Tunggu 10 menit "
                                     "dan coba lagi."}
                if response.status_code == 500:
                    return {"error": "Server FIRMS sedang bermasalah. Coba lagi nanti."}
                response.raise_for_status()

                if progress_callback:
                    progress_callback(50, "Memproses data hotspot...")

                csv_text = read_response(response, cancel_event).decode(
                    "utf-8", "replace")
            finally:
                unregister_response(response)
                response.close()

            reader = csv.DictReader(io.StringIO(csv_text))
            hotspots = []
            for row in reader:
                check_cancel(cancel_event)
                try:
                    hotspots.append({
                        "lat": float(row.get("latitude", 0)),
                        "lng": float(row.get("longitude", 0)),
                        "brightness": float(row.get("brightness", 0) or 0),
                        "frp": float(row.get("frp", 0) or 0),
                        "confidence": row.get("confidence", ""),
                        "acq_date": row.get("acq_date", ""),
                        "acq_time": row.get("acq_time", ""),
                        "satellite": row.get("satellite", ""),
                        "daynight": row.get("daynight", ""),
                    })
                except (ValueError, TypeError):
                    continue

            if progress_callback:
                progress_callback(80, f"Ditemukan {len(hotspots)} hotspot...")

            stamp = date or "latest"
            output_file = os.path.join(
                self.output_dir,
                f"hotspot_{source}_{stamp}.csv",
            )
            with open(output_file, "w", newline="", encoding="utf-8") as f:
                f.write(csv_text)

            if progress_callback:
                progress_callback(100, f"Download hotspot selesai ({len(hotspots)} titik)")

            return {
                "file": output_file,
                "hotspots": hotspots,
                "count": len(hotspots),
                "csv_text": csv_text,
            }
        except DownloadCancelled:
            raise
        except requests.exceptions.ConnectionError:
            return {"error": "Gagal terhubung ke server FIRMS. Periksa koneksi internet Anda."}
        except requests.exceptions.Timeout:
            return {"error": "Koneksi timeout. Periksa koneksi internet Anda."}
        except Exception as e:
            return {"error": f"Gagal mengunduh hotspot: {str(e)[:300]}"}

    def download_hotspot_range(self, area_coords=None, start_date=None,
                               end_date=None, source="VIIRS_SNPP_NRT",
                               progress_callback=None, cancel_event=None):
        check_cancel(cancel_event)
        if not start_date or not end_date:
            return {"error": "Tanggal mulai dan tanggal akhir harus diisi."}

        try:
            current = datetime.strptime(start_date, "%Y-%m-%d")
            last = datetime.strptime(end_date, "%Y-%m-%d")
        except ValueError:
            return {"error": "Format tanggal harus YYYY-MM-DD."}

        if current > last:
            return {"error": "Tanggal mulai harus sebelum tanggal akhir."}

        all_hotspots = []
        csv_texts = []
        chunk_index = 0
        while current <= last:
            check_cancel(cancel_event)
            span = min(5, (last - current).days + 1)
            date_str = current.strftime("%Y-%m-%d")
            if progress_callback:
                progress_callback(
                    10 + int(chunk_index * 70 / max(1, (last - current).days + 1)),
                    f"Mengunduh hotspot {date_str} ({span} hari)...")
            result = self.download_hotspot(
                area_coords=area_coords, day_range=span, source=source,
                date=date_str, progress_callback=None,
                cancel_event=cancel_event)
            if "error" in result:
                return result
            csv_texts.append(result.get("csv_text") or "")
            all_hotspots.extend(result.get("hotspots") or [])
            current += timedelta(days=span)
            chunk_index += 1

        header = ""
        rows = []
        for text in csv_texts:
            lines = [line for line in text.splitlines() if line.strip()]
            if not lines:
                continue
            if not header:
                header = lines[0]
            rows.extend(lines[1:])

        os.makedirs(self.output_dir, exist_ok=True)
        output_file = os.path.join(
            self.output_dir, f"hotspot_{source}_{start_date}_{end_date}.csv")
        with open(output_file, "w", newline="", encoding="utf-8") as f:
            if header:
                f.write(header + "\n")
            for row in rows:
                f.write(row + "\n")

        if progress_callback:
            progress_callback(100, f"Hotspot selesai ({len(all_hotspots)} titik)")
        return {
            "file": output_file,
            "hotspots": all_hotspots,
            "count": len(all_hotspots),
        }

    @staticmethod
    def source_list():
        """Daftar (id, label) sumber FIRMS untuk UI."""
        return [(v[0], v[1]) for v in FIRMS_SOURCES.values()
                if v[0] != "VIIRS_SNPP_NRT"]
