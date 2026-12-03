"""Validación inteligente (Prechecks y Postchecks) usando pyATS / Genie."""
from ipaddress import ip_address
from shlex import join

from genie.libs.parser.ios.show_cdp import ShowCdpNeighbors
from genie.testbed import load

from . import ajustes
from . import ssh_legacy  # noqa: F401 (habilita algoritmos antiguos para equipos legacy)


def _crear_dispositivo_pyats(ip, hostname="equipo_objetivo", device_type="cisco_ios"):
    """Construye un dispositivo pyATS en memoria sin necesitar un testbed.yaml estático."""
    os_map = {
        "cisco_ios": "ios",
        "fortinet": "generic",
    }
    os_name = os_map.get(device_type, "ios")

    testbed_dict = {
        "devices": {
            hostname: {
                "os": os_name,
                "type": "router" if "1921" in hostname else "switch",
                "credentials": {
                    "default": {
                        "username": ajustes.USUARIO,
                        "password": ajustes.CLAVE,
                    },
                    "enable": {
                        "password": ajustes.ENABLE or ajustes.CLAVE,
                    },
                },
                "connections": {
                    "cli": {
                        "protocol": "ssh",
                        "ip": ip,
                        "arguments": {
                            "init_exec_commands": [],
                            "init_config_commands": [],
                        },
                    }
                },
            }
        }
    }
    if device_type == "cisco_ios":
        testbed_dict["devices"][hostname]["connections"]["cli"]["command"] = join([
            "ssh",
            "-oKexAlgorithms=+diffie-hellman-group14-sha1",
            "-oHostKeyAlgorithms=+ssh-rsa",
            "-oCiphers=+aes128-cbc",
            "-l", ajustes.USUARIO,
            str(ip_address(ip)),
        ])
    tb = load(testbed_dict)
    return tb.devices[hostname]


def capturar_estado(ip, hostname="equipo_objetivo", device_type="cisco_ios"):
    """Conecta vía pyATS/Genie, parsea comandos estructurados y devuelve una instantánea."""
    if device_type != "cisco_ios":
        return {
            "ok": True,
            "omitido": True,
            "detalle": f"Parsers de pyATS no aplican para {device_type}",
            "interfaces_up": [],
            "vecinos_cdp": [],
            "rutas": [],
        }

    dev = _crear_dispositivo_pyats(ip, hostname or ip.replace(".", "_"), device_type)
    estado = {
        "ok": False,
        "omitido": False,
        "detalle": "",
        "interfaces_up": [],
        "vecinos_cdp": [],
        "rutas": [],
    }

    try:
        dev.connect(log_stdout=False, learn_hostname=True, connection_timeout=20)

        # 1. Interfaces activas (show ip interface brief)
        try:
            parsed_int = dev.parse("show ip interface brief")
            for intf, datos in parsed_int.get("interface", {}).items():
                if datos.get("status") == "up" and datos.get("protocol") == "up":
                    estado["interfaces_up"].append(intf)
        except Exception:
            pass  # Si el comando falla en un modelo específico, continuamos con los demás

        # 2. Vecinos CDP (show cdp neighbors)
        try:
            salida_cdp = dev.execute("show cdp neighbors")
            # IOS 15.1 puede omitir el total que exige el esquema de Genie.
            parsed_cdp = ShowCdpNeighbors(device=dev).cli(output=salida_cdp) if salida_cdp.strip() else {}
            for _, info in parsed_cdp.get("cdp", {}).get("index", {}).items():
                vecino = f"{info.get('device_id')} ({info.get('local_interface')})"
                estado["vecinos_cdp"].append(vecino)
        except Exception:
            pass  # Puede estar deshabilitado CDP en el equipo

        # 3. Tabla de rutas (show ip route)
        try:
            parsed_route = dev.parse("show ip route")
            vrfs = parsed_route.get("vrf", {}).get("default", {})
            routes = vrfs.get("address_family", {}).get("ipv4", {}).get("routes", {})
            estado["rutas"] = list(routes.keys())
        except Exception:
            pass  # Switches capa 2 puros (ej. 2950 sin ip routing) no devuelven tabla de rutas

        estado["ok"] = True
        estado["detalle"] = (
            f"{len(estado['interfaces_up'])} interfaces UP, "
            f"{len(estado['vecinos_cdp'])} vecinos CDP, "
            f"{len(estado['rutas'])} rutas"
        )
    except Exception as e:
        estado["detalle"] = f"Error pyATS: {type(e).__name__}: {e}"
    finally:
        if dev.is_connected():
            dev.disconnect()

    return estado


def comparar_estados(precheck, postcheck):
    """Evalúa criterios de aceptación comparando el estado previo y posterior al cambio."""
    if precheck.get("omitido") or postcheck.get("omitido"):
        return {"aprobado": True, "anomalias": [], "resumen": "Validación omitida por tipo de equipo"}

    if not precheck.get("ok") or not postcheck.get("ok"):
        return {
            "aprobado": False,
            "anomalias": ["Fallo al capturar estado estructurado con pyATS"],
            "resumen": postcheck.get("detalle") or precheck.get("detalle"),
        }

    anomalias = []

    # Criterio 1: Ninguna interfaz que estaba UP puede haberse caído
    caidas = set(precheck["interfaces_up"]) - set(postcheck["interfaces_up"])
    if caidas:
        anomalias.append(f"Interfaces caídas tras reinicio: {', '.join(sorted(caidas))}")

    # Criterio 2: Ningún vecino CDP previo debe perderse
    vecinos_perdidos = set(precheck["vecinos_cdp"]) - set(postcheck["vecinos_cdp"])
    if vecinos_perdidos:
        anomalias.append(f"Vecinos CDP perdidos: {', '.join(sorted(vecinos_perdidos))}")

    # Criterio 3: Rutas previas deben mantenerse
    rutas_perdidas = set(precheck["rutas"]) - set(postcheck["rutas"])
    if rutas_perdidas:
        anomalias.append(f"Rutas perdidas: {', '.join(sorted(rutas_perdidas))}")

    aprobado = len(anomalias) == 0
    resumen = (
        "Postcheck aprobado: topología e interfaces intactas"
        if aprobado
        else "Degradación detectada: " + " | ".join(anomalias)
    )

    return {
        "aprobado": aprobado,
        "anomalias": anomalias,
        "resumen": resumen,
    }