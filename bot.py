"""Detecta oportunidades de vuelo y envía alertas mediante Telegram."""

import argparse
import logging
import os
import socket
import sqlite3
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import requests


sys.dont_write_bytecode = True
from radar import guardar_precios, obtener_precios


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
DB_PATH = os.path.join(BASE_DIR, "radar.db")
TELEGRAM_API_URL = "https://api.telegram.org"
TRAVELPAYOUTS_AUTOCOMPLETE_URL = (
    "https://autocomplete.travelpayouts.com/places2"
)
BOT_INSTANCE_LOCK = ("127.0.0.1", 18765)
AIRLINE_NAMES = {
    "H2": "Sky Airline",
    "H8": "SKY Airline Perú",
    "LA": "LATAM Airlines",
    "DM": "Arajet",
    "AV": "Avianca",
    "Y4": "Volaris",
}

LOGGER = logging.getLogger(__name__)


def enviar_alerta(mensaje: str, precio_id: int | None = None) -> None:
    """Envía un mensaje al chat de Telegram configurado en .env."""
    if not isinstance(mensaje, str) or not mensaje.strip():
        raise ValueError("El mensaje de la alerta no puede estar vacío.")
    if precio_id is not None and (
        not isinstance(precio_id, int) or isinstance(precio_id, bool) or precio_id < 1
    ):
        raise ValueError("precio_id debe ser un entero positivo.")

    datos: dict[str, Any] = {
        "chat_id": _leer_variable_env("TELEGRAM_CHAT_ID"),
        "text": mensaje,
    }
    if precio_id is not None:
        datos["reply_markup"] = construir_teclado(precio_id)
    _telegram_request("sendMessage", datos)


def construir_teclado(
    precio_id: int,
) -> dict[str, list[list[dict[str, str]]]]:
    """Construye el teclado inline asociado a un precio real."""
    return {
        "inline_keyboard": [
            [
                {"text": "📅 Agendar", "callback_data": f"agendar:{precio_id}"},
                {
                    "text": "📊 Ver historial",
                    "callback_data": f"historial:{precio_id}",
                },
            ],
            [
                {
                    "text": "🔎 Buscar otro destino",
                    "callback_data": "buscar:nuevo",
                }
            ],
        ]
    }


def _telegram_request(
    metodo: str,
    datos: dict[str, Any],
    request_timeout: int = 20,
) -> dict[str, Any]:
    """Ejecuta una llamada a Telegram y valida su respuesta real."""
    token = _leer_variable_env("TELEGRAM_TOKEN")
    url = f"{TELEGRAM_API_URL}/bot{token}/{metodo}"
    try:
        response = requests.post(url, json=datos, timeout=request_timeout)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Falló la conexión con Telegram durante {metodo}: "
            f"{type(exc).__name__}"
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        contenido = response.text.strip() or "respuesta vacía"
        raise RuntimeError(
            f"Telegram devolvió HTTP {response.status_code} sin JSON: {contenido}"
        ) from exc

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        descripcion = payload.get("description") if isinstance(payload, dict) else None
        detalle = descripcion if isinstance(descripcion, str) else str(payload)
        raise RuntimeError(
            f"Telegram devolvió HTTP {response.status_code} en {metodo}: {detalle}"
        )
    return payload


