"""Downloader cuaca NOAA GFS via NOMADS filter CGI (GRIB2)."""

import os
import tempfile
from datetime import datetime, timedelta

import requests

from .cancel import (
    DownloadCancelled,
    check_cancel,
    read_response,
    register_response,
    unregister_response,
)
from ..params import GFS_ARCHIVE_URL, GFS_BASE_URL, GFS_WAVE_URL, WEATHER_PARAMS

_LEVEL_NAMES = {
    "surface": "surface",
    "2_m_above_ground": "2 m above ground",
    "mean_sea_level": "mean sea level",
    "entire_atmosphere": "entire atmosphere",
}


class GFSDownloader:
    def __init__(self, output_dir=None):
        self.output_dir = output_dir or tempfile.mkdtemp()

    @staticmethod
    def _build_request(weather_key, date_str, bbox):
        cfg = WEATHER_PARAMS.get(weather_key)
        if not cfg:
            return None, None
        cycle = "00"
        hour = cfg.get("forecast_hour", "000")
        if cfg["endpoint"] == "wave":
            url = GFS_WAVE_URL
            file_name = f"gfswave.t{cycle}z.global.0p25.f{hour}.grib2"
            dir_path = f"/gfs.{date_str}/{cycle}/wave/gridded"
        else:
            url = GFS_BASE_URL
            file_name = f"gfs.t{cycle}z.pgrb2.0p25.f{hour}"
            dir_path = f"/gfs.{date_str}/{cycle}/atmos"

        west, south, east, north = bbox
        params = {
            "file": file_name,
            "dir": dir_path,
            f"lev_{cfg['level']}": "on",
            "subregion": "",
            "leftlon": str(west),
            "rightlon": str(east),
            "toplat": str(north),
            "bottomlat": str(south),
        }
        for key in cfg["keys"]:
            params[f"var_{key}"] = "on"
        return url, params

    @staticmethod
    def _archive_key(weather_key, date_str, cfg):
        root = f"gfs.{date_str}/00"
        hour = cfg.get("forecast_hour", "000")
        if cfg["endpoint"] == "wave":
            return (f"{root}/wave/gridded/"
                    f"gfswave.t00z.global.0p25.f{hour}.grib2")
        return f"{root}/atmos/gfs.t00z.pgrb2.0p25.f{hour}"

    @staticmethod
    def _cancel_check(cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            return True
        return False

    @staticmethod
    def _read(url, timeout, cancel_event, **kwargs):
        check_cancel(cancel_event)
        response = requests.get(url, stream=True, timeout=timeout, **kwargs)
        register_response(response)
        try:
            response.raise_for_status()
            return read_response(response, cancel_event)
        finally:
            unregister_response(response)
            response.close()

    def _download_archive(self, weather_key, date_str, cfg, output_file,
                          cancel_event=None):
        """Ambil pesan GRIB2 yang diperlukan dari arsip NOAA (AWS S3).

        Arsip tidak menyediakan filter wilayah seperti NOMADS, tetapi file
        indeks ``.idx`` berisi offset tiap pesan. Hanya pesan variabel yang
        diminta yang diunduh memakai HTTP Range, sehingga ukurannya tetap kecil.
        """
        key = self._archive_key(weather_key, date_str, cfg)
        url = f"{GFS_ARCHIVE_URL}/{key}"
        idx_text = self._read(url + ".idx", 90, cancel_event).decode(
            "utf-8", "replace")

        wanted = set(cfg["keys"])
        level = _LEVEL_NAMES.get(cfg.get("level", ""), cfg.get("level", ""))
        messages = []
        seen = set()
        for line in idx_text.splitlines():
            parts = line.strip().split(":")
            if len(parts) < 5 or not parts[1].strip().isdigit():
                continue
            variable = parts[3].strip()
            message_level = parts[4].strip().lower()
            if variable not in wanted or variable in seen:
                continue
            if level and not message_level.startswith(level.lower()):
                continue
            messages.append(int(parts[1].strip()))
            seen.add(variable)
        if not messages:
            return False

        head = requests.head(url, timeout=90, allow_redirects=True)
        head.raise_for_status()
        total = int(head.headers.get("Content-Length", "0"))
        offsets = []
        for line in idx_text.splitlines():
            parts = line.strip().split(":")
            if len(parts) > 1 and parts[1].strip().isdigit():
                offsets.append(int(parts[1].strip()))
        offsets.sort()

        chunks = []
        for start in sorted(messages):
            if self._cancel_check(cancel_event):
                return False
            following = [o for o in offsets if o > start]
            end = following[0] if following else total
            if end <= start:
                continue
            payload = self._read(
                url, 180, cancel_event,
                headers={"Range": f"bytes={start}-{end - 1}"})
            if payload[:4] != b"GRIB" or len(payload) < 100:
                return False
            chunks.append(payload)

        if not chunks:
            return False
        with open(output_file, "wb") as handle:
            handle.write(b"".join(chunks))
        return True

    def download_data(self, weather_key, start_date, end_date, bbox=None,
                      progress_callback=None, cancel_event=None):
        cfg = WEATHER_PARAMS.get(weather_key)
        if not cfg:
            return {"error": f"Parameter cuaca tidak dikenal: {weather_key}"}

        if bbox is None:
            bbox = (95.0, -11.0, 141.0, 6.0)

        try:
            start = datetime.strptime(start_date, "%Y-%m-%d")
            end = datetime.strptime(end_date, "%Y-%m-%d")
        except ValueError:
            return {"error": "Format tanggal harus YYYY-MM-DD"}

        dates = []
        current = start
        while current <= end:
            dates.append(current)
            current += timedelta(days=1)

        downloaded_files = []
        errors = []
        total = max(len(dates), 1)

        sources = []
        for i, dt in enumerate(dates):
            if self._cancel_check(cancel_event):
                break
            date_str = dt.strftime("%Y%m%d")
            day_label = dt.strftime("%Y-%m-%d")
            if progress_callback:
                progress_callback(
                    int(i / total * 100),
                    f"Mengunduh {cfg['label']} {day_label}...",
                )

            url, params = self._build_request(weather_key, date_str, bbox)
            output_file = os.path.join(
                self.output_dir,
                f"noaa_gfs_{weather_key}_{date_str}.grib2",
            )

            ok = False
            source = None
            nomads_error = None
            try:
                check_cancel(cancel_event)
                resp = requests.get(url, params=params, stream=True, timeout=180)
                register_response(resp)
                try:
                    status = resp.status_code
                    payload = read_response(resp, cancel_event) \
                        if status == 200 else b""
                finally:
                    unregister_response(resp)
                    resp.close()
                if status == 200 and payload[:4] == b"GRIB" \
                        and len(payload) > 100:
                    with open(output_file, "wb") as f:
                        f.write(payload)
                    ok, source = True, "NOMADS"
                else:
                    nomads_error = f"HTTP {status}"
            except DownloadCancelled:
                raise
            except Exception as exc:
                nomads_error = str(exc)[:100]

            if not ok and not self._cancel_check(cancel_event):
                if progress_callback:
                    progress_callback(
                        int((i + 0.5) / total * 100),
                        f"{day_label}: NOMADS tidak menyediakan, "
                        f"mencoba arsip NOAA AWS...",
                    )
                try:
                    ok = self._download_archive(
                        weather_key, date_str, cfg, output_file,
                        cancel_event=cancel_event)
                    if ok:
                        source = "arsip NOAA AWS"
                except DownloadCancelled:
                    raise
                except Exception as e:
                    errors.append(f"{day_label}: arsip gagal ({str(e)[:100]})")

            if ok:
                downloaded_files.append(output_file)
                sources.append(source)
            elif not any(e.startswith(f"{day_label}: arsip gagal") for e in errors):
                detail = nomads_error or "data tidak tersedia"
                errors.append(f"{day_label}: {detail} (NOMADS/arsip NOAA)")

        if self._cancel_check(cancel_event):
            return {
                "files": downloaded_files,
                "weather_key": weather_key,
                "label": cfg["label"],
                "sym": cfg.get("sym"),
                "errors": errors,
                "cancelled": True,
            }

        if progress_callback:
            progress_callback(100, f"{cfg['label']} selesai ({len(downloaded_files)} file)")

        if not downloaded_files:
            return {"error": f"Tidak ada data {cfg['label']} yang tersedia. "
                             + "; ".join(errors[:3])}

        return {
            "files": downloaded_files,
            "weather_key": weather_key,
            "label": cfg["label"],
            "sym": cfg.get("sym"),
            "errors": errors,
            "source": sources[-1] if sources else None,
        }

    def download_selected(self, selected_keys, start_date, end_date, bbox=None,
                          progress_callback=None, cancel_event=None):
        results = {}
        total = max(len(selected_keys), 1)
        for i, key in enumerate(selected_keys):
            if self._cancel_check(cancel_event):
                break
            if progress_callback:
                progress_callback(
                    int(i / total * 100),
                    f"Mengunduh {WEATHER_PARAMS.get(key, {}).get('label', key)} "
                    f"({i + 1}/{total})...",
                )
            results[key] = self.download_data(
                key, start_date, end_date, bbox,
                cancel_event=cancel_event)
        return results
