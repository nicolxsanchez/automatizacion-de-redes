"""Motor de actualización: dry-run, respaldo, TFTP, MD5, reload, postchecks y rollback."""
import hashlib
from ipaddress import IPv4Address
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from netmiko import ConnectHandler

from . import ajustes, checks, discovery, historial
from . import ssh_legacy  # noqa: F401

CARPETA_BACKUPS = ajustes.DATOS / "backups"
CARPETA_BACKUPS.mkdir(exist_ok=True)


# ---------- Utilidades internas ----------
def _md5_local(ruta_archivo):
    h = hashlib.md5()
    with open(ruta_archivo, "rb") as f:
        for bloque in iter(lambda: f.read(65536), b""):
            h.update(bloque)
    return h.hexdigest().lower()


def _conectar_cisco(ip):
    params = {
        "device_type": "cisco_ios",
        "host": ip,
        "username": ajustes.USUARIO,
        "password": ajustes.CLAVE,
        "timeout": 20,
    }
    if ajustes.ENABLE:
        params["secret"] = ajustes.ENABLE
    c = ConnectHandler(**params)
    if ajustes.ENABLE:
        c.enable()
    return c


def _obtener_imagen_actual(conexion):
    """Extrae la ruta completa del .bin actual desde 'show version' para poder hacer rollback."""
    salida = conexion.send_command("show version", read_timeout=20)
    m = re.search(r'System image file is "([^"]+)"', salida)
    if m:
        ruta = m.group(1)  # ej. "flash:/c2950-i6k2l2q4-mz.121-22.EA10.bin"
        return ruta if re.fullmatch(r"(?:flash|usbflash0):/?[A-Za-z0-9][A-Za-z0-9._-]*", ruta) else None
    return None


def _esperar_reinicio(ip, espera_inicial=45, timeout_total=300):
    """Espera a que el equipo se reinicie y vuelva a responder en el puerto 22."""
    time.sleep(espera_inicial)
    limite = time.time() + timeout_total
    while time.time() < limite:
        try:
            with socket.create_connection((ip, 22), timeout=3):
                time.sleep(5)  # Margen para que levante el demonio SSH por completo
                return True
        except OSError:
            time.sleep(5)
    return False


def _guardar_orden_arranque(conexion, orden):
    conexion.send_config_set(["no boot system", *orden], error_pattern=r"(?m)^%")
    salida = conexion.send_command_timing("copy running-config startup-config", read_timeout=60)
    preguntas = (
        r"Destination filename\s*\[startup-config\]\?",
        r"Overwrite the previous NVRAM configuration\?\s*\[confirm\]",
    )
    for _ in preguntas:
        pregunta = next((patron for patron in preguntas if re.search(patron, salida)), None)
        if pregunta is None:
            break
        preguntas = tuple(patron for patron in preguntas if patron != pregunta)
        salida = conexion.send_command_timing(conexion.RETURN, read_timeout=60)
    guardado = conexion.send_command_timing("show start | include ^boot system", read_timeout=30)
    lineas = [linea.strip() for linea in guardado.splitlines()
              if linea.strip().startswith("boot system ")]
    if lineas != orden:
        raise RuntimeError("No se pudo confirmar el orden de arranque guardado.")


def _ejecutar_rollback(ip, imagen_anterior, motivo):
    """Deja configurada la imagen previa para el próximo reinicio."""
    if not imagen_anterior:
        return False, "No se pudo hacer rollback: imagen anterior desconocida"
    try:
        with _conectar_cisco(ip) as c:
            _guardar_orden_arranque(c, [f"boot system flash {imagen_anterior}"])
        return True, f"Imagen anterior configurada para el próximo reinicio: {imagen_anterior} (Motivo: {motivo})"
    except Exception as e:
        return False, f"Fallo crítico intentando rollback: {type(e).__name__}: {e}"