def crear_evento_calendar(
    origen: str,
    destino: str,
    fecha_vuelo: str,
    aerolinea: str,
    precio: float,
) -> str:
    """Crea un evento de vuelo en Google Calendar y devuelve su enlace."""
    if not isinstance(origen, str) or not origen.strip():
        raise ValueError("origen debe ser un texto no vacío.")
    if not isinstance(destino, str) or not destino.strip():
        raise ValueError("destino debe ser un texto no vacío.")
    if not isinstance(aerolinea, str) or not aerolinea.strip():
        raise ValueError("aerolinea debe ser un texto no vacío.")
    if not isinstance(precio, (int, float)) or isinstance(precio, bool):
        raise ValueError("precio debe ser numérico.")

    access_token = _obtener_access_token_google()
    calendar_id = quote(_leer_variable_env("GOOGLE_CALENDAR_ID"), safe="")
    inicio, fin = _periodo_evento(fecha_vuelo)
    evento = {
        "summary": f"Vuelo {origen.strip().upper()} -> {destino.strip().upper()}",
        "description": (
            f"Aerolínea: {_nombre_aerolinea(aerolinea.strip())}\n"
            f"Precio: USD {_formatear_precio(float(precio))}"
        ),
        "start": inicio,
        "end": fin,
    }

    try:
        response = requests.post(
            (
                "https://www.googleapis.com/calendar/v3/calendars/"
                f"{calendar_id}/events"
            ),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json=evento,
            timeout=20,
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Falló la conexión con Google Calendar: {exc}"
        ) from exc

    payload = _leer_json_google(response, "Google Calendar")
    if response.status_code not in (200, 201):
        raise RuntimeError(_mensaje_error_google(response, payload, "Google Calendar"))

    link = payload.get("htmlLink") if isinstance(payload, dict) else None
    if not isinstance(link, str) or not link:
        raise RuntimeError(
            "Google Calendar respondió correctamente, pero no devolvió htmlLink."
        )
    return link


def _obtener_access_token_google() -> str:
    """Renueva y devuelve un access token mediante el refresh token."""
    try:
        response = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": _leer_variable_env("GOOGLE_CLIENT_ID"),
                "client_secret": _leer_variable_env("GOOGLE_CLIENT_SECRET"),
                "refresh_token": _leer_variable_env("GOOGLE_REFRESH_TOKEN"),
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Falló la conexión con Google OAuth: {exc}") from exc

    payload = _leer_json_google(response, "Google OAuth")
    if response.status_code != 200:
        raise RuntimeError(_mensaje_error_google(response, payload, "Google OAuth"))

    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise RuntimeError(
            "Google OAuth respondió correctamente, pero no devolvió access_token."
        )
    return access_token


def _periodo_evento(fecha_vuelo: str) -> tuple[dict[str, str], dict[str, str]]:
    """Construye start/end para una fecha completa o una fecha con hora."""
    if not isinstance(fecha_vuelo, str) or not fecha_vuelo.strip():
        raise ValueError("fecha_vuelo debe ser un texto ISO no vacío.")

    valor = fecha_vuelo.strip()
    try:
        if "T" not in valor and " " not in valor:
            dia = date.fromisoformat(valor)
            return {"date": dia.isoformat()}, {
                "date": (dia + timedelta(days=1)).isoformat()
            }

        inicio = datetime.fromisoformat(valor.replace("Z", "+00:00"))
        if inicio.tzinfo is None:
            inicio = inicio.astimezone()
        fin = inicio + timedelta(hours=1)
        return {"dateTime": inicio.isoformat()}, {"dateTime": fin.isoformat()}
    except ValueError as exc:
        raise ValueError(
            "fecha_vuelo debe usar formato ISO, por ejemplo 2026-08-25 o "
            "2026-08-25T10:30:00-05:00."
        ) from exc


def _leer_json_google(response: requests.Response, servicio: str) -> Any:
    """Lee una respuesta JSON de Google o informa su contenido real."""
    try:
        return response.json()
    except ValueError as exc:
        contenido = response.text.strip() or "respuesta vacía"
        raise RuntimeError(
            f"{servicio} devolvió HTTP {response.status_code} sin JSON: {contenido}"
        ) from exc


def _mensaje_error_google(
    response: requests.Response,
    payload: Any,
    servicio: str,
) -> str:
    """Construye un error usando el mensaje real devuelto por Google."""
    detalle = "respuesta sin detalle"
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            detalle = str(error.get("message") or error)
        elif isinstance(error, str):
            descripcion = payload.get("error_description")
            detalle = f"{error}: {descripcion}" if descripcion else error
        elif payload:
            detalle = str(payload)
    return f"{servicio} devolvió HTTP {response.status_code}: {detalle}"


