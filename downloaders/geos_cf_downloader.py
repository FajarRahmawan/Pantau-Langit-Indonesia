import logging
import math
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

from .cancel import (
    DownloadCancelled,
    check_cancel,
    get_text,
    register_response,
    unregister_response,
)

BASE_AQC = (
    "https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/ana/"
    "aqc_tavg_1hr_glo_L1440x721_slv"
)
BASE_CHM = (
    "https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/ana/"
    "chm_tavg_1hr_glo_L1440x721_slv"
)
PORTAL_BASE = "https://portal.nccs.nasa.gov/datashare/gmao/geos-cf/v2/ana"
TIMEOUT = 180
OPENDAP_TIMEOUT = 60
PORTAL_TIMEOUT = 120
PORTAL_CONNECTIONS = 4
PORTAL_PARALLEL_DOWN_SECONDS = 600
PORTAL_RETRY_DELAYS = (5, 15, 30)
OPENDAP_DOWN_SECONDS = 300
OPENDAP_DNS_DOWN_SECONDS = 60
CACHE_DIR = os.path.join(tempfile.gettempdir(), "pantau_langit_geoscf")
TIME_CACHE = {}
OPENDAP_DOWN_UNTIL = 0.0
PORTAL_PARALLEL_DOWN_UNTIL = 0.0

VARIABLES = {
    "co_surface": (BASE_AQC, "co", "co", 1.0e9, "ppbv", "CO Surface (GEOS-CF)"),
    "no2_surface": (BASE_AQC, "no2", "no2", 1.0e9, "ppbv", "NO2 Surface (GEOS-CF)"),
    "o3_surface": (BASE_AQC, "o3", "o3", 1.0e9, "ppbv", "O3 Surface (GEOS-CF)"),
    "so2_surface": (BASE_AQC, "so2", "so2", 1.0e9, "ppbv", "SO2 Surface (GEOS-CF)"),
    "pm25": (BASE_AQC, "pm25_rh35", "pm2p5", 1.0, "ug/m3", "PM2.5 (GEOS-CF)"),
    "pm10": (BASE_AQC, "pm10_rh35", "pm10", 1.0, "ug/m3", "PM10 (GEOS-CF)"),
    "c2h6_surface": (BASE_CHM, "c2h6", "c2h6", 1.0e9, "ppbv", "C2H6 Surface (GEOS-CF)"),
    "c3h8_surface": (BASE_CHM, "c3h8", "c3h8", 1.0e9, "ppbv", "C3H8 Surface (GEOS-CF)"),
    "c2h5oh_surface": (BASE_CHM, "eoh", "c2h5oh", 1.0e9, "ppbv", "C2H5OH Surface (GEOS-CF)"),
    "c3h6_surface": (BASE_CHM, "prpe", "c3h6", 1.0e9, "ppbv", "C3H6 Surface (GEOS-CF)"),
    "c5h8_surface": (BASE_CHM, "isop", "c5h8", 1.0e9, "ppbv", "C5H8 Surface (GEOS-CF)"),
    "acetone_surface": (BASE_CHM, "acet", "ch3coch3", 1.0e9, "ppbv", "Acetone Surface (GEOS-CF)"),
}

PORTAL_VARIABLES = {
    "co_surface": ("aqc", "CO"),
    "no2_surface": ("aqc", "NO2"),
    "o3_surface": ("aqc", "O3"),
    "so2_surface": ("aqc", "SO2"),
    "pm25": ("aqc", "PM25_RH35"),
    "pm10": ("aqc", "PM10_RH35"),
    "c2h6_surface": ("chm", "C2H6"),
    "c3h8_surface": ("chm", "C3H8"),
    "c2h5oh_surface": ("chm", "EOH"),
    "c3h6_surface": ("chm", "PRPE"),
    "c5h8_surface": ("chm", "ISOP"),
    "acetone_surface": ("chm", "ACET"),
}

LOGGER = logging.getLogger(__name__)


GEOS_CF_SUPPORTED_KEYS = tuple(VARIABLES.keys())
GEOS_CF_HYDROCARBON_KEYS = (
    "c2h6_surface",
    "c3h8_surface",
    "c2h5oh_surface",
    "c3h6_surface",
    "c5h8_surface",
    "acetone_surface",
)


