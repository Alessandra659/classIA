"""Consulta precios de Travelpayouts y guarda el histórico en SQLite."""

import os
import sqlite3
from datetime import datetime

import requests


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
DB_PATH = os.path.join(BASE_DIR, "radar.db")
PRICES_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"


def obtener_precios(
    origen: str,
    destino: str,
) -> tuple[list[dict[str, object]], str]:
    """Obtiene la lista original de vuelos y la moneda raíz de la respuesta."""
    origen = _normalizar_iata(origen, "origen")
    destino = _normalizar_iata(destino, "destino")
    token = _leer_variable_env("FLIGHT_API_TOKEN")

    try:
        response = requests.get(
            PRICES_URL,
            params={
                "origin": origen,
                "destination": destino,
                "currency": "USD",
                "sorting": "price",
                "limit": 30,
                "page": 1,
            },
            headers={"X-Access-Token": token},
            timeout=30,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError("Falló la consulta de precios a Travelpayouts.") from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("Travelpayouts no devolvió un JSON válido.") from exc

    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError("Travelpayouts devolvió una respuesta sin éxito.")

    resultados = payload.get("data")
    moneda = payload.get("currency")
    if not isinstance(resultados, list):
        raise RuntimeError("El campo raíz 'data' no es una lista.")
    if not isinstance(moneda, str) or not moneda:
        raise RuntimeError("El campo raíz 'currency' no es válido.")
    if not all(isinstance(resultado, dict) for resultado in resultados):
        raise RuntimeError("El campo raíz 'data' contiene elementos no válidos.")

    return resultados, moneda


def guardar_precios(
    origen: str,
    destino: str,
    resultados: list[dict[str, object]],
    moneda: str,
) -> tuple[int, int]:
    """Guarda precios nuevos y devuelve cantidades insertadas y duplicadas."""
    origen = _normalizar_iata(origen, "origen")
    destino = _normalizar_iata(destino, "destino")
    if not isinstance(moneda, str) or not moneda.strip():
        raise ValueError("moneda debe ser un texto no vacío.")

    fecha_consulta = datetime.now().astimezone().isoformat(timespec="seconds")
    insertados = 0
    duplicados = 0

    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        _crear_esquema(connection)

        connection.execute(
            """
            INSERT OR IGNORE INTO rutas (
                origen,
                destino,
                activa,
                precio_objetivo
            )
            VALUES (?, ?, 1, NULL)
            """,
            (origen, destino),
        )
        row = connection.execute(
            "SELECT id FROM rutas WHERE origen = ? AND destino = ?",
            (origen, destino),
        ).fetchone()
        if row is None:
            raise RuntimeError("No fue posible obtener la ruta desde SQLite.")
        ruta_id = int(row[0])

        for resultado in resultados:
            precio, aerolinea, escalas, fecha_vuelo = _validar_resultado(
                resultado,
                origen,
                destino,
            )
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO precios (
                    ruta_id,
                    precio,
                    moneda,
                    aerolinea,
                    escalas,
                    fecha_vuelo,
                    fecha_consulta
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ruta_id,
                    precio,
                    moneda.upper(),
                    aerolinea,
                    escalas,
                    fecha_vuelo,
                    fecha_consulta,
                ),
            )
            if cursor.rowcount == 1:
                insertados += 1
            else:
                duplicados += 1

    return insertados, duplicados


def _crear_esquema(connection: sqlite3.Connection) -> None:
    """Crea las tablas y la restricción diaria contra duplicados."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS rutas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            origen TEXT NOT NULL,
            destino TEXT NOT NULL,
            activa INTEGER NOT NULL DEFAULT 1 CHECK (activa IN (0, 1)),
            precio_objetivo REAL,
            UNIQUE (origen, destino)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS precios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ruta_id INTEGER NOT NULL,
            precio REAL NOT NULL,
            moneda TEXT NOT NULL,
            aerolinea TEXT NOT NULL,
            escalas INTEGER NOT NULL CHECK (escalas >= 0),
            fecha_vuelo TEXT NOT NULL,
            fecha_consulta TEXT NOT NULL,
            FOREIGN KEY (ruta_id) REFERENCES rutas(id)
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS precios_ruta_vuelo_dia_unique
        ON precios (
            ruta_id,
            fecha_vuelo,
            substr(fecha_consulta, 1, 10)
        )
        """
    )


def _validar_resultado(
    resultado: dict[str, object],
    origen: str,
    destino: str,
) -> tuple[float, str, int, str]:
    """Valida los campos confirmados en el JSON real de Travelpayouts."""
    if resultado.get("origin") != origen or resultado.get("destination") != destino:
        raise ValueError("Un vuelo no corresponde a la ruta solicitada.")

    precio = resultado.get("price")
    aerolinea = resultado.get("airline")
    escalas = resultado.get("transfers")
    fecha_vuelo = resultado.get("departure_at")

    if not isinstance(precio, (int, float)) or isinstance(precio, bool):
        raise ValueError("El campo 'price' no es numérico.")
    if not isinstance(aerolinea, str) or not aerolinea:
        raise ValueError("El campo 'airline' no es válido.")
    if not isinstance(escalas, int) or isinstance(escalas, bool) or escalas < 0:
        raise ValueError("El campo 'transfers' no es un entero válido.")
    if not isinstance(fecha_vuelo, str) or not fecha_vuelo:
        raise ValueError("El campo 'departure_at' no es válido.")

    return float(precio), aerolinea, escalas, fecha_vuelo


def _leer_variable_env(nombre: str) -> str:
    """Lee una variable directamente desde el archivo .env del proyecto."""
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as env_file:
            for raw_line in env_file:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() == nombre:
                    value = value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    if not value:
                        raise RuntimeError(f"La variable {nombre} está vacía en .env.")
                    return value
    except OSError as exc:
        raise RuntimeError("No fue posible leer el archivo .env.") from exc

    raise RuntimeError(f"La variable {nombre} no existe en .env.")


def _normalizar_iata(codigo: str, campo: str) -> str:
    """Normaliza y valida un código IATA de tres letras."""
    if not isinstance(codigo, str):
        raise ValueError(f"{campo} debe ser texto.")
    codigo = codigo.strip().upper()
    if len(codigo) != 3 or not codigo.isalpha() or not codigo.isascii():
        raise ValueError(f"{campo} debe ser un código IATA de tres letras.")
    return codigo


if __name__ == "__main__":
    vuelos, moneda_raiz = obtener_precios("LIM", "MAD")
    nuevas, omitidas = guardar_precios("LIM", "MAD", vuelos, moneda_raiz)
    print(f"Filas nuevas insertadas: {nuevas}")
    print(f"Filas omitidas por duplicado: {omitidas}")