def ejecutar_bot(polling_timeout: int = 10) -> None:
    """Atiende botones y mensajes mediante long polling de Telegram."""
    if not isinstance(polling_timeout, int) or isinstance(polling_timeout, bool):
        raise ValueError("polling_timeout debe ser un entero.")
    if polling_timeout < 1 or polling_timeout > 10:
        raise ValueError("polling_timeout debe estar entre 1 y 10 segundos.")

    bloqueo_instancia = _adquirir_bloqueo_instancia_bot()
    chat_permitido = _leer_variable_env("TELEGRAM_CHAT_ID")
    estados: dict[str, str] = {}
    callbacks_procesados: dict[str, None] = {}
    offset: int | None = None
    LOGGER.info("Bot interactivo iniciado para atender botones y mensajes.")

    try:
        while True:
            datos: dict[str, Any] = {
                "timeout": polling_timeout,
                "allowed_updates": ["callback_query", "message"],
            }
            if offset is not None:
                datos["offset"] = offset

            try:
                payload = _telegram_request(
                    "getUpdates",
                    datos,
                    request_timeout=polling_timeout + 5,
                )
            except RuntimeError:
                LOGGER.exception("Falló una iteración de getUpdates.")
                time.sleep(3)
                continue

            updates = payload.get("result")
            if not isinstance(updates, list):
                LOGGER.error("Telegram devolvió 'result' con un tipo inesperado.")
                time.sleep(3)
                continue

            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                if isinstance(update_id, int) and not isinstance(update_id, bool):
                    offset = max(offset or 0, update_id + 1)
                callback = update.get("callback_query")
                callback_id = (
                    callback.get("id") if isinstance(callback, dict) else None
                )
                if isinstance(callback_id, str) and callback_id:
                    if callback_id in callbacks_procesados:
                        LOGGER.warning(
                            "Callback duplicado ignorado: %s.",
                            callback_id,
                        )
                        continue
                    callbacks_procesados[callback_id] = None
                    if len(callbacks_procesados) > 1_000:
                        callback_mas_antiguo = next(iter(callbacks_procesados))
                        del callbacks_procesados[callback_mas_antiguo]
                try:
                    _procesar_update(update, estados, chat_permitido)
                except (RuntimeError, ValueError, sqlite3.Error):
                    LOGGER.exception(
                        "No se pudo procesar el update %s.",
                        update_id,
                    )
    except KeyboardInterrupt:
        LOGGER.info("Bot detenido por el usuario")
    finally:
        bloqueo_instancia.close()


def _adquirir_bloqueo_instancia_bot() -> socket.socket:
    """Impide ejecutar dos procesos interactivos del bot simultáneamente."""
    bloqueo = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        bloqueo.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        bloqueo.bind(BOT_INSTANCE_LOCK)
    except OSError as exc:
        bloqueo.close()
        raise RuntimeError(
            "Ya hay una instancia de bot.py --interactivo ejecutándose."
        ) from exc
    return bloqueo


def _procesar_update(
    update: dict[str, Any],
    estados: dict[str, str],
    chat_permitido: str,
) -> None:
    """Distingue callbacks de botones y mensajes de texto."""
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        texto_confirmacion, mostrar_alerta = _procesar_callback(
            callback,
            estados,
            chat_permitido,
        )
        callback_id = callback.get("id")
        try:
            _responder_callback(
                callback_id,
                texto_confirmacion,
                mostrar_alerta=mostrar_alerta,
            )
        except RuntimeError as exc:
            LOGGER.warning(
                "La acción del callback %s se completó, pero Telegram no pudo "
                "confirmarlo: %s",
                callback_id,
                exc,
            )
        return

    message = update.get("message")
    if isinstance(message, dict):
        _procesar_mensaje(message, estados, chat_permitido)


