"""Transferencia TFTP de prueba, limitada a localhost y a archivos temporales."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from tftpy import TftpClient, TftpServer


def verificar_transferencia():
    """Descarga un archivo ficticio por TFTP y devuelve su tamaño y SHA-256."""
    with TemporaryDirectory(prefix="red-auto-tftp-") as temporal:
        carpeta = Path(temporal)
        publicados = carpeta / "publicados"
        publicados.mkdir()
        origen = publicados / "prueba.bin"
        origen.write_bytes(bytes(range(256)) * 17)
        destino = carpeta / "recibido.bin"
        servidor = TftpServer(str(publicados))

        with ThreadPoolExecutor(max_workers=1) as executor:
            proceso = executor.submit(servidor.listen, "127.0.0.1", 0, 1)
            try:
                if not servidor.is_running.wait(timeout=3):
                    if proceso.done():
                        proceso.result()
                    raise RuntimeError("El servidor TFTP local no inició.")
                cliente = TftpClient("127.0.0.1", servidor.listenport)
                cliente.download(origen.name, str(destino), timeout=1)
                huella = sha256(destino.read_bytes()).hexdigest()
                if huella != sha256(origen.read_bytes()).hexdigest():
                    raise ValueError("El SHA-256 del archivo recibido no coincide.")
                return destino.stat().st_size, huella
            finally:
                servidor.stop(now=True)
                proceso.result(timeout=12)
