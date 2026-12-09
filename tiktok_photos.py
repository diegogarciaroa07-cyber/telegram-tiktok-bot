"""Descarga de carruseles públicos, con una cola aparte del descargador de video."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from html.parser import HTMLParser
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from curl_cffi import requests
from flask import Blueprint, current_app, jsonify, request, send_file, url_for


fotos_tiktok = Blueprint("fotos_tiktok", __name__)
LIMITE_FOTOS = 6
LIMITE_BYTES_FOTO = 10 * 1024 * 1024
TTL_FOTOS = 600


class FotosNoDisponibles(ValueError):
    pass


def _url_https(url, dominios):
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() for c in url):
        return None
    try:
        enlace = urlsplit(url)
        if (enlace.scheme == "https" and enlace.hostname in dominios
                and enlace.username is None and enlace.password is None
                and enlace.port in (None, 443)):
            return enlace
    except ValueError:
        pass
    return None


_HOSTS_TIKTOK = {"tiktok.com", "www.tiktok.com", "m.tiktok.com",
                 "tiktokv.com", "www.tiktokv.com", "vt.tiktok.com", "vm.tiktok.com"}
_RUTA_FOTO = re.compile(r"/(@[A-Za-z0-9_.-]+|share)/photo/(\d{15,22})/?")


def _resolver_carrusel(url, session):
    for _ in range(4):
        enlace = _url_https(url, _HOSTS_TIKTOK)
        if enlace is None:
            break
        foto = _RUTA_FOTO.fullmatch(enlace.path)
        if foto:
            return f"https://www.tiktok.com/{foto[1]}/photo/{foto[2]}"
        if enlace.hostname in {"vt.tiktok.com", "vm.tiktok.com"}:
            corto = re.fullmatch(r"/[A-Za-z0-9_-]+/?", enlace.path)
        else:
            corto = re.fullmatch(r"/t/[A-Za-z0-9_-]+/?", enlace.path)
        if not corto:
            break
        with closing(session.get(url, timeout=8, allow_redirects=False, stream=True)) as respuesta:
            destino = respuesta.headers.get("Location")
            if not (300 <= respuesta.status_code < 400 and destino):
                break
            url = urljoin(url, destino)
    raise FotosNoDisponibles("El enlace no abre un carrusel público de TikTok.")


class _EnlacesFotos(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fotos = {}

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            valores = dict(attrs)
            url = valores.get("href")
            if ("slide" in (valores.get("class") or "").split()
                    and _url_https(url, {"tikcdn.io"})):
                self.fotos[url] = None


def _fotos_de_ssstik(url, session):
    page = session.get("https://ssstik.io/en", timeout=10)
    page.raise_for_status()
    token = re.search(r"""(?:s_tt\s*=\s*|tt\s*:\s*)['"]([A-Za-z0-9_-]+)['"]""", page.text)
    endpoint = re.search(r"""s_furl\s*=\s*['"]([A-Za-z0-9_/-]+)['"]""", page.text)
    if not token:
        raise FotosNoDisponibles("La fuente de fotos de TikTok no está disponible.")
    path = endpoint[1].strip("/") if endpoint else "abc"
    resultado = session.post(
        f"https://ssstik.io/{path}?url=dl",
        data={"id": url, "locale": "en", "tt": token[1]},
        headers={
            "Origin": "https://ssstik.io", "Referer": "https://ssstik.io/",
            "HX-Request": "true", "HX-Current-URL": "https://ssstik.io/en",
            "HX-Target": "target", "HX-Trigger": "_gcaptcha_pt",
        },
        timeout=18,
    )
    resultado.raise_for_status()
    parser = _EnlacesFotos()
    parser.feed(resultado.text)
    if not parser.fotos:
        raise FotosNoDisponibles("No encontré fotos de este carrusel. Prueba otro enlace público.")
    return list(parser.fotos)


def _extension_foto(inicio):
    if inicio.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if inicio.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if inicio[:4] == b"RIFF" and inicio[8:12] == b"WEBP":
        return "webp"
    raise FotosNoDisponibles("Una imagen del carrusel llegó en un formato no compatible.")


def _agregar_foto(zip_fotos, indice, url, session):
    with closing(session.get(url, timeout=12, allow_redirects=False, stream=True)) as respuesta:
        respuesta.raise_for_status()
        if respuesta.status_code != 200:
            raise FotosNoDisponibles("Una imagen del carrusel ya no está disponible.")
        bloques = iter(respuesta.iter_content(chunk_size=65536))
        inicio = bytearray()
        while len(inicio) < 12:
            bloque = next(bloques, None)
            if bloque is None:
                raise FotosNoDisponibles("Una imagen del carrusel llegó incompleta.")
            inicio.extend(bloque)
        extension = _extension_foto(inicio)
        total = len(inicio)
        if total > LIMITE_BYTES_FOTO:
            raise FotosNoDisponibles("Una imagen supera el tamaño permitido.")
        with zip_fotos.open(f"foto_{indice:02d}.{extension}", "w") as archivo:
            archivo.write(inicio)
            for bloque in bloques:
                total += len(bloque)
                if total > LIMITE_BYTES_FOTO:
                    raise FotosNoDisponibles("Una imagen supera el tamaño permitido.")
                archivo.write(bloque)
        longitud = respuesta.headers.get("Content-Length")
        if longitud and longitud.isdecimal() and total != int(longitud):
            raise FotosNoDisponibles("Una imagen del carrusel llegó incompleta.")


