"""Interfaz web (Flask). Solo escucha en 127.0.0.1: se abre únicamente desde esta PC."""
import ipaddress
import json
import threading
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, abort, jsonify, render_template, request

from core import ajustes, discovery, historial, tftp_prueba

app = Flask(__name__)
catalogo = ajustes.cargar_catalogo()

ARCHIVO_ESTADO = ajustes.DATOS / "estado.json"
_candado = threading.Lock()
equipos = {}  # ip -> datos del equipo
tarea = {"activa": False, "nombre": "", "hechos": 0, "total": 0, "mensaje": ""}


actualizaciones = {modo: {"activa": False, "resultados": {}} for modo in ("prueba", "real")}


# ---------- estado en memoria + archivo ----------
def cargar_estado():
    if ARCHIVO_ESTADO.exists():
        try:
            guardados = json.loads(ARCHIVO_ESTADO.read_text(encoding="utf-8"))
            for equipo in guardados.values():
                equipo.pop("origen", None)
            equipos.update(guardados)
        except ValueError:
            pass


def guardar_estado():
    with _candado:
        ARCHIVO_ESTADO.write_text(json.dumps(equipos, ensure_ascii=False, indent=1), encoding="utf-8")


def sincronizar_inventario():
    """Aplica inventario.csv: agrega los nuevos y quita los que ya no están en el CSV."""
    del_csv = {e["ip"]: e for e in discovery.leer_inventario()}
    with _candado:
        for ip in equipos.keys() - del_csv.keys():
            del equipos[ip]
        for ip, e in del_csv.items():
            actual = equipos.get(ip, {"estado": "sin consultar"})
            equipos[ip] = {**actual, "ip": ip, "descripcion": e["descripcion"]}


# ---------- tareas en segundo plano ----------
def _al_terminar_equipo(res):
    ip = res["ip"]
    with _candado:
        previo = equipos.get(ip, {})
        equipos[ip] = {**res, "descripcion": previo.get("descripcion", "")}
        tarea["hechos"] += 1
        tarea["mensaje"] = f"Revisados {tarea['hechos']} de {tarea['total']}"
    if res["estado"] in ("al día", "actualizar"):
        resultado, detalle = "ok", f"{res['modelo']} | versión {res['version']} | {res['estado']}"
    elif res["estado"] == "error":
        resultado, detalle = "error", res["detalle"]
    else:
        resultado, detalle = "advertencia", f"{res['estado']}: {res['detalle']}"
    historial.registrar(ip, "revision", resultado, detalle, version_antes=res.get("version"))


def _ejecutar_revision():
    try:
        sincronizar_inventario()
        ips = list(equipos)
        tarea.update(total=len(ips), hechos=0, mensaje=f"Revisando {len(ips)} equipo(s)…")
        discovery.revisar_equipos(ips, catalogo, _al_terminar_equipo)
        tarea["mensaje"] = ""
    except Exception as e:
        historial.registrar("Inventario", tarea["nombre"], "error", f"{type(e).__name__}: {e}")
        tarea["mensaje"] = f"Error: {e}"
    finally:
        tarea["activa"] = False
        guardar_estado()


def _lanzar_revision():
    with _candado:
        if tarea["activa"] or actualizaciones["real"]["activa"]:
            return False
        tarea.update(activa=True, nombre="revision", hechos=0, total=0, mensaje="Iniciando…")
    threading.Thread(target=_ejecutar_revision, daemon=True).start()
    return True


# ---------- protección básica ----------
@app.before_request
def proteger_post():
    # Un sitio externo no puede poner esta cabecera: evita que otra página dispare acciones
    if request.method == "POST" and request.headers.get("X-Requested-With") != "red_auto":
        abort(403)


# ---------- rutas ----------
@app.get("/")
def inventario():
    sincronizar_inventario()
    return render_template("inventario.html", pagina="inventario")


@app.get("/actualizar")
def ver_actualizar():
    sincronizar_inventario()
    demo = request.args.get("demo") == "1"
    modelo = catalogo.get("cisco_1921", {})
    return render_template("actualizar.html", pagina="actualizar", demo=demo,
                           habilitada=demo or bool(ajustes.ACTUALIZACION_REAL and ajustes.IPS_ACTUALIZACION_REAL),
                           ips_autorizadas=sorted(ajustes.IPS_ACTUALIZACION_REAL),
                           version_tftp=modelo.get("version_objetivo"),
                           imagen_tftp=modelo.get("firmware"),
                           servidor_tftp=ajustes.SERVIDOR_TFTP)


def _estado_para_actualizar(equipo):
    modelo = catalogo.get(equipo.get("modelo_id"))
    if not modelo:
        return equipo
    objetivo = modelo["version_objetivo"]
    estado = equipo.get("estado")
    if estado in ("al día", "actualizar") and equipo.get("version") and objetivo:
        estado = "al día" if equipo["version"] == objetivo else "actualizar"
    return {**equipo, "objetivo": objetivo, "estado": estado}


def _ya_en_destino(equipo):
    equipo = _estado_para_actualizar(equipo)
    return bool(equipo.get("objetivo") and equipo.get("version") == equipo["objetivo"])


@app.get("/api/estado")
def api_estado():
    with _candado:
        lista = sorted(equipos.values(), key=lambda e: ipaddress.ip_address(e["ip"]))
        return jsonify({"tarea": dict(tarea), "equipos": [_estado_para_actualizar(equipo) for equipo in lista]})