def supported_keys():
    return GEOS_CF_SUPPORTED_KEYS


def download_geos_cf_parameter(param_key, start_date, end_date, area=None,
                               output_dir=None, progress_callback=None,
                               log_callback=None, cancel_event=None):
    return download_parameter(
        param_key, start_date, end_date, area=area, output_dir=output_dir,
        progress_callback=progress_callback, log_callback=log_callback,
        cancel_event=cancel_event)


def _opendap_available():
    return time.time() >= OPENDAP_DOWN_UNTIL


def _mark_opendap_down(seconds=None):
    global OPENDAP_DOWN_UNTIL
    OPENDAP_DOWN_UNTIL = time.time() + (
        OPENDAP_DOWN_SECONDS if seconds is None else seconds)


def _is_dns_error(exc):
    text = "{} {}".format(exc, repr(exc))
    return (
        "NameResolutionError" in text
        or "Failed to resolve" in text
        or "getaddrinfo failed" in text
        or "Temporary failure in name resolution" in text
    )


def _retry_delay(attempt):
    return PORTAL_RETRY_DELAYS[min(attempt, len(PORTAL_RETRY_DELAYS) - 1)]


def _sleep_with_cancel(seconds, cancel_event=None):
    deadline = time.time() + seconds
    while True:
        check_cancel(cancel_event)
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        chunk = min(remaining, 1.0)
        if cancel_event is not None and hasattr(cancel_event, "wait"):
            cancel_event.wait(chunk)
        else:
            time.sleep(chunk)


def _mark_portal_parallel_down():
    global PORTAL_PARALLEL_DOWN_UNTIL
    PORTAL_PARALLEL_DOWN_UNTIL = time.time() + PORTAL_PARALLEL_DOWN_SECONDS


def _portal_parallel_available():
    return time.time() >= PORTAL_PARALLEL_DOWN_UNTIL


def _time_values(base_url=BASE_AQC, cancel_event=None):
    if base_url in TIME_CACHE:
        return TIME_CACHE[base_url]
    text = get_text(base_url + ".ascii?time[0:11471]",
                    timeout=OPENDAP_TIMEOUT, cancel_event=cancel_event)
    values = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("time,"):
            continue
        for part in line.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                values.append(float(part))
            except ValueError:
                continue
    if not values:
        raise RuntimeError("Gagal membaca indeks waktu GEOS-CF")
    TIME_CACHE[base_url] = values
    return values


def _to_datetime(value):
    return datetime(1, 1, 1) + timedelta(days=float(value) - 1.0)


def _time_indices(start_date, end_date, base_url=BASE_AQC, cancel_event=None):
    values = _time_values(base_url, cancel_event=cancel_event)
    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1) - timedelta(minutes=1)
    found = [i for i, value in enumerate(values) if start <= _to_datetime(value) <= end]
    if not found:
        raise RuntimeError(
            "Tidak ada waktu GEOS-CF untuk rentang {} s/d {}".format(
                start_date, end_date))
    return found[0], found[-1], len(found)


def _grid_indices(area):
    west, south, east, north = [float(x) for x in area]
    lat0 = max(0, int(math.floor((south + 90.0) / 0.25)))
    lat1 = min(720, int(math.ceil((north + 90.0) / 0.25)))
    lon0 = max(0, int(math.floor((west + 180.0) / 0.25)))
    lon1 = min(1439, int(math.ceil((east + 180.0) / 0.25)))
    if lat1 <= lat0 or lon1 <= lon0:
        raise RuntimeError("Area AOI terlalu kecil untuk grid GEOS-CF 0.25 derajat")
    return lat0, lat1, lon0, lon1


