"""Descubrimiento: lee el inventario y detecta modelo y versión."""
import csv
import ipaddress
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException, ReadTimeout

from . import ajustes
from . import ssh_legacy  # noqa: F401  (activa los cifrados antiguos al importarse)

TIPOS_A_PROBAR = ("cisco_ios", "fortinet")


# ---------- 1. Inventario ----------
def leer_inventario():
    """Lee inventario.csv. Ignora filas vacías o con IP inválida."""
    equipos = []
    if not ajustes.INVENTARIO_CSV.exists():
        return equipos
    with open(ajustes.INVENTARIO_CSV, newline="", encoding="utf-8") as f:
        for fila in csv.DictReader(f):
            ip = (fila.get("ip") or "").strip()
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                continue
            equipos.append({"ip": ip,
                            "descripcion": (fila.get("descripcion") or "").strip(),
                            "origen": "csv"})
    return equipos


# ---------- 2. Qué es cada equipo ----------
def _parsear_cisco(show_version, dir_flash):
    v = re.search(r"Version\s+([^\s,]+)", show_version)
    libre = re.search(r"(\d+)\s+bytes\s+free", dir_flash)
    imagen = re.search(r'System image file is "([^"]+)"', show_version)
    return {"version": v.group(1) if v else None,
            "imagen": imagen.group(1) if imagen else None,
            "libre": int(libre.group(1)) if libre else None}


def _libre_en_sistemas_archivos(salida):
    for linea in salida.splitlines():
        fila = re.match(r"^\s*\*?\s*\d+\s+(\d+)\s+\S+\s+\S+\s+(.+)$", linea)
        if fila and "flash:" in fila.group(2).split():
            return int(fila.group(1))
    return None


def _parsear_fortinet(estado):
    # "Version: FortiGate-800C v5.2.9,build..." -> 5.2.9
    # (el patrón original devolvía "FortiGate-800C", no la versión)
    v = re.search(r"Version:\s*\S+\s+v?(\d+\.\d+\.\d+)", estado)
    return {"version": v.group(1) if v else None, "libre": None}


def _leer_cisco(c):
    if ajustes.ENABLE:
        c.enable()
    texto = c.send_command("show version", read_timeout=30)
    flash = c.send_command("dir flash:", read_timeout=30)
    datos = _parsear_cisco(texto, flash)
    if datos["libre"] is None:
        try:
            sistemas = c.send_command("show file systems", read_timeout=30)
        except ReadTimeout:
            sistemas = ""
        datos["libre"] = _libre_en_sistemas_archivos(sistemas)
    datos["hostname"] = c.find_prompt().rstrip("#>")
    datos["texto"] = texto
    return datos


def _leer_fortinet(c):
    texto = c.send_command("get system status", read_timeout=30)
    datos = _parsear_fortinet(texto)
    h = re.search(r"Hostname:\s*(\S+)", texto)
    datos["hostname"] = h.group(1) if h else None
    datos["texto"] = texto
    return datos


def _evaluar(d, catalogo):
    """Compara lo encontrado contra el catálogo y decide el estado."""
    texto = d.pop("texto")
    for modelo_id, m in catalogo.items():
        if re.search(m["detectar"], texto, re.IGNORECASE):
            d.update(modelo_id=modelo_id, modelo=m["descripcion"], objetivo=m["version_objetivo"])
            break
    else:
        d.update(estado="modelo no soportado",
                 detalle="No coincide con ningún modelo del catálogo")
        return d

    ruta = ajustes.CARPETA_FIRMWARE / m["firmware"]
    d["firmware_ok"] = ruta.is_file()
    d["requerido"] = ruta.stat().st_size if d["firmware_ok"] else m["tamano_bytes"]
    d["espacio_ok"] = (d["libre"] >= d["requerido"]) if d.get("libre") is not None else None

    if not d["version"]:
        d.update(estado="sin determinar", detalle="No se pudo leer la versión")
    elif d["version"] == m["version_objetivo"]:
        d["estado"] = "al día"
    else:
        d["estado"] = "actualizar"
    return d


def _conectar(ip, tipo):
    params = {"device_type": tipo, "host": ip, "username": ajustes.USUARIO,
              "password": ajustes.CLAVE, "timeout": 15}
    if ajustes.ENABLE:
        params["secret"] = ajustes.ENABLE
    return ConnectHandler(**params)


def consultar_equipo(ip, catalogo):
    """Se conecta a UN equipo y devuelve un diccionario con su estado. Nunca lanza excepción."""
    res = {"ip": ip, "hostname": None, "modelo": None, "modelo_id": None, "version": None,
           "objetivo": None, "libre": None, "requerido": None, "firmware_ok": False,
           "espacio_ok": None, "estado": "error", "detalle": "",
           "revisado": datetime.now().isoformat(timespec="seconds")}
    ultimo_error = "No se pudo conectar"
    for tipo in TIPOS_A_PROBAR:
        try:
            with _conectar(ip, tipo) as c:
                datos = _leer_cisco(c) if tipo == "cisco_ios" else _leer_fortinet(c)
            return _evaluar({**res, **datos, "device_type": tipo}, catalogo)
        except NetmikoAuthenticationException:
            # No se reintenta con otro tipo: evita bloquear la cuenta por intentos repetidos
            res["detalle"] = "Fallo de autenticación (revisa SSH_USER y SSH_PASS en .env)"
            return res
        except NetmikoTimeoutException:
            ultimo_error = "Timeout: el equipo no respondió"
        except Exception as e:
            ultimo_error = f"{type(e).__name__}: {e}"
    res["detalle"] = ultimo_error
    return res


def revisar_equipos(ips, catalogo, al_terminar=None):
    """Consulta varios equipos en paralelo. Llama a al_terminar(resultado) por cada uno."""
    with ThreadPoolExecutor(max_workers=ajustes.HILOS) as ex:
        futuros = [ex.submit(consultar_equipo, ip, catalogo) for ip in ips]
        for f in as_completed(futuros):
            if al_terminar:
                al_terminar(f.result())
