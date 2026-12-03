"""Historial de operaciones en JSON Lines: una operación = una línea del archivo."""
import csv
import getpass
import io
import json
import threading
from datetime import datetime

from . import ajustes

ARCHIVO = ajustes.DATOS / "historial.jsonl"
CAMPOS_CSV = ["fecha", "solicitante", "equipo", "operacion", "resultado",
              "detalle", "version_antes", "version_despues"]
_candado = threading.Lock()


def _usuario():
    try:
        return getpass.getuser()
    except Exception:
        return "desconocido"


def registrar(equipo, operacion, resultado, detalle="", **extra):
    """resultado: 'ok' | 'advertencia' | 'error'. Nunca pasar claves en 'detalle'."""
    reg = {
        "fecha": datetime.now().isoformat(timespec="seconds"),
        "solicitante": _usuario(),
        "equipo": equipo,
        "operacion": operacion,
        "resultado": resultado,
        "detalle": detalle,
        **extra,
    }
    with _candado, open(ARCHIVO, "a", encoding="utf-8") as f:
        f.write(json.dumps(reg, ensure_ascii=False) + "\n")


def leer(equipo=None, resultado=None):
    """Devuelve los registros (más recientes primero), con filtros opcionales."""
    if not ARCHIVO.exists():
        return []
    registros = []
    with open(ARCHIVO, encoding="utf-8") as f:
        for linea in f:
            try:
                r = json.loads(linea)
            except ValueError:
                continue  # línea dañada: se ignora, no se rompe el historial
            if equipo and r.get("equipo") != equipo:
                continue
            if resultado and r.get("resultado") != resultado:
                continue
            registros.append(r)
    return registros[::-1]


def _seguro_excel(valor):
    """Evita que Excel interprete un texto como fórmula (=, +, -, @)."""
    texto = "" if valor is None else str(valor)
    return "'" + texto if texto[:1] in ("=", "+", "-", "@") else texto


def a_csv(registros):
    salida = io.StringIO()
    w = csv.DictWriter(salida, fieldnames=CAMPOS_CSV, extrasaction="ignore")
    w.writeheader()
    for r in registros:
        w.writerow({c: _seguro_excel(r.get(c)) for c in CAMPOS_CSV})
    return salida.getvalue()