def descargar_carrusel(url, destino, bloqueo_video=None):
    with requests.Session(impersonate="chrome") as session:
        url = _resolver_carrusel(url, session)
        # El video mantiene su prioridad si ya está consultando sus fuentes.
        with bloqueo_video if bloqueo_video is not None else nullcontext():
            enlaces = _fotos_de_ssstik(url, session)
        with ZipFile(destino, "w", compression=ZIP_STORED) as zip_fotos:
            for indice, enlace in enumerate(enlaces[:LIMITE_FOTOS], start=1):
                _agregar_foto(zip_fotos, indice, enlace, session)
    return {"image_count": min(len(enlaces), LIMITE_FOTOS), "available_count": len(enlaces)}


_trabajos = {}
_lock = Lock()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tiktok-fotos")


def _limpiar_expirados():
    ahora = monotonic()
    for job_id, trabajo in list(_trabajos.items()):
        if trabajo["expires"] <= ahora and not trabajo["readers"]:
            trabajo["temp"].cleanup()
            del _trabajos[job_id]


def _preparar(trabajo):
    with _lock:
        trabajo["status"] = "processing"
    try:
        metadata = descargar_carrusel(trabajo["url"], trabajo["path"], trabajo["bloqueo_video"])
        resultado = {"status": "ready", **metadata}
    except Exception as e:
        trabajo["path"].unlink(missing_ok=True)
        mensaje = (str(e) if isinstance(e, FotosNoDisponibles)
                   else "No pude descargar el carrusel. Intenta más tarde.")
        resultado = {"status": "failed", "error": mensaje}
    with _lock:
        trabajo.update(resultado, expires=monotonic() + TTL_FOTOS)


def _foto_respuesta(job_id, trabajo):
    estado = trabajo["status"]
    datos = {"job_id": job_id, "status": estado}
    datos["status_url"] = url_for(".estado_fotos", job_id=job_id, _external=True, _scheme="https")
    if estado in {"queued", "processing"}:
        datos["retry_after"] = 3
    elif estado == "ready":
        datos["download_url"] = url_for(".archivo_fotos", job_id=job_id, _external=True, _scheme="https")
        for campo in ("image_count", "available_count"):
            datos[campo] = trabajo[campo]
    else:
        datos["error"] = trabajo["error"]
    return datos


@fotos_tiktok.after_request
def _evitar_cache(respuesta):
    respuesta.headers["Cache-Control"] = "private, no-store"
    return respuesta


@fotos_tiktok.post("/tiktok/photos")
def crear_fotos():
    datos = request.get_json(silent=True)
    url = datos.get("url") if isinstance(datos, dict) else None
    if not _url_https(url, _HOSTS_TIKTOK):
        return jsonify(status="failed", error="Envía un enlace HTTPS de TikTok."), 400
    with _lock:
        _limpiar_expirados()
        for job_id, trabajo in _trabajos.items():
            if trabajo["url"] == url and trabajo["expires"] > monotonic() and trabajo["status"] != "failed":
                return jsonify(_foto_respuesta(job_id, trabajo)), 202
        activos = sum(t["status"] in {"queued", "processing"} for t in _trabajos.values())
        if activos >= 3:
            return jsonify(status="busy", retry_after=3, error="El servicio de fotos está ocupado.")
        if len(_trabajos) >= 8:
            terminados = [(t["expires"], i) for i, t in _trabajos.items()
                          if t["status"] in {"ready", "failed"} and not t["readers"]]
            if not terminados:
                return jsonify(status="busy", retry_after=3, error="El servicio de fotos está ocupado.")
            _, viejo = min(terminados)
            _trabajos[viejo]["temp"].cleanup()
            del _trabajos[viejo]
        job_id = uuid4().hex
        temp = TemporaryDirectory(prefix="tiktok_fotos_")
        trabajo = {"url": url, "status": "queued", "temp": temp,
                   "path": Path(temp.name) / "tiktok-fotos.zip",
                   "expires": float("inf"), "readers": 0,
                   "bloqueo_video": current_app.config.get("TIKTOK_PHOTOS_VIDEO_LOCK")}
        _trabajos[job_id] = trabajo
        _executor.submit(_preparar, trabajo)
        return jsonify(_foto_respuesta(job_id, trabajo)), 202


@fotos_tiktok.get("/tiktok/photos/<job_id>")
def estado_fotos(job_id):
    with _lock:
        _limpiar_expirados()
        trabajo = _trabajos.get(job_id)
        if trabajo and trabajo["expires"] > monotonic():
            return jsonify(_foto_respuesta(job_id, trabajo))
    return jsonify(status="expired", error="El carrusel caducó. Vuelve a compartir el enlace.")


@fotos_tiktok.get("/tiktok/photos/<job_id>/file")
def archivo_fotos(job_id):
    with _lock:
        _limpiar_expirados()
        trabajo = _trabajos.get(job_id)
        if not trabajo or trabajo["expires"] <= monotonic():
            return jsonify(status="expired"), 410
        if trabajo["status"] != "ready":
            return jsonify(status=trabajo["status"]), 409
        trabajo["readers"] += 1

    def cerrar():
        with _lock:
            trabajo["readers"] -= 1
            _limpiar_expirados()

    try:
        respuesta = send_file(trabajo["path"], mimetype="application/zip", as_attachment=True)
    except Exception:
        cerrar()
        raise
    respuesta.direct_passthrough = False
    respuesta.call_on_close(cerrar)
    return respuesta
