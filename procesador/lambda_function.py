import json
import logging
import os
import re
import ssl
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote_plus

import boto3
import pg8000.dbapi


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)
s3 = boto3.client("s3")


INSERT_SQL = (
    "INSERT INTO schciteldo.anuncios_arriendo ("
    "tipo_inmueble, ciudad, barrio, conjunto_edificio, area, piso, "
    "habitaciones, banos, parqueaderos, estrato, valor_mensual, "
    "administracion_mensual, incluye_administracion, fuente, fecha_captura"
    ") VALUES ("
    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "COALESCE(%s, NOW())"
    ")"
)


def _fold(value):
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9]+", " ", normalized).strip().upper()


def _field_value(text, label):
    target = _fold(label)
    lines = [line.strip() for line in text.splitlines()]

    for index, line in enumerate(lines):
        if _fold(line) == target:
            for candidate in lines[index + 1:]:
                if candidate:
                    return candidate
            return None

        if ":" in line:
            prefix, value = line.split(":", 1)
            if _fold(prefix) == target and value.strip():
                return value.strip()

    return None


def _decimal(value):
    if value is None:
        return None

    token = re.sub(r"[^0-9,.-]", "", str(value))
    if not token or not re.search(r"\d", token):
        return None

    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif token.count(".") > 1:
        token = token.replace(".", "")
    elif token.count(",") > 1:
        token = token.replace(",", "")
    elif "." in token:
        left, right = token.rsplit(".", 1)
        token = left + right if len(right) == 3 else left + "." + right
    elif "," in token:
        left, right = token.rsplit(",", 1)
        token = left + right if len(right) == 3 else left + "." + right

    try:
        return Decimal(token)
    except InvalidOperation:
        return None


def _integer(value):
    number = _decimal(value)
    return int(number) if number is not None else None


def _prices(text):
    admin_match = re.search(
        r"(?im)^[ \t]*Administraci[oó]n[ \t]*:[ \t]*\$?[ \t]*(?P<amount>\d[\d.,]*)",
        text,
    )
    administration = _decimal(admin_match.group("amount")) if admin_match else None
    before_admin = text[:admin_match.start()] if admin_match else text.split("Facts and Features", 1)[0]

    rent = None
    for line in before_admin.splitlines():
        match = re.fullmatch(r"[ \t]*(?:COP[ \t]*)?(?:\$[ \t]*)?(\d[\d.,]*)[ \t]*", line)
        if match and len(re.sub(r"\D", "", match.group(1))) >= 5:
            rent = _decimal(match.group(1))
            break

    if rent is None:
        match = re.search(
            r"(?im)(?:canon(?: mensual)?|valor mensual|precio)(?: de arriendo)?[ \t]*:?[ \t]*\$?[ \t]*(\d[\d.,]*)",
            text,
        )
        if match:
            rent = _decimal(match.group(1))

    return rent, administration


def _capture_time(event_record):
    value = event_record.get("eventTime")
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _connect():
    required = ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise ValueError("Faltan variables de entorno: " + ", ".join(missing))

    return pg8000.dbapi.connect(
        host=os.environ["DB_HOST"],
        port=int(os.getenv("DB_PORT", "5432")),
        database=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        ssl_context=ssl.create_default_context(),
        timeout=10,
    )


def _find_barrio_id(cursor, barrio_nombre):
    if not barrio_nombre:
        return None
    cursor.execute(
        "SELECT id FROM schciteldo.barrios "
        "WHERE LOWER(BTRIM(nombre)) = LOWER(BTRIM(%s)) LIMIT 1",
        (barrio_nombre,),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _as_records(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("anuncios"), list):
        return payload["anuncios"]
    if isinstance(payload, dict):
        return [payload]
    raise ValueError("El JSON debe ser una lista de anuncios o un anuncio")


def _map_listing(record):
    text = record.get("texto_ficha") or ""
    tipo = (record.get("tipo_busqueda") or "").strip().lower() or None
    rent, administration = _prices(text)

    floor = None
    if tipo in {"apartamento", "apartaestudio"}:
        floor = _integer(_field_value(text, "Nivel o pisos"))

    return {
        "tipo_inmueble": tipo,
        "ciudad": (_field_value(text, "Ciudad") or "").strip().title() or None,
        "barrio_nombre": (_field_value(text, "Barrio") or "").strip().title() or None,
        "conjunto_edificio": None,
        "area": _decimal(_field_value(text, "Área")),
        "piso": floor,
        "habitaciones": _integer(_field_value(text, "Habitaciones")),
        "banos": _integer(_field_value(text, "Baños")),
        "parqueaderos": _integer(_field_value(text, "Parqueaderos")),
        "estrato": _integer(_field_value(text, "Estrato")),
        "valor_mensual": rent,
        "administracion_mensual": administration,
        "incluye_administracion": None,
        "fuente": (record.get("fuente") or "").strip() or None,
    }


def lambda_handler(event, context):
    event_records = event.get("Records", [])
    if not event_records:
        raise ValueError("El evento no contiene objetos S3")

    connection = _connect()
    inserted = 0
    skipped = 0

    try:
        cursor = connection.cursor()
        for event_record in event_records:
            if event_record.get("eventSource") != "aws:s3":
                logger.warning("Evento ignorado: source=%s", event_record.get("eventSource"))
                continue

            bucket = event_record["s3"]["bucket"]["name"]
            key = unquote_plus(event_record["s3"]["object"]["key"])
            capture_time = _capture_time(event_record)

            response = s3.get_object(Bucket=bucket, Key=key)
            payload = json.loads(response["Body"].read())
            listings = _as_records(payload)
            logger.info("Archivo leído: s3://%s/%s anuncios=%s", bucket, key, len(listings))

            for raw in listings:
                if not isinstance(raw, dict):
                    skipped += 1
                    logger.warning("Registro ignorado por formato inválido: key=%s", key)
                    continue

                listing = _map_listing(raw)
                barrio_nombre = listing.pop("barrio_nombre")
                barrio_id = _find_barrio_id(cursor, barrio_nombre)
                if barrio_id is None and barrio_nombre:
                    listing["conjunto_edificio"] = barrio_nombre
                    logger.warning("Barrio sin coincidencia; se guardará el texto en conjunto_edificio: barrio=%s key=%s", barrio_nombre, key)

                cursor.execute(
                    INSERT_SQL,
                    (
                        listing["tipo_inmueble"],
                        listing["ciudad"],
                        barrio_id,
                        listing["conjunto_edificio"],
                        listing["area"],
                        listing["piso"],
                        listing["habitaciones"],
                        listing["banos"],
                        listing["parqueaderos"],
                        listing["estrato"],
                        listing["valor_mensual"],
                        listing["administracion_mensual"],
                        listing["incluye_administracion"],
                        listing["fuente"],
                        capture_time,
                    ),
                )
                inserted += 1

        connection.commit()
        logger.info(
            "Carga finalizada: request_id=%s insertados=%s omitidos=%s",
            getattr(context, "aws_request_id", "local"),
            inserted,
            skipped,
        )
        return {"statusCode": 200, "insertados": inserted, "omitidos": skipped}
    except Exception:
        connection.rollback()
        logger.exception("Falló la inserción de anuncios")
        raise
    finally:
        try:
            connection.close()
        except Exception:
            logger.exception("Error cerrando conexión PostgreSQL")
