"""Configuración central: lee el .env y el catalogo.yaml."""
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

USUARIO = os.getenv("SSH_USER", "admin")
CLAVE = os.getenv("SSH_PASS", "")
ENABLE = os.getenv("ENABLE_SECRET", "")
ACTUALIZACION_REAL = os.getenv("ACTUALIZACION_REAL", "0").strip() == "1"
# Acepta una IP o varias separadas por comas.
IPS_ACTUALIZACION_REAL = frozenset(
    ip.strip() for ip in os.getenv("IP_ACTUALIZACION_REAL", "").split(",") if ip.strip()
)
SERVIDOR_TFTP = os.getenv("SERVIDOR_TFTP", "").strip()
HILOS = int(os.getenv("HILOS", "5"))
CARPETA_FIRMWARE = RAIZ / os.getenv("CARPETA_FIRMWARE", "firmware")

DATOS = RAIZ / "datos"
DATOS.mkdir(exist_ok=True)
INVENTARIO_CSV = RAIZ / "inventario.csv"
CATALOGO_YAML = RAIZ / "catalogo.yaml"


def cargar_catalogo():
    with open(CATALOGO_YAML, encoding="utf-8") as f:
        return yaml.safe_load(f)["modelos"]