def _actualizar_en_prueba(ip):
    try:
        tamano, huella = tftp_prueba.verificar_transferencia()
        estado = "ok"
        detalle = f"TFTP local verificado: {tamano} bytes, SHA-256 {huella}."
        resultado = "Completada"
    except Exception:
        app.logger.exception("Falló la prueba de TFTP local")
        estado = "error"
        detalle = "Falló la transferencia o la verificación de integridad por TFTP local."
        resultado = "Error en TFTP"
    historial.registrar(ip, "actualización de prueba", estado, detalle)
    return resultado


def _ejecutar_actualizacion(modo, ips):
    estado = actualizaciones[modo]

    def progreso(ip, mensaje):
        with _candado:
            estado["resultados"][ip] = mensaje

    def ejecutar(ip):
        progreso(ip, "En curso")
        try:
            if modo == "prueba":
                resultado = _actualizar_en_prueba(ip)
            else:
                from core import update

                cambio = update.actualizar_equipo(ip, catalogo, al_progreso=progreso)
                verificado = cambio.get("equipo")
                if verificado:
                    with _candado:
                        if ip in equipos:
                            equipos[ip].update(verificado)
                    guardar_estado()
                if cambio["ok"]:
                    resultado = "Completada"
                elif cambio["estado"] == "omitido":
                    resultado = f"Omitida · {cambio['detalle']}"
                else:
                    resultado = f"Error · {cambio['detalle']}"
        except Exception:
            app.logger.exception("No se pudo completar la actualización")
            resultado = "Error al completar la operación"
            try:
                historial.registrar(ip, "actualización" if modo == "real" else "actualización de prueba",
                                    "error", resultado)
            except OSError:
                app.logger.exception("No se pudo guardar el historial de actualización")
        progreso(ip, resultado)

    try:
        with ThreadPoolExecutor(max_workers=max(1, min(ajustes.HILOS, len(ips)))) as executor:
            for _ in executor.map(ejecutar, ips):
                pass
    finally:
        with _candado:
            estado["activa"] = False


@app.get("/api/actualizar/<modo>")
def estado_actualizacion(modo):
    if modo not in actualizaciones:
        abort(404)
    with _candado:
        estado = actualizaciones[modo]
        if modo != "real" or estado["activa"]:
            return jsonify(estado)

        resultados = {}
        for ip, resultado in estado["resultados"].items():
            equipo = equipos.get(ip)
            if equipo is None:
                continue
            if resultado == "Completada" and equipo.get("version") and not _ya_en_destino(equipo):
                continue
            resultados[ip] = resultado
        return jsonify(activa=False, resultados=resultados)


@app.post("/api/actualizar/<modo>")
def iniciar_actualizacion(modo):
    if modo not in actualizaciones:
        return jsonify(error="Modo de actualización desconocido."), 404
    if modo == "real" and not (ajustes.ACTUALIZACION_REAL and ajustes.IPS_ACTUALIZACION_REAL):
        return jsonify(error="La actualización real está deshabilitada."), 403

    datos = request.get_json(silent=True)
    ips = datos.get("ips") if isinstance(datos, dict) else None
    if not isinstance(ips, list) or not ips or not all(isinstance(ip, str) for ip in ips):
        return jsonify(error="Selecciona al menos un equipo."), 400
    if modo == "real":
        if not set(ips).issubset(ajustes.IPS_ACTUALIZACION_REAL):
            return jsonify(error="La actualización real solo está habilitada para los equipos autorizados."), 403
        if datos.get("confirmada") is not True:
            return jsonify(error="Confirma la actualización y el reinicio de los equipos seleccionados."), 400

    sincronizar_inventario()
    estado = actualizaciones[modo]
    with _candado:
        if estado["activa"]:
            return jsonify(error="Ya hay una actualización en curso.", en_curso=True), 409
        if modo == "real" and tarea["activa"]:
            return jsonify(error="Espera a que termine la revisión del inventario."), 409
        if any(ip not in equipos for ip in ips):
            return jsonify(error="La selección incluye equipos fuera del inventario."), 400
        ips = list(dict.fromkeys(ips))
        if modo == "real":
            al_dia = [ip for ip in ips if _ya_en_destino(equipos[ip])]
            if al_dia:
                return jsonify(error=f"Ya tienen la versión destino: {', '.join(al_dia)}."), 400
        estado.update(activa=True, resultados=dict.fromkeys(ips, "En espera"))
        try:
            threading.Thread(target=_ejecutar_actualizacion, args=(modo, ips), daemon=True).start()
        except RuntimeError:
            estado.update(activa=False, resultados={})
            return jsonify(error="No se pudo iniciar la actualización."), 503
    return jsonify(iniciada=True), 202


@app.post("/api/revisar")
def api_revisar():
    ok = _lanzar_revision()
    return jsonify({"iniciada": ok}), (202 if ok else 409)


@app.get("/historial")
def ver_historial():
    equipo = request.args.get("equipo") or None
    resultado = request.args.get("resultado") or None
    todos = historial.leer()
    return render_template("historial.html", pagina="historial",
                           registros=historial.leer(equipo, resultado),
                           equipos=sorted({r["equipo"] for r in todos}),
                           filtro_equipo=equipo, filtro_resultado=resultado)


@app.get("/historial.csv")
def historial_csv():
    regs = historial.leer(request.args.get("equipo") or None, request.args.get("resultado") or None)
    return Response(historial.a_csv(regs), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=historial.csv"})


if __name__ == "__main__":
    cargar_estado()
    app.run(host="127.0.0.1", port=5000, debug=False)
