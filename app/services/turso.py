"""Bound SQL over Turso's HTTP pipeline."""

from datetime import datetime

import requests
from flask import current_app

from app.extensions import db


class TursoTransportError(Exception):
    """The request result could not be confirmed."""


class TursoStatementError(Exception):
    """Turso returned an explicit database error."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def uses_turso():
    return db.engine.url.drivername == "sqlite+libsql"


def encode_argument(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(int(value))}
    if isinstance(value, datetime):
        value = value.strftime("%Y-%m-%d %H:%M:%S.%f")
    return {"type": "text", "value": value}


def execute_pipeline(command):
    token = current_app.config["SQLALCHEMY_ENGINE_OPTIONS"]["connect_args"]["auth_token"]
    endpoint = f"https://{db.engine.url.host}/v2/pipeline"
    try:
        response = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {token}"},
            json={"requests": [command, {"type": "close"}]},
            timeout=(0.75, 2.0),
        )
        response.raise_for_status()
        result = response.json()["results"][0]
        if result["type"] == "error":
            raise TursoStatementError(result["error"].get("code") or "UNKNOWN")
        return result["response"]["result"]
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as error:
        raise TursoTransportError(type(error).__name__) from error


def execute_write(statement):
    compiled = statement.compile(dialect=db.engine.dialect)
    params = compiled.params
    result = execute_pipeline({
        "type": "execute",
        "stmt": {
            "sql": str(compiled),
            "args": [encode_argument(params[key]) for key in compiled.positiontup],
            "want_rows": False,
        },
    })
    try:
        return int(result["affected_row_count"])
    except (KeyError, TypeError, ValueError) as error:
        raise TursoTransportError(type(error).__name__) from error
