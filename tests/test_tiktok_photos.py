from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit
from zipfile import ZipFile

import pytest

import bot
import tiktok_photos as fotos


@pytest.mark.parametrize("cantidad", [1, 8])
def test_entrega_hasta_seis_archivos_completos_y_ordenados(cantidad, monkeypatch):
    enlaces = [f"https://tikcdn.io/foto-{i}" for i in range(cantidad)]
    muestras = {url: b"\xff\xd8\xff" + bytes([i]) * 50 for i, url in enumerate(enlaces)}
    visitados = []

    def obtener(url, **_):
        assert not bot.cola_tiktok.locked()
        visitados.append(url)
        foto = muestras[url]
        return SimpleNamespace(status_code=200, headers={"Content-Length": str(len(foto))},
                               raise_for_status=lambda: None, close=lambda: None,
                               iter_content=lambda **_: iter([foto[:4], foto[4:]]))

    def listar(*_):
        assert bot.cola_tiktok.locked()
        return enlaces

    monkeypatch.setattr(fotos, "_fotos_de_ssstik", listar)
    monkeypatch.setattr(fotos.requests.Session, "get", lambda self, url, **kw: obtener(url, **kw))
    monkeypatch.setattr(fotos, "_trabajos", {})

    class EjecutarEnLaPrueba:
        def submit(self, preparar, trabajo):
            self.preparar, self.trabajo = preparar, trabajo

    executor = EjecutarEnLaPrueba()
    monkeypatch.setattr(fotos, "_executor", executor)
    with bot.app_web.test_client() as client:
        r = client.post("/tiktok/photos", json={"url": "https://www.tiktok.com/@ejemplo/photo/7467226363544554770"})
        assert r.status_code == 202
        consulta = urlsplit(r.json["status_url"]).path
        assert client.get(consulta).json["status"] == "queued"
        executor.preparar(executor.trabajo)
        listo = client.get(consulta).json
        assert listo["status"] == "ready"
        assert listo["available_count"] == cantidad
        assert listo["image_count"] == min(cantidad, 6)
        assert visitados == enlaces[:6]

        descarga = urlsplit(listo["download_url"]).path
        with client.get(descarga) as zip_response:
            assert zip_response.status_code == 200
            assert zip_response.mimetype == "application/zip"
            with ZipFile(BytesIO(zip_response.data)) as zip_fotos:
                assert zip_fotos.namelist() == [f"foto_{i+1:02d}.jpg" for i in range(len(visitados))]
                assert [zip_fotos.read(n) for n in zip_fotos.namelist()] == [muestras[u] for u in visitados]
        executor.trabajo["expires"] = 0
        assert client.get(descarga).status_code == 410


def test_enlace_corto_solo_sigue_redirecciones_de_tiktok():
    visitados = []
    link = "https://vt.tiktok.com/ejemplo/"

    def obtener(url, **_):
        visitados.append(url)
        return SimpleNamespace(status_code=302, close=lambda: None, headers={"Location": destino})

    session = SimpleNamespace(get=obtener)
    destino = "https://www.tiktok.com/@ejemplo/photo/7467226363544554770?share=1"
    assert fotos._resolver_carrusel(link, session) == destino.split("?")[0]
    destino = "https://example.org/@ejemplo/photo/7467226363544554770"
    with pytest.raises(fotos.FotosNoDisponibles):
        fotos._resolver_carrusel(link, session)
    assert visitados == [link, link]


def test_rechaza_origenes_externos_y_las_miniaturas():
    with bot.app_web.test_client() as client:
        response = client.post("/tiktok/photos", json={"url": "https://tiktok.com.example.org/photo/1"})
        assert response.status_code == 400
    parser = fotos._EnlacesFotos()
    parser.feed("""
        <img src="https://tikcdn.io/cover.webp">
        <a class="music" href="https://tikcdn.io/audio"></a>
        <a class="slide" href="https://tikcdn.io/foto-1"></a>
        <a class="slide" href="https://tikcdn.io/foto-1"></a>
        <a class="slide" href="https://example.org/foto-2"></a>
    """)
    assert list(parser.fotos) == ["https://tikcdn.io/foto-1"]