def _procesar_callback(
    callback: dict[str, Any],
    estados: dict[str, str],
    chat_permitido: str,
) -> tuple[str, bool]:
    """Ejecuta un botón y devuelve el texto de confirmación posterior."""
    callback_id = callback.get("id")
    data = callback.get("data")
    message = callback.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None

    if not isinstance(callback_id, str) or not callback_id:
        raise ValueError("El callback de Telegram no contiene id.")
    if not isinstance(data, str) or not data:
        return "Acción inválida.", True
    if chat_id is None or str(chat_id) != str(chat_permitido):
        return "Chat no autorizado.", True

    LOGGER.info("Callback recibido: %s.", data)

    if data == "buscar:nuevo":
        estados[str(chat_id)] = "esperando_destino"
        _enviar_mensaje(
            chat_id,
            "¿A qué ciudad o departamento quieres viajar? "
            "(ej. Cusco; también puedes escribir CUZ)",
        )
        LOGGER.info("El chat autorizado quedó esperando un destino.")
        return "Destino solicitado.", False

    accion, separador, identificador = data.partition(":")
    if not separador or accion not in {"agendar", "historial"}:
        _enviar_mensaje(chat_id, "La acción solicitada no es válida.")
        return "Acción inválida.", True
    try:
        precio_id = int(identificador)
    except ValueError:
        _enviar_mensaje(chat_id, "El identificador del precio no es válido.")
        return "Identificador inválido.", True
    if precio_id < 1:
        _enviar_mensaje(chat_id, "El identificador del precio no es válido.")
        return "Identificador inválido.", True

    if accion == "agendar":
        _agendar_precio(chat_id, precio_id)
    else:
        _enviar_historial(chat_id, precio_id)
    return "Acción completada.", False


def _procesar_mensaje(
    message: dict[str, Any],
    estados: dict[str, str],
    chat_permitido: str,
) -> None:
    """Atiende el destino escrito después de solicitar una búsqueda."""
    chat = message.get("chat")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if chat_id is None or str(chat_id) != str(chat_permitido):
        return
    if estados.get(str(chat_id)) != "esperando_destino":
        return

    texto = message.get("text")
    termino = texto.strip() if isinstance(texto, str) else ""
    if not termino:
        _enviar_mensaje(
            chat_id,
            "Escribe el nombre de una ciudad o departamento, por ejemplo Cusco.",
        )
        return

    try:
        destino, nombre_destino = resolver_destino_iata(termino)
    except RuntimeError as exc:
        _enviar_mensaje(
            chat_id,
            f"No pude identificar ese destino: {exc} Inténtalo nuevamente.",
        )
        return

    estados.pop(str(chat_id), None)
    LOGGER.info(
        "Destino resuelto: %s -> %s (%s).",
        termino,
        nombre_destino,
        destino,
    )
    _buscar_nuevo_destino(chat_id, destino, nombre_destino)


