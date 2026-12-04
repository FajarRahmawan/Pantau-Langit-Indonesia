"""Pembatalan unduhan yang dapat memotong request yang sedang berjalan."""

import threading

import requests


class DownloadCancelled(Exception):
    """Dilempar ketika pengguna menekan tombol Cancel."""


_LOCK = threading.Lock()
_ACTIVE_RESPONSES = set()


def check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled()


def register_response(response):
    with _LOCK:
        _ACTIVE_RESPONSES.add(response)


def unregister_response(response):
    with _LOCK:
        _ACTIVE_RESPONSES.discard(response)


def read_response(response, cancel_event=None):
    """Baca isi response per potongan sambil memeriksa pembatalan."""
    chunks = []
    for chunk in response.iter_content(chunk_size=1 << 13):
        check_cancel(cancel_event)
        if chunk:
            chunks.append(chunk)
    return b"".join(chunks)


def get_bytes(url, timeout=60, cancel_event=None, **kwargs):
    check_cancel(cancel_event)
    response = requests.get(url, stream=True, timeout=timeout, **kwargs)
    register_response(response)
    try:
        response.raise_for_status()
        return read_response(response, cancel_event)
    finally:
        unregister_response(response)
        response.close()


def get_text(url, timeout=60, cancel_event=None, **kwargs):
    return get_bytes(url, timeout=timeout, cancel_event=cancel_event,
                     **kwargs).decode("utf-8", "replace")