# ---------- 1. Vista previa / Dry-Run ----------
def simular_equipo(ip, catalogo):
    """Evalúa sin hacer cambios si un equipo está listo para actualizarse."""
    info = discovery.consultar_equipo(ip, catalogo)
    if info["estado"] == "error":
        return {"ip": ip, "listo": False, "motivo": info["detalle"], "datos": info}

    modelo_id = info.get("modelo_id")
    if not modelo_id or modelo_id not in catalogo:
        return {"ip": ip, "listo": False, "motivo": "Modelo no soportado en catálogo", "datos": info}

    modelo = catalogo[modelo_id]
    if modelo.get("subida") != "tftp" or modelo.get("device_type") != "cisco_ios":
        return {
            "ip": ip,
            "listo": False,
            "motivo": f"Método de subida '{modelo.get('subida')}' no automatizado aún",
            "datos": info,
        }

    if info["estado"] == "al día":
        return {"ip": ip, "listo": False, "motivo": "El equipo ya tiene la versión objetivo", "datos": info}

    try:
        servidor_tftp = str(IPv4Address(ajustes.SERVIDOR_TFTP))
    except ValueError:
        return {"ip": ip, "listo": False, "motivo": "SERVIDOR_TFTP debe ser una dirección IPv4.", "datos": info}

    archivo_fw = modelo.get("firmware")
    if not isinstance(archivo_fw, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", archivo_fw):
        return {"ip": ip, "listo": False, "motivo": "Nombre de firmware inválido.", "datos": info}

    ruta_fw = ajustes.CARPETA_FIRMWARE / archivo_fw
    if not ruta_fw.is_file():
        return {
            "ip": ip,
            "listo": False,
            "motivo": f"Falta archivo local: firmware/{modelo['firmware']}",
            "datos": info,
        }

    md5_esperado = (modelo.get("md5") or "").strip().lower()
    md5_real = _md5_local(ruta_fw)
    if md5_esperado and md5_real != md5_esperado:
        return {
            "ip": ip,
            "listo": False,
            "motivo": f"MD5 local no coincide con el catálogo (esperado {md5_esperado[:8]}…, real {md5_real[:8]}…).",
            "datos": info,
        }

    return {
        "ip": ip,
        "listo": True,
        "servidor_tftp": servidor_tftp,
        "md5": md5_real,
        "motivo": f"Listo: {info['version']} → {modelo['version_objetivo']} vía TFTP ({modelo['firmware']})",
        "datos": info,
    }


def simular_lote(ips, catalogo):
    """Ejecuta el dry-run sobre una lista de IPs."""
    resultados = []
    with ThreadPoolExecutor(max_workers=ajustes.HILOS) as ex:
        futuros = {ex.submit(simular_equipo, ip, catalogo): ip for ip in ips}
        for f in as_completed(futuros):
            resultados.append(f.result())
    return resultados


# ---------- 2. Ejecución real con Prechecks, TFTP, Postchecks y Rollback ----------
def actualizar_equipo(ip, catalogo, al_progreso=None):
    """Ejecuta el ciclo completo de actualización sobre un equipo."""
    def avisar(paso):
        if al_progreso:
            al_progreso(ip, paso)

    avisar("1/7 Validando requisitos (dry-run)…")
    previa = simular_equipo(ip, catalogo)
    if not previa["listo"]:
        historial.registrar(ip, "actualizacion", "advertencia", f"Omitido: {previa['motivo']}")
        resultado = {"ip": ip, "ok": False, "estado": "omitido", "detalle": previa["motivo"]}
        if previa["datos"]["estado"] == "al día":
            resultado["equipo"] = previa["datos"]
        return resultado

    info = previa["datos"]
    modelo = catalogo[info["modelo_id"]]
    archivo_fw = modelo["firmware"]
    version_antes = info["version"]
    imagen_anterior = None

    # Precheck pyATS
    avisar("2/7 Ejecutando prechecks con pyATS/Genie…")
    precheck = checks.capturar_estado(ip, info.get("hostname"), info.get("device_type", "cisco_ios"))
    if not precheck["ok"]:
        detalle = f"Precheck fallido: {precheck['detalle']}"
        historial.registrar(ip, "actualizacion", "error", detalle, version_antes=version_antes)
        return {"ip": ip, "ok": False, "estado": "error", "detalle": detalle}

    try:
        with _conectar_cisco(ip) as c:
            # Respaldo de configuración
            avisar("3/7 Respaldando running-config…")
            running = c.send_command("show running-config", read_timeout=30)
            marca_tiempo = datetime.now().strftime("%Y%m%d_%H%M%S")
            archivo_bkp = CARPETA_BACKUPS / f"backup_{ip}_{marca_tiempo}.cfg"
            archivo_bkp.write_text(running, encoding="utf-8")
            imagen_anterior = _obtener_imagen_actual(c)

            if not imagen_anterior or imagen_anterior.split(":", 1)[1].lstrip("/").casefold() == archivo_fw.casefold():
                raise RuntimeError("No se pudo confirmar que el destino difiere de la imagen de arranque actual.")

            volumen = imagen_anterior.split(":", 1)[0]
            imagen_destino = f"{volumen}:{archivo_fw}"

            listado = c.send_command(f"dir {imagen_destino}", read_timeout=30)
            existe = re.search(rf"(?m)^\s*\d+\s+[-drwx]+\s+\d+[^\r\n]*[ \t]{re.escape(archivo_fw)}[ \t]*$", listado)
            if existe:
                avisar(f"4/7 {archivo_fw} ya existe en flash; comprobando la copia existente…")
            else:
                if info.get("espacio_ok") is False:
                    raise RuntimeError(
                        f"Espacio insuficiente en flash para copiar la imagen "
                        f"({info['libre']} bytes libres, {info['requerido']} requeridos)."
                    )
                avisar(f"4/7 Copiando {archivo_fw} por TFTP…")
                comando = f"copy tftp://{previa['servidor_tftp']}/{archivo_fw} {imagen_destino}"
                prompt = re.escape(c.find_prompt().strip())
                pregunta_nombre = r"Destination filename\s*\[[^\]\r\n]*\]\?"
                fin_copia = rf"(?im)^{prompt}[ \t]*$|\[confirm\][ \t]*$"
                salida = c.send_command(comando, expect_string=rf"{fin_copia}|{pregunta_nombre}", read_timeout=900)
                if re.search(pregunta_nombre, salida, re.IGNORECASE):
                    salida = c.send_command(archivo_fw, expect_string=fin_copia, read_timeout=900)
                if "no more root directory entries available" in salida.casefold():
                    raise RuntimeError(
                        f"El directorio raíz de {volumen}: no tiene entradas disponibles para la imagen. "
                        "Revisa los archivos de la flash antes de reintentar."
                    )
                if not re.search(r"\b[1-9][0-9,]*\s+bytes copied\b", salida, re.IGNORECASE):
                    raise RuntimeError(f"Cisco IOS no confirmó la copia TFTP: {salida.strip()}")

            avisar("5/7 Verificando integridad MD5 en flash…")
            salida_md5 = c.send_command(f"verify /md5 {imagen_destino}", read_timeout=120)
            huellas = re.findall(r"(?im)^verify /md5 \([^\r\n]+\)\s*=\s*([a-f0-9]{32})[ \t]*$", salida_md5.strip())
            if [huella.lower() for huella in huellas] != [previa["md5"]]:
                raise RuntimeError("No se pudo confirmar que el MD5 en flash coincide con el archivo local; se conserva el archivo existente.")

            # Configurar arranque y reiniciar
            avisar("6/7 Configurando boot system y reiniciando equipo…")
            orden_arranque = [
                f"boot system flash {imagen_destino}",
                f"boot system flash {imagen_anterior}",
            ]
            _guardar_orden_arranque(c, orden_arranque)
            c.send_command("reload", expect_string=r"\[confirm\]", read_timeout=30)
            c.write_channel(c.RETURN)

    except Exception as e:
        detalle = f"Error durante actualización: {type(e).__name__}: {e}"
        historial.registrar(ip, "actualizacion", "error", detalle, version_antes=version_antes)
        return {"ip": ip, "ok": False, "estado": "error", "detalle": detalle}

    # Esperar a que vuelva tras el reload
    avisar("7/7 Esperando reinicio y ejecutando postchecks pyATS…")
    if not _esperar_reinicio(ip):
        detalle = "Timeout esperando el reinicio del equipo tras reload"
        historial.registrar(ip, "actualizacion", "error", detalle, version_antes=version_antes)
        return {"ip": ip, "ok": False, "estado": "error", "detalle": detalle}

    # Validar versión nueva y postchecks pyATS
    post_info = discovery.consultar_equipo(ip, catalogo)
    version_despues = post_info.get("version")
    postcheck = checks.capturar_estado(ip, info.get("hostname"), info.get("device_type", "cisco_ios"))
    evaluacion = checks.comparar_estados(precheck, postcheck)

    imagen_despues = post_info.get("imagen") or ""
    if (version_despues == modelo["version_objetivo"]
            and imagen_despues.replace(":/", ":", 1) == imagen_destino
            and not evaluacion["aprobado"]):
        avisar("7/7 Esperando la convergencia y repitiendo los postchecks…")
        time.sleep(60)
        postcheck = checks.capturar_estado(ip, info.get("hostname"), info.get("device_type", "cisco_ios"))
        evaluacion = checks.comparar_estados(precheck, postcheck)

    if version_despues != modelo["version_objetivo"]:
        motivo = f"Versión tras reinicio ({version_despues}) distinta de objetivo ({modelo['version_objetivo']})"
    elif imagen_despues.replace(":/", ":", 1) != imagen_destino:
        motivo = f"Arrancó desde '{imagen_despues or 'desconocida'}', se esperaba '{imagen_destino}'"
    elif not evaluacion["aprobado"]:
        motivo = evaluacion["resumen"]
    else:
        motivo = ""

    if motivo:
        avisar(f"Fallo en validación: ejecutando rollback ({motivo})…")
        rb_ok, rb_msg = _ejecutar_rollback(ip, imagen_anterior, motivo)
        detalle_final = f"Fallo post-cambio: {motivo}. {rb_msg}"
        historial.registrar(
            ip, "rollback", "advertencia" if rb_ok else "error",
            detalle_final, version_antes=version_antes, version_despues=version_despues
        )
        return {"ip": ip, "ok": False, "estado": "rollback", "detalle": detalle_final}

    detalle_ok = f"Actualizado {version_antes} → {version_despues} desde {imagen_destino}. {evaluacion['resumen']}"
    historial.registrar(
        ip, "actualizacion", "ok", detalle_ok,
        version_antes=version_antes, version_despues=version_despues
    )
    return {"ip": ip, "ok": True, "estado": "ok", "detalle": detalle_ok, "equipo": post_info}


def actualizar_lote(ips, catalogo, al_progreso=None, al_terminar=None):
    """Actualiza varios equipos en paralelo reportando progreso por equipo."""
    resultados = []
    with ThreadPoolExecutor(max_workers=ajustes.HILOS) as ex:
        futuros = {ex.submit(actualizar_equipo, ip, catalogo, al_progreso): ip for ip in ips}
        for f in as_completed(futuros):
            res = f.result()
            resultados.append(res)
            if al_terminar:
                al_terminar(res)
    return resultados