def resolver_destino_iata(termino: str) -> tuple[str, str]:
    """Resuelve un nombre de lugar o código mediante Travelpayouts."""
    if not isinstance(termino, str) or not termino.strip():
        raise ValueError("El destino debe ser un texto no vacío.")

    termino = termino.strip()
    try:
        response = requests.get(
            TRAVELPAYOUTS_AUTOCOMPLETE_URL,
            params=[
                ("term", termino),
                ("locale", "es"),
                ("types[]", "city"),
                ("types[]", "airport"),
            ],
            timeout=20,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        detalle = getattr(exc.response, "text", "") if exc.response else ""
        mensaje = detalle.strip() or str(exc)
        raise RuntimeError(
            f"falló el autocompletado de Travelpayouts: {mensaje}"
        ) from exc

    try:
        lugares = response.json()
    except ValueError as exc:
        raise RuntimeError(
            "Travelpayouts no devolvió un JSON válido en el autocompletado."
        ) from exc
    if not isinstance(lugares, list):
        raise RuntimeError("Travelpayouts no devolvió una lista de destinos.")

    candidatos: list[tuple[str, str]] = []
    for lugar in lugares:
        if not isinstance(lugar, dict):
            continue
        codigo = lugar.get("code")
        nombre = lugar.get("name")
        if (
            isinstance(codigo, str)
            and len(codigo) == 3
            and codigo.isascii()
            and codigo.isalpha()
            and isinstance(nombre, str)
            and nombre.strip()
        ):
            candidatos.append((codigo.upper(), nombre.strip()))

    if not candidatos:
        raise RuntimeError(f"no se encontraron ciudades o aeropuertos para {termino!r}.")

    termino_comparable = _normalizar_nombre_lugar(termino)
    for codigo, nombre in candidatos:
        if _normalizar_nombre_lugar(nombre) == termino_comparable:
            return codigo, nombre
    for codigo, nombre in candidatos:
        if codigo.casefold() == termino.casefold():
            return codigo, nombre
    return candidatos[0]


def _normalizar_nombre_lugar(valor: str) -> str:
    """Normaliza un lugar para comparar nombres con o sin tildes."""
    descompuesto = unicodedata.normalize("NFKD", valor.strip().casefold())
    return "".join(
        caracter
        for caracter in descompuesto
        if not unicodedata.combining(caracter)
    )


def _responder_callback(
    callback_id: str,
    texto: str,
    mostrar_alerta: bool = False,
) -> None:
    """Confirma un callback para detener el indicador de Telegram."""
    _telegram_request(
        "answerCallbackQuery",
        {
            "callback_query_id": callback_id,
            "text": texto,
            "show_alert": mostrar_alerta,
        },
    )


def _enviar_mensaje(
    chat_id: int | str,
    texto: str,
    teclado: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía una respuesta de texto a un chat autorizado."""
    datos: dict[str, Any] = {"chat_id": chat_id, "text": texto}
    if teclado is not None:
        datos["reply_markup"] = teclado
    _telegram_request("sendMessage", datos)


def _agendar_precio(chat_id: int | str, precio_id: int) -> None:
    """Crea el evento asociado a una fila real de precios."""
    try:
        precio = _obtener_precio_por_id(precio_id)
        link = crear_evento_calendar(
            precio["origen"],
            precio["destino"],
            precio["fecha_vuelo"],
            precio["aerolinea"],
            float(precio["precio"]),
        )
    except (RuntimeError, ValueError, sqlite3.Error) as exc:
        _enviar_mensaje(chat_id, f"No se pudo crear el evento: {exc}")
        return
    _enviar_mensaje(chat_id, f"Evento creado correctamente:\n{link}")
    LOGGER.info("Evento creado para el precio id=%s: %s", precio_id, link)


def _enviar_historial(chat_id: int | str, precio_id: int) -> None:
    """Responde con los cinco registros más recientes de la ruta."""
    try:
        referencia = _obtener_precio_por_id(precio_id)
        with sqlite3.connect(DB_PATH) as connection:
            connection.row_factory = sqlite3.Row
            registros = connection.execute(
                """
                SELECT precio, moneda, aerolinea, escalas,
                       fecha_vuelo, fecha_consulta
                FROM precios
                WHERE ruta_id = ?
                ORDER BY fecha_consulta DESC, id DESC
                LIMIT 5
                """,
                (referencia["ruta_id"],),
            ).fetchall()
    except sqlite3.Error as exc:
        _enviar_mensaje(chat_id, f"No se pudo consultar el historial: {exc}")
        return

    if not registros:
        _enviar_mensaje(chat_id, "No hay precios registrados para esta ruta.")
        return

    lineas = [
        f"Últimos precios de {referencia['origen']} -> {referencia['destino']}:"
    ]
    for registro in registros:
        escalas = int(registro["escalas"])
        fecha_formateada, hora_formateada = _formatear_fecha_hora_vuelo(
            registro["fecha_vuelo"]
        )
        fecha_consulta, hora_consulta = _formatear_fecha_hora_vuelo(
            registro["fecha_consulta"]
        )
        texto_escalas = (
            "directo" if escalas == 0 else (
                "1 escala" if escalas == 1 else f"{escalas} escalas"
            )
        )
        lineas.append(
            "\n"
            f"• {registro['moneda']} {_formatear_precio(float(registro['precio']))}"
            f" · {_nombre_aerolinea(registro['aerolinea'])}"
            f" · {texto_escalas}"
            f"\n  Fecha del vuelo: {fecha_formateada}"
            f"\n  Hora: {hora_formateada}"
            f"\n  Fecha de consulta: {fecha_consulta}"
            f"\n  Hora de consulta: {hora_consulta}"
        )
    _enviar_mensaje(chat_id, "\n".join(lineas))
    LOGGER.info(
        "Historial enviado para el precio id=%s con %s registros.",
        precio_id,
        len(registros),
    )


def _obtener_precio_por_id(precio_id: int) -> dict[str, Any]:
    """Obtiene una observación y su ruta mediante el ID de precios."""
    with sqlite3.connect(DB_PATH) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT p.id, p.ruta_id, p.precio, p.moneda, p.aerolinea,
                   p.escalas, p.fecha_vuelo, p.fecha_consulta,
                   r.origen, r.destino
            FROM precios AS p
            JOIN rutas AS r ON r.id = p.ruta_id
            WHERE p.id = ?
            """,
            (precio_id,),
        ).fetchone()
    if row is None:
        raise ValueError(f"No existe un precio con id {precio_id}.")
    return dict(row)


def _obtener_id_precio_guardado(
    origen: str,
    destino: str,
    fecha_vuelo: str,
) -> int:
    """Obtiene el ID persistido de un vuelo después de guardarlo."""
    with sqlite3.connect(DB_PATH) as connection:
        row = connection.execute(
            """
            SELECT p.id
            FROM precios AS p
            JOIN rutas AS r ON r.id = p.ruta_id
            WHERE r.origen = ? AND r.destino = ? AND p.fecha_vuelo = ?
            ORDER BY p.fecha_consulta DESC, p.id DESC
            LIMIT 1
            """,
            (origen, destino, fecha_vuelo),
        ).fetchone()
    if row is None:
        raise RuntimeError(
            "No fue posible localizar el precio guardado para construir el teclado."
        )
    return int(row[0])


def _buscar_nuevo_destino(
    chat_id: int | str,
    destino: str,
    nombre_destino: str | None = None,
) -> None:
    """Consulta, guarda y responde el precio mínimo de LIM al destino."""
    destino_mostrado = (
        f"{nombre_destino} ({destino})" if nombre_destino else destino
    )
    try:
        resultados, moneda = obtener_precios("LIM", destino)
        if not resultados:
            _enviar_mensaje(
                chat_id,
                f"Travelpayouts no encontró precios para LIM -> {destino_mostrado}.",
            )
            return
        insertadas, omitidas = guardar_precios(
            "LIM",
            destino,
            resultados,
            moneda,
        )
        candidatos = [
            item for item in resultados
            if isinstance(item.get("price"), (int, float))
            and not isinstance(item.get("price"), bool)
        ]
        if not candidatos:
            raise RuntimeError("Travelpayouts no devolvió precios numéricos.")
        mejor = min(candidatos, key=lambda item: float(item["price"]))
        aerolinea = str(mejor.get("airline", "Código desconocido"))
        escalas = mejor.get("transfers")
        fecha_vuelo = mejor.get("departure_at")
        precio_id = _obtener_id_precio_guardado("LIM", destino, str(fecha_vuelo))
        fecha_formateada, hora_formateada = _formatear_fecha_hora_vuelo(
            fecha_vuelo
        )
    except (RuntimeError, ValueError, sqlite3.Error) as exc:
        _enviar_mensaje(chat_id, f"No se pudo completar la búsqueda: {exc}")
        return

    texto_escalas = (
        "vuelo directo" if escalas == 0 else (
            "1 escala" if escalas == 1 else f"{escalas} escalas"
        )
    )
    _enviar_mensaje(
        chat_id,
        "\n".join(
            [
                f"Mejor precio encontrado para LIM -> {destino_mostrado}",
                f"Precio: {moneda} {_formatear_precio(float(mejor['price']))}",
                f"Aerolínea: {_nombre_aerolinea(aerolinea)}",
                f"Escalas: {texto_escalas}",
                f"Fecha del vuelo: {fecha_formateada}",
                f"Hora: {hora_formateada}",
                f"Guardadas: {insertadas} · Omitidas por duplicado: {omitidas}",
            ]
        ),
        construir_teclado(precio_id),
    )
    LOGGER.info(
        "Búsqueda LIM -> %s completada: %s %s; nuevas=%s, omitidas=%s.",
        destino,
        moneda,
        _formatear_precio(float(mejor["price"])),
        insertadas,
        omitidas,
    )


def detectar_oportunidades() -> int:
    """Detecta oportunidades recientes y devuelve las alertas enviadas."""
    if not os.path.exists(DB_PATH):
        raise RuntimeError("No existe radar.db; ejecuta radar.py primero.")

    alertas_enviadas = 0
    with sqlite3.connect(DB_PATH) as connection:
        connection.row_factory = sqlite3.Row
        rutas = connection.execute(
            """
            SELECT id, origen, destino, precio_objetivo
            FROM rutas
            WHERE activa = 1
            ORDER BY id
            """
        ).fetchall()

        for ruta in rutas:
            oportunidad = _obtener_oportunidad(connection, ruta)
            if oportunidad is None:
                continue

            mensaje = _formatear_oportunidad(oportunidad)
            try:
                enviar_alerta(mensaje, int(oportunidad["precio_id"]))
            except (RuntimeError, ValueError):
                LOGGER.exception(
                    "No se pudo enviar la alerta para %s -> %s.",
                    ruta["origen"],
                    ruta["destino"],
                )
                continue

            alertas_enviadas += 1
            LOGGER.info(
                "Alerta enviada para %s -> %s por %s %s.",
                ruta["origen"],
                ruta["destino"],
                oportunidad["moneda"],
                _formatear_precio(oportunidad["precio"]),
            )

    return alertas_enviadas


def _obtener_oportunidad(
    connection: sqlite3.Connection,
    ruta: sqlite3.Row,
) -> dict[str, Any] | None:
    """Devuelve la mejor oferta del lote reciente si supera algún criterio."""
    fecha_reciente = connection.execute(
        "SELECT MAX(fecha_consulta) FROM precios WHERE ruta_id = ?",
        (ruta["id"],),
    ).fetchone()[0]
    if fecha_reciente is None:
        return None

    precio_reciente = connection.execute(
        """
        SELECT id, precio, moneda, aerolinea, escalas, fecha_vuelo, fecha_consulta
        FROM precios
        WHERE ruta_id = ? AND fecha_consulta = ?
        ORDER BY precio ASC, id ASC
        LIMIT 1
        """,
        (ruta["id"], fecha_reciente),
    ).fetchone()
    if precio_reciente is None:
        return None

    minimo_previo = connection.execute(
        """
        SELECT MIN(precio)
        FROM precios
        WHERE ruta_id = ? AND fecha_consulta < ?
        """,
        (ruta["id"], fecha_reciente),
    ).fetchone()[0]

    precio = float(precio_reciente["precio"])
    precio_objetivo = ruta["precio_objetivo"]
    bajo_objetivo = precio_objetivo is not None and precio < float(precio_objetivo)
    nuevo_minimo = minimo_previo is not None and precio < float(minimo_previo)
    if not bajo_objetivo and not nuevo_minimo:
        return None

    return {
        "precio_id": int(precio_reciente["id"]),
        "origen": ruta["origen"],
        "destino": ruta["destino"],
        "precio": precio,
        "moneda": precio_reciente["moneda"],
        "aerolinea": precio_reciente["aerolinea"],
        "escalas": int(precio_reciente["escalas"]),
        "fecha_vuelo": precio_reciente["fecha_vuelo"],
        "precio_objetivo": (
            float(precio_objetivo) if precio_objetivo is not None else None
        ),
        "minimo_previo": float(minimo_previo) if minimo_previo is not None else None,
        "bajo_objetivo": bajo_objetivo,
        "nuevo_minimo": nuevo_minimo,
    }


def _formatear_oportunidad(oportunidad: dict[str, Any]) -> str:
    """Construye el mensaje legible de una oportunidad detectada."""
    fecha_formateada, hora_formateada = _formatear_fecha_hora_vuelo(
        oportunidad["fecha_vuelo"]
    )
    escalas = oportunidad["escalas"]
    texto_escalas = "vuelo directo" if escalas == 0 else (
        "1 escala" if escalas == 1 else f"{escalas} escalas"
    )
    motivos = []
    if oportunidad["bajo_objetivo"]:
        motivos.append(
            "está por debajo del objetivo de "
            f"{oportunidad['moneda']} "
            f"{_formatear_precio(oportunidad['precio_objetivo'])}"
        )
    if oportunidad["nuevo_minimo"]:
        motivos.append(
            "es menor que el mínimo histórico previo de "
            f"{oportunidad['moneda']} "
            f"{_formatear_precio(oportunidad['minimo_previo'])}"
        )

    return "\n".join(
        [
            "✈️ Oportunidad de vuelo detectada",
            f"Ruta: {oportunidad['origen']} -> {oportunidad['destino']}",
            (
                f"Precio: {oportunidad['moneda']} "
                f"{_formatear_precio(oportunidad['precio'])}"
            ),
            f"Aerolínea: {_nombre_aerolinea(oportunidad['aerolinea'])}",
            f"Escalas: {texto_escalas}",
            f"Fecha del vuelo: {fecha_formateada}",
            f"Hora: {hora_formateada}",
            f"Motivo: {'; '.join(motivos)}.",
        ]
    )


def _formatear_precio(precio: float) -> str:
    """Formatea un importe con dos decimales solo cuando son necesarios."""
    return f"{precio:,.2f}".rstrip("0").rstrip(".")


def _formatear_fecha_hora_vuelo(fecha_vuelo: object) -> tuple[str, str]:
    """Convierte un timestamp ISO en fecha y hora legibles."""
    if not isinstance(fecha_vuelo, str) or not fecha_vuelo.strip():
        raise ValueError("La fecha del vuelo no es un timestamp ISO válido.")
    try:
        instante = datetime.fromisoformat(
            fecha_vuelo.strip().replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError(
            f"La fecha del vuelo no tiene formato ISO válido: {fecha_vuelo}"
        ) from exc
    return instante.strftime("%d/%m/%Y"), instante.strftime("%H:%M")


def _nombre_aerolinea(codigo: str) -> str:
    """Devuelve el nombre conocido o conserva el código como respaldo."""
    return AIRLINE_NAMES.get(codigo, codigo)


def _leer_variable_env(nombre: str) -> str:
    """Lee una variable directamente desde el .env del proyecto."""
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as env_file:
            for raw_line in env_file:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() != nombre:
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if value:
                    return value
                raise RuntimeError(f"La variable {nombre} está vacía en .env.")
    except OSError as exc:
        raise RuntimeError("No fue posible leer el archivo .env.") from exc

    raise RuntimeError(f"La variable {nombre} no existe en .env.")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Detecta oportunidades o atiende el bot interactivo."
    )
    parser.add_argument(
        "--interactivo",
        action="store_true",
        help="Atiende botones y mensajes mediante long polling.",
    )
    argumentos = parser.parse_args()

    if argumentos.interactivo:
        ejecutar_bot()
        raise SystemExit(0)

    try:
        total_alertas = detectar_oportunidades()
    except (RuntimeError, sqlite3.Error):
        LOGGER.exception("No fue posible completar la detección de oportunidades.")
        raise SystemExit(1)
    print(f"Alertas enviadas: {total_alertas}")