def _parse_ascii(text, variable):
    data = {}
    coords = {"time": [], "lev": [], "lat": [], "lon": []}
    current = None
    row_pattern = re.compile(r"^\[(\d+)\]\[(\d+)\]\[(\d+)\],\s*(.*)$")

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = row_pattern.match(line)
        if match:
            time_index = int(match.group(1))
            lat_index = int(match.group(3))
            values = []
            for part in match.group(4).split(","):
                part = part.strip()
                if not part:
                    continue
                try:
                    values.append(float(part))
                except ValueError:
                    continue
            data[(time_index, lat_index)] = values
            continue
        for key in coords:
            if line.lower().startswith(key + ","):
                current = key
                break
        else:
            if current is not None:
                values = []
                for part in line.split(","):
                    part = part.strip()
                    if not part:
                        continue
                    try:
                        values.append(float(part))
                    except ValueError:
                        continue
                if values:
                    coords[current].extend(values)

    if not data or not all(coords.values()):
        raise RuntimeError("Respons OPeNDAP GEOS-CF tidak lengkap untuk " + variable)
    return data, coords


def _write_netcdf(out_file, times, lats, lons, rows, nc_var, unit, title):
    import netCDF4 as nc
    import numpy as np

    ds = nc.Dataset(out_file, "w", format="NETCDF4")
    ds.createDimension("time", len(times))
    ds.createDimension("latitude", len(lats))
    ds.createDimension("longitude", len(lons))
    time_var = ds.createVariable("time", "f8", ("time",))
    time_var.units = "hours since 1900-01-01 00:00:00.0"
    time_var.calendar = "standard"
    lat_var = ds.createVariable("latitude", "f4", ("latitude",))
    lat_var.units = "degrees_north"
    lon_var = ds.createVariable("longitude", "f4", ("longitude",))
    lon_var.units = "degrees_east"
    data_var = ds.createVariable(
        nc_var, "f4", ("time", "latitude", "longitude"), fill_value=-9999.0)
    data_var.units = unit
    epoch = datetime(1900, 1, 1)
    time_var[:] = [
        (value - epoch).total_seconds() / 3600.0 for value in times
    ]
    lat_var[:] = np.asarray(lats, dtype=np.float32)
    lon_var[:] = np.asarray(lons, dtype=np.float32)
    data_var[:] = np.asarray(rows, dtype=np.float32)
    ds.title = title
    ds.close()


def _download_opendap(param_key, start_date, end_date, area, output_dir,
                      progress_callback, log_callback, base_url, variable,
                      nc_var, scale, unit, label, report, cancel_event=None):
    check_cancel(cancel_event)
    if progress_callback:
        progress_callback(10, "Menghubungi OPeNDAP GEOS-CF...")
    t0, t1, count = _time_indices(start_date, end_date, base_url,
                                  cancel_event=cancel_event)
    if count > 168:
        return {"error": "Rentang GEOS-CF terlalu panjang ({} jam). "
                         "Maksimal 168 jam.".format(count)}
    lat0, lat1, lon0, lon1 = _grid_indices(
        area or [95.0, -11.0, 141.0, 6.0])

    query = "{}[{}:{}][0][{}:{}][{}:{}]".format(
        variable, t0, t1, lat0, lat1, lon0, lon1)
    report("GEOS-CF OPeNDAP: {} ({} jam)".format(variable, count))
    text = get_text(base_url + ".ascii?" + query, timeout=180,
                    cancel_event=cancel_event)

    check_cancel(cancel_event)
    if progress_callback:
        progress_callback(55, "Membaca respons GEOS-CF...")
    data, coords = _parse_ascii(text, variable)

    times = coords["time"]
    lats = coords["lat"]
    lons = coords["lon"]
    if len(times) != count:
        return {"error": "Jumlah waktu GEOS-CF tidak sesuai ({})".format(len(times))}

    array = []
    for time_index in range(len(times)):
        check_cancel(cancel_event)
        row = []
        for lat_index in range(len(lats)):
            values = data.get((time_index, lat_index), [])
            if len(values) != len(lons):
                return {"error": "Data GEOS-CF tidak lengkap pada time {} lat {}".format(
                    time_index, lat_index)}
            row.append(values)
        array.append(row)

    if progress_callback:
        progress_callback(75, "Menulis NetCDF GEOS-CF...")
    import netCDF4 as nc
    import numpy as np

    out_file = os.path.join(
        output_dir, "geoscf-{}-{}.nc".format(param_key, start_date))
    ds = nc.Dataset(out_file, "w", format="NETCDF4")
    ds.createDimension("time", len(times))
    ds.createDimension("latitude", len(lats))
    ds.createDimension("longitude", len(lons))
    time_var = ds.createVariable("time", "f8", ("time",))
    time_var.units = "hours since 1900-01-01 00:00:00.0"
    time_var.calendar = "standard"
    lat_var = ds.createVariable("latitude", "f4", ("latitude",))
    lat_var.units = "degrees_north"
    lon_var = ds.createVariable("longitude", "f4", ("longitude",))
    lon_var.units = "degrees_east"
    data_var = ds.createVariable(
        nc_var, "f4", ("time", "latitude", "longitude"), fill_value=-9999.0)
    data_var.units = unit
    epoch = datetime(1900, 1, 1)
    time_var[:] = [
        (_to_datetime(value) - epoch).total_seconds() / 3600.0
        for value in times
    ]
    lat_var[:] = np.asarray(lats, dtype=np.float32)
    lon_var[:] = np.asarray(lons, dtype=np.float32)
    values = np.asarray(array, dtype=np.float32) * float(scale)
    values[~np.isfinite(values)] = -9999.0
    data_var[:] = values
    ds.title = "GEOS-CF aqc_tavg_1hr_v2 converted by Pantau Langit Indonesia"
    ds.close()

    window = "{} s/d {} ({} jam)".format(
        _to_datetime(times[0]).strftime("%Y-%m-%d %H:%M"),
        _to_datetime(times[-1]).strftime("%Y-%m-%d %H:%M"),
        len(times))
    if progress_callback:
        progress_callback(100, "GEOS-CF selesai")
    return {
        "file": out_file,
        "files": [out_file],
        "param_key": param_key,
        "nc_var": nc_var,
        "label": label,
        "dataset": "geos-cf",
        "time_windows": [window],
    }


