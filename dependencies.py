import importlib
import importlib.util
import os
import shutil
import subprocess  # nosec B404  # dipanggil dengan shell=False dan argumen tetap
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(PLUGIN_DIR, "vendor")

REQUIREMENTS = (
    ("requests", "requests>=2.31.0"),
    ("urllib3", "urllib3>=1.26"),
    ("certifi", "certifi>=2023.7.22"),
    ("charset_normalizer", "charset-normalizer>=3.2.0"),
    ("idna", "idna>=3.4"),
    ("tqdm", "tqdm>=4.65.0"),
    ("colorama", "colorama>=0.4.6"),
    ("attrs", "attrs>=23.1.0"),
    ("numpy", "numpy>=1.24.0"),
    ("six", "six>=1.16.0"),
    ("dateutil", "python-dateutil>=2.8.2"),
    ("pytz", "pytz>=2023.3"),
    ("tzdata", "tzdata>=2023.3"),
    ("pandas", "pandas>=2.0.0"),
    ("packaging", "packaging>=23.0"),
    ("xarray", "xarray>=2023.1.0"),
    ("cftime", "cftime>=1.6.2"),
    ("netCDF4", "netCDF4>=1.6.4"),
    ("PIL", "Pillow>=10.0.0"),
    ("defusedxml", "defusedxml>=0.7.1"),
)


def _available(module_name):
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def missing_modules():
    return [(name, spec) for name, spec in REQUIREMENTS if not _available(name)]


def _python_commands():
    commands = []
    exe = sys.executable
    if exe:
        name = os.path.basename(exe).lower()
        if name.startswith("python"):
            commands.append([exe])
        else:
            base = os.path.dirname(exe)
            for candidate in ("python.exe", "python3.exe", "python"):
                path = os.path.join(base, candidate)
                if os.path.isfile(path):
                    commands.append([path])
    for candidate in ("python", "python3"):
        path = shutil.which(candidate)
        if path:
            commands.append([path])
    py = shutil.which("py")
    if py:
        commands.append([py, "-3"])
    unique = []
    seen = set()
    for command in commands:
        key = tuple(command)
        if key not in seen:
            seen.add(key)
            unique.append(command)
    return unique


def _pip_available(command):
    try:
        result = subprocess.run(  # nosec B603
            command + ["-m", "pip", "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            shell=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def _run_install(specs, timeout):
    output = ""
    for command in _python_commands():
        if not _pip_available(command):
            continue
        install = command + [
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-input",
            "--no-warn-script-location",
            "--no-deps",
            "--upgrade",
            "--target",
            VENDOR_DIR,
        ] + specs
        try:
            result = subprocess.run(  # nosec B603
                install,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                shell=False,
            )
        except Exception as exc:
            output = str(exc)
            continue
        output = (result.stdout + result.stderr).decode("utf-8", "replace")
        if result.returncode == 0:
            return True, output
    return False, output


def ensure_dependencies(timeout=600):
    missing = missing_modules()
    if not missing:
        return True, "Semua modul sudah tersedia.", []

    os.makedirs(VENDOR_DIR, exist_ok=True)
    if VENDOR_DIR not in sys.path:
        sys.path.append(VENDOR_DIR)

    ok, output = _run_install([spec for _, spec in missing], timeout)
    importlib.invalidate_caches()

    still_missing = [name for name, _ in missing if not _available(name)]
    if not ok or still_missing:
        return False, output[-1500:] or "Instalasi gagal.", still_missing or [n for n, _ in missing]

    return True, "Terinstal: {}".format(", ".join(name for name, _ in missing)), []
