"""Servidor HTTP y API interna del Radar de Vuelos."""

import argparse
import json
import logging
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "radar.db")
INDEX_PATH = os.path.join(BASE_DIR, "index.html")

logger = logging.getLogger(__name__)


class RadarRequestHandler(BaseHTTPRequestHandler):
    """Atiende la API JSON y el archivo index.html."""

    def end_headers(self) -> None:
        """Agrega encabezados CORS básicos a todas las respuestas."""
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        super().end_headers()

    def do_OPTIONS(self) -> None:
        """Responde las solicitudes CORS de verificación previa."""
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        """Enruta solicitudes GET hacia la API o el panel estático."""
        parsed_url = urlparse(self.path)
        try:
            if parsed_url.path == "/":
                self._servir_index()
            elif parsed_url.path == "/api/rutas":
                self._listar_rutas()
            elif parsed_url.path == "/api/precios":
                self._listar_precios(parse_qs(parsed_url.query))
            else:
                self._enviar_json(404, {"error": "Recurso no encontrado."})
        except sqlite3.Error as exc:
            logger.exception("Error de SQLite al atender %s", self.path)
            self._enviar_json(500, {"error": f"Error de base de datos: {exc}"})
        except OSError as exc:
            logger.exception("Error de archivo al atender %s", self.path)
            self._enviar_json(500, {"error": f"Error interno de archivo: {exc}"})
        except Exception:
            logger.exception("Error inesperado al atender %s", self.path)
            self._enviar_json(500, {"error": "Error interno del servidor."})

    def _listar_rutas(self) -> None:
        """Devuelve todas las rutas registradas."""
        rows = self._consultar(
            """
            SELECT id, origen, destino, activa, precio_objetivo
            FROM rutas
            ORDER BY id
            """
        )
        self._enviar_json(200, rows)

    def _listar_precios(self, query: dict[str, list[str]]) -> None:
        """Devuelve el histórico ordenado de una ruta."""
        values = query.get("ruta_id")
        if not values or len(values) != 1:
            self._enviar_json(
                400,
                {"error": "Debes indicar un único parámetro ruta_id."},
            )
            return

        try:
            ruta_id = int(values[0])
        except ValueError:
            self._enviar_json(400, {"error": "ruta_id debe ser un entero."})
            return
        if ruta_id <= 0:
            self._enviar_json(400, {"error": "ruta_id debe ser mayor que cero."})
            return

        rows = self._consultar(
            """
            SELECT
                id,
                ruta_id,
                precio,
                moneda,
                aerolinea,
                escalas,
                fecha_vuelo,
                fecha_consulta
            FROM precios
            WHERE ruta_id = ?
            ORDER BY fecha_consulta, id
            """,
            (ruta_id,),
        )
        self._enviar_json(200, rows)

    def _consultar(
        self,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> list[dict[str, object]]:
        """Ejecuta una consulta de solo lectura y devuelve diccionarios."""
        if not os.path.isfile(DB_PATH):
            raise sqlite3.OperationalError("No existe radar.db.")

        connection = sqlite3.connect(DB_PATH)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(sql, parameters).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def _servir_index(self) -> None:
        """Sirve index.html o devuelve un error JSON mientras no exista."""
        if not os.path.isfile(INDEX_PATH):
            self._enviar_json(404, {"error": "index.html todavía no existe."})
            return

        with open(INDEX_PATH, "rb") as index_file:
            content = index_file.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _enviar_json(self, status: int, payload: object) -> None:
        """Envía una respuesta JSON codificada en UTF-8."""
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format_string: str, *args: object) -> None:
        """Envía el registro HTTP al módulo logging."""
        logger.info("%s - %s", self.address_string(), format_string % args)


def main() -> None:
    """Inicia el servidor HTTP bloqueante."""
    parser = argparse.ArgumentParser(description="Servidor del Radar de Vuelos")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = ThreadingHTTPServer((args.host, args.port), RadarRequestHandler)
    logger.info("Servidor disponible en http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Servidor detenido por el usuario.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