def _portal_dir_url(day):
    value = day if isinstance(day, datetime) else datetime.strptime(day, "%Y-%m-%d")
    return "{}/Y{:04d}/M{:02d}/D{:02d}/".format(
        PORTAL_BASE, value.year, value.month, value.day)


def _portal_file_names(collection, day, cancel_event=None, report=None):
    text = None
    for attempt in range(len(PORTAL_RETRY_DELAYS) + 1):
        try:
            text = get_text(_portal_dir_url(day), timeout=PORTAL_TIMEOUT,
                             cancel_event=cancel_event)
            break
        except DownloadCancelled:
            raise
        except Exception as exc:
            if attempt >= len(PORTAL_RETRY_DELAYS) or not _is_dns_error(exc):
                raise
            delay = _retry_delay(attempt)
            if report:
                report(
                    "DNS portal NCCS gagal; mencoba lagi dalam {} detik "
                    "({}/{})".format(
                        delay, attempt + 2,
                        len(PORTAL_RETRY_DELAYS) + 1))
            _sleep_with_cancel(delay, cancel_event)
    stamp = day.strftime("%Y%m%d") if isinstance(day, datetime) else day.replace("-", "")
    pattern = (
        r'href="(GEOS\.cf\.ana\.' + collection +
        r'_tavg_1hr_glo_L1440x721_slv\.' + stamp + r'_\d{4}z\.R0\.nc4)"'
    )
    return sorted(set(re.findall(pattern, text)))


