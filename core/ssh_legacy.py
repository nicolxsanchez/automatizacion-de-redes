"""Permite que Python (paramiko) hable con equipos viejos (ej. Cisco 2950).

Solo con importar este módulo se agregan, AL FINAL de las listas de paramiko,
los algoritmos antiguos. Python sigue prefiriendo los modernos.
"""
import paramiko


def _agregar(atributo, implementados, nuevos):
    actual = tuple(getattr(paramiko.Transport, atributo, ()))
    extra = tuple(n for n in nuevos if n in implementados and n not in actual)
    setattr(paramiko.Transport, atributo, actual + extra)


_agregar("_preferred_kex", paramiko.Transport._kex_info, (
    "diffie-hellman-group14-sha1",
    "diffie-hellman-group-exchange-sha1",
    "diffie-hellman-group1-sha1",
))
_agregar("_preferred_keys", paramiko.Transport._key_info, ("ssh-rsa",))
_agregar("_preferred_ciphers", paramiko.Transport._cipher_info, ("aes128-cbc", "aes256-cbc", "3des-cbc"))
