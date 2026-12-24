import json
import logging
import os
import time
from datetime import datetime, timezone

import boto3
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)
logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))

BASE_URL = (os.getenv("BASE_URL") or "").rstrip("/")
TIPOS = ["apartamento", "apartaestudio", "casa"]
MAX_PAGINAS = int(os.getenv("MAX_PAGINAS", "10"))
S3_BUCKET = os.getenv("S3_BUCKET")
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL") or None
S3_PREFIX = os.getenv("S3_PREFIX", "anuncios/").strip("/")


def esperar_listado(page):
    try:
        page.get_by_text("Mostrando resultados").wait_for(timeout=30000)
    except PlaywrightTimeoutError:
        logger.warning("Timeout esperando que cargue el listado")


def obtener_enlaces(page):
    enlaces = page.locator('a[href*="/inmuebles/"]').evaluate_all(
        """links => links.map(a => ({
            href: a.href.split('?')[0],
            titulo: (a.innerText || a.getAttribute('aria-label') || '').trim()
        }))"""
    )

    unicos = {}

    for enlace in enlaces:
        url = enlace["href"]
        url_lower = url.lower()

        if any(f"{tipo}-en-arriendo" in url_lower for tipo in TIPOS):
            unicos[url] = {
                "url": url,
                "titulo": enlace["titulo"]
            }

    return list(unicos.values())


def leer_ficha(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=60000)

    try:
        page.get_by_text("Facts and Features").wait_for(timeout=20000)
    except PlaywrightTimeoutError:
        logger.warning("Timeout esperando la sección de características: %s", url)

    return page.locator("body").inner_text()


def extraer_anuncios():
    if not BASE_URL:
        raise ValueError("Configura la variable de entorno BASE_URL")

    anuncios = {}

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--single-process",
                "--disable-gpu",
            ],
        )
        page = browser.new_page()

        for tipo in TIPOS:
            for numero_pagina in range(1, MAX_PAGINAS + 1):
                url_listado = (
                    f"{BASE_URL}/busqueda/pagina/{numero_pagina}"
                    f"/gestion/arriendo/tipo/{tipo}/ciudad/tunja"
                )

                logger.info("Revisando listado: tipo=%s pagina=%s url=%s", tipo, numero_pagina, url_listado)
                page.goto(
                    url_listado,
                    wait_until="domcontentloaded",
                    timeout=60000
                )
                esperar_listado(page)

                enlaces = obtener_enlaces(page)

                if not enlaces:
                    logger.info("Listado sin anuncios: tipo=%s pagina=%s", tipo, numero_pagina)
                    break

                for anuncio in enlaces:
                    url = anuncio["url"]

                    if url in anuncios:
                        continue

                    logger.debug("Leyendo anuncio: titulo=%r url=%s", anuncio["titulo"], url)

                    try:
                        texto = leer_ficha(page, url)
                        anuncios[url] = {
                            "tipo_busqueda": tipo,
                            "titulo": anuncio["titulo"],
                            "url": url,
                            "texto_ficha": texto,
                            "fuente": "Atos Inmobiliaria"
                        }
                        time.sleep(1)
                    except Exception:
                        logger.exception("Error leyendo anuncio: %s", url)

        browser.close()

    logger.info("Extracción finalizada: anuncios=%s", len(anuncios))
    return list(anuncios.values())


def lambda_handler(event, context):
    if not S3_BUCKET:
        raise ValueError("Configura la variable de entorno S3_BUCKET")

    request_id = getattr(context, "aws_request_id", "local")
    logger.info("Iniciando ejecución Lambda: request_id=%s bucket=%s prefix=%s", request_id, S3_BUCKET, S3_PREFIX)
    registros = extraer_anuncios()
    ahora = datetime.now(timezone.utc)
    contenido = json.dumps(registros, ensure_ascii=False, indent=2).encode("utf-8")
    nombre_archivo = f"anuncios_{ahora.strftime('%Y%m%d_%H%M%S')}.json"
    clave = f"{S3_PREFIX}/{nombre_archivo}" if S3_PREFIX else nombre_archivo
    s3 = boto3.client("s3", endpoint_url=S3_ENDPOINT_URL)
    s3.put_object(
        Bucket=S3_BUCKET,
        Key=clave,
        Body=contenido,
        ContentType="application/json; charset=utf-8",
    )
    logger.info("Archivo guardado en S3: anuncios=%s s3://%s/%s", len(registros), S3_BUCKET, clave)
    return {"statusCode": 200, "bucket": S3_BUCKET, "key": clave, "anuncios": len(registros)}


if __name__ == "__main__":
    if S3_BUCKET:
        logger.info("Resultado de ejecución local: %s", lambda_handler({}, None))
    else:
        datos = extraer_anuncios()
        nombre_archivo = f"anuncios_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
        with open(nombre_archivo, "w", encoding="utf-8") as archivo:
            json.dump(datos, archivo, ensure_ascii=False, indent=2)
        logger.info("Archivo local guardado: anuncios=%s archivo=%s", len(datos), nombre_archivo)