def _portal_parallel_download(url, partial, total, report, cancel_event,
                              progress_callback, base_pct, span_pct,
                              name, attempt):
    """Unduh satu file memakai beberapa koneksi HTTP Range NCCS."""
    if total <= (1 << 20) or PORTAL_CONNECTIONS < 2:
        return False
    span = total // PORTAL_CONNECTIONS
    lock = threading.Lock()
    state = {"done": 0, "t0": time.time(), "last": 0.0, "pct": -1.0}

    def emit():
        if not progress_callback:
            return
        with lock:
            done = state["done"]
            pct = done * 100.0 / total
            now = time.time()
            if pct - state["pct"] < 2 and now - state["last"] < 1.0:
                return
            state["pct"] = pct
            state["last"] = now
            speed = done / max(now - state["t0"], 0.001) / (1 << 20)
        progress_callback(
            base_pct + span_pct * pct / 100.0,
            "Mengunduh {} (percobaan {}, {} koneksi): {:.0f}% "
            "({:.1f}/{:.1f} MB, {:.1f} MB/s)".format(
                name, attempt, PORTAL_CONNECTIONS, pct,
                done / (1 << 20), total / (1 << 20), speed))

    def fetch(index):
        start = index * span
        end = total - 1 if index == PORTAL_CONNECTIONS - 1 \
            else (index + 1) * span - 1
        check_cancel(cancel_event)
        response = requests.get(
            url, headers={"Range": "bytes={}-{}".format(start, end)},
            stream=True, timeout=(20, PORTAL_TIMEOUT))
        register_response(response)
        try:
            if response.status_code != 206:
                raise RuntimeError("Portal tidak mengirim HTTP 206 untuk Range")
            content_range = response.headers.get("Content-Range", "")
            if not content_range.startswith("bytes {}-".format(start)):
                raise RuntimeError("Rentang tidak sesuai: " + content_range[:80])
            with open(partial, "r+b") as handle:
                handle.seek(start)
                for chunk in response.iter_content(chunk_size=1 << 18):
                    check_cancel(cancel_event)
                    if not chunk:
                        continue
                    handle.write(chunk)
                    with lock:
                        state["done"] += len(chunk)
                    emit()
        finally:
            unregister_response(response)
            response.close()

    with open(partial, "wb") as handle:
        handle.truncate(total)
    try:
        with ThreadPoolExecutor(max_workers=PORTAL_CONNECTIONS) as pool:
            futures = [pool.submit(fetch, i)
                       for i in range(PORTAL_CONNECTIONS)]
            for future in futures:
                future.result()
    except DownloadCancelled:
        raise
    except Exception as exc:
        _mark_portal_parallel_down()
        report("Parallel NCCS gagal ({}); kembali ke 1 koneksi".format(exc))
        return False
    if os.path.getsize(partial) != total:
        return False
    report("Mengunduh {} (percobaan {}): {} koneksi aktif".format(
        name, attempt, PORTAL_CONNECTIONS))
    return True


def _portal_cached_file(name, url, report, cancel_event=None,
                        progress_callback=None, base_pct=0.0,
                        span_pct=100.0):
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, name)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        if progress_callback:
            progress_callback(base_pct + span_pct,
                              "Mengunduh {}: 100% (COMPLETED, cache)".format(name))
        return path
    partial = path + ".part"
    max_attempts = len(PORTAL_RETRY_DELAYS) + 1
    for attempt in range(max_attempts):
        check_cancel(cancel_event)
        try:
            report("Mengunduh {} (percobaan {})".format(name, attempt + 1))
            check_cancel(cancel_event)
            total = 0
            range_supported = False
            try:
                head = requests.head(url, timeout=(20, PORTAL_TIMEOUT),
                                     allow_redirects=True)
                head.raise_for_status()
                try:
                    total = int(head.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    total = 0
                range_supported = "bytes" in head.headers.get(
                    "Accept-Ranges", "").lower()
            except Exception:
                LOGGER.debug("HEAD NCCS gagal; pakai GET biasa", exc_info=True)
            downloaded = 0
            t0 = time.time()
            last_emit = 0.0
            last_pct = -1.0
            parallel_ok = False
            if range_supported and _portal_parallel_available():
                parallel_ok = _portal_parallel_download(
                    url, partial, total, report, cancel_event,
                    progress_callback, base_pct, span_pct,
                    name, attempt + 1)
            if parallel_ok:
                downloaded = total
            else:
                response = requests.get(url, stream=True,
                                        timeout=(20, PORTAL_TIMEOUT))
                register_response(response)
                try:
                    response.raise_for_status()
                    with open(partial, "wb") as handle:
                        for chunk in response.iter_content(chunk_size=1 << 18):
                            check_cancel(cancel_event)
                            if not chunk:
                                continue
                            handle.write(chunk)
                            downloaded += len(chunk)
                            elapsed = max(time.time() - t0, 0.001)
                            speed = downloaded / elapsed / (1 << 20)
                            pct = (downloaded * 100.0 / total
                                   if total else -1.0)
                            now = time.time()
                            if progress_callback and (
                                    pct - last_pct >= 2
                                    or now - last_emit >= 1.0):
                                last_pct = pct
                                last_emit = now
                                detail = (
                                    "{:.0f}% ({:.1f}/{:.1f} MB, "
                                    "{:.1f} MB/s)".format(
                                        max(0.0, pct),
                                        downloaded / (1 << 20),
                                        total / (1 << 20), speed)
                                    if total else
                                    "{:.1f} MB, {:.1f} MB/s".format(
                                        downloaded / (1 << 20), speed))
                                progress_callback(
                                    base_pct + span_pct * max(0.0, pct) / 100.0,
                                    "Mengunduh {} (percobaan {}): {}".format(
                                        name, attempt + 1, detail))
                finally:
                    unregister_response(response)
                    response.close()
            total_mb = downloaded / (1 << 20)
            speed = downloaded / max(time.time() - t0, 0.001) / (1 << 20)
            if progress_callback:
                progress_callback(
                    base_pct + span_pct,
                    "Mengunduh {} (percobaan {}): 100% "
                    "(COMPLETED, {:.1f} MB, {:.1f} MB/s)".format(
                        name, attempt + 1, total_mb, speed))
            report("Mengunduh {} (percobaan {}): 100% (COMPLETED)".format(
                name, attempt + 1))
            os.replace(partial, path)
            return path
        except DownloadCancelled:
            if os.path.exists(partial):
                os.remove(partial)
            raise
        except Exception as exc:
            check_cancel(cancel_event)
            if os.path.exists(partial):
                os.remove(partial)
            if attempt < max_attempts - 1:
                if _is_dns_error(exc):
                    delay = _retry_delay(attempt)
                    if report:
                        report(
                            "DNS portal gagal; coba lagi dalam {} detik "
                            "({}/{})".format(
                                delay, attempt + 2, max_attempts))
                    _sleep_with_cancel(delay, cancel_event)
            else:
                raise RuntimeError("Gagal mengunduh {}: {}".format(name, exc))


def _portal_time(name, value, units):
    from netCDF4 import num2date

    stamp = re.search(r"\.(\d{8})_(\d{2})(\d{2})z\.R0\.nc4$", name)
    moment = num2date(float(value), units)
    if stamp:
        moment = datetime.strptime(
            stamp.group(1) + stamp.group(2) + stamp.group(3), "%Y%m%d%H%M")
    return datetime(moment.year, moment.month, moment.day,
                    moment.hour, moment.minute, moment.second)


def _download_portal(param_key, start_date, end_date, area, output_dir,
                     progress_callback, log_callback, nc_var, scale, unit,
                     label, report, cancel_event=None):
    import netCDF4 as nc
    import numpy as np

    check_cancel(cancel_event)
    collection, source_var = PORTAL_VARIABLES[param_key]
    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = datetime.strptime(end_date, "%Y-%m-%d")
    if end < start:
        return {"error": "Tanggal akhir sebelum tanggal mulai"}
    if (end - start).days + 1 > 7:
        return {"error": "Rentang GEOS-CF terlalu panjang. Maksimal 7 hari."}
    lat0, lat1, lon0, lon1 = _grid_indices(
        area or [95.0, -11.0, 141.0, 6.0])

    files = []
    day = start
    while day <= end:
        check_cancel(cancel_event)
        names = _portal_file_names(collection, day,
                                   cancel_event=cancel_event,
                                   report=report)
        if not names:
            raise RuntimeError(
                "Tidak ada file GEOS-CF di portal NCCS untuk " +
                day.strftime("%Y-%m-%d"))
        files.extend((day, name) for name in names)
        day += timedelta(days=1)
    if not files:
        raise RuntimeError("Tidak ada file GEOS-CF di portal NCCS")

    report("Portal NCCS NASA: {} ({} file)".format(source_var, len(files)))
    times = []
    rows = []
    lats = None
    lons = None
    file_span = 65.0 / len(files)
    for index, (day, name) in enumerate(files):
        check_cancel(cancel_event)
        base = 15.0 + file_span * index
        if progress_callback:
            progress_callback(int(base),
                              "Portal NCCS NASA: {} ({}/{})".format(
                                  source_var, index + 1, len(files)))
        path = _portal_cached_file(
            name, _portal_dir_url(day) + name, report,
            cancel_event=cancel_event, progress_callback=progress_callback,
            base_pct=base, span_pct=file_span)
        with nc.Dataset(path) as src:
            values = src.variables[source_var][0, 0, lat0:lat1, lon0:lon1]
            if lats is None:
                lats = src.variables["lat"][lat0:lat1]
                lons = src.variables["lon"][lon0:lon1]
            moment = _portal_time(
                name, src.variables["time"][0],
                getattr(src.variables["time"], "units", "minutes since " +
                        day.strftime("%Y-%m-%d %H:%M:%S")))
        arr = np.ma.filled(
            np.asarray(values, dtype=np.float32) * float(scale), -9999.0)
        arr[~np.isfinite(arr)] = -9999.0
        times.append(moment)
        rows.append(arr)

    if progress_callback:
        progress_callback(85, "Menulis NetCDF GEOS-CF...")
    out_file = os.path.join(
        output_dir, "geoscf-{}-{}.nc".format(param_key, start_date))
    _write_netcdf(
        out_file, times, lats, lons, rows, nc_var, unit,
        "GEOS-CF {} dari NCCS Data Portal, diubah oleh Pantau Langit Indonesia".format(
            collection))
    window = "{} s/d {} ({} jam)".format(
        times[0].strftime("%Y-%m-%d %H:%M"),
        times[-1].strftime("%Y-%m-%d %H:%M"),
        len(times))
    if progress_callback:
        progress_callback(100, "GEOS-CF selesai")
    return {
        "file": out_file,
        "files": [out_file],
        "param_key": param_key,
        "nc_var": nc_var,
        "label": label,
        "dataset": "geos-cf",
        "time_windows": [window],
    }


def download_parameter(param_key, start_date, end_date, area=None,
                       output_dir=None, progress_callback=None,
                       log_callback=None, cancel_event=None):
    check_cancel(cancel_event)
    if param_key not in VARIABLES:
        return {"error": "Parameter {} tidak tersedia di GEOS-CF".format(param_key)}

    base_url, variable, nc_var, scale, unit, label = VARIABLES[param_key]
    output_dir = output_dir or tempfile.mkdtemp()
    os.makedirs(output_dir, exist_ok=True)

    def report(message):
        if log_callback:
            log_callback(message)

    try:
        if _opendap_available():
            try:
                return _download_opendap(
                    param_key, start_date, end_date, area, output_dir,
                    progress_callback, log_callback, base_url, variable,
                    nc_var, scale, unit, label, report,
                    cancel_event=cancel_event)
            except DownloadCancelled:
                raise
            except Exception as exc:
                if _is_dns_error(exc):
                    _mark_opendap_down(OPENDAP_DNS_DOWN_SECONDS)
                else:
                    _mark_opendap_down()
                report("OPeNDAP GEOS-CF gagal ({}); beralih ke portal NCCS NASA".format(
                    exc))
                if progress_callback:
                    progress_callback(12, "Beralih ke portal NCCS NASA...")
        return _download_portal(
            param_key, start_date, end_date, area, output_dir,
            progress_callback, log_callback, nc_var, scale, unit, label, report,
            cancel_event=cancel_event)
    except DownloadCancelled:
        raise
    except Exception as exc:
        LOGGER.warning("Gagal mengunduh GEOS-CF %s", param_key, exc_info=True)
        if _is_dns_error(exc):
            return {"error": "DNS gagal resolve NCCS/NASA. Periksa koneksi internet/DNS (coba DNS 1.1.1.1 atau 8.8.8.8), matikan VPN/proxy, lalu ulangi. Detail: {}".format(exc)}
        return {"error": str(exc)}
