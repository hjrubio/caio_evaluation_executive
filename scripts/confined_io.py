"""Lectura confinada de archivos aportados en --docs.

El directorio de documentos es entrada no confiable: puede contener enlaces
simbólicos hacia archivos externos o cambiarlos durante la ejecución. Cada
componente de la ruta se abre relativo al descriptor del directorio anterior con
O_NOFOLLOW, de modo que ningún enlace se sigue y el contenido devuelto procede
de un único descriptor ya verificado como archivo regular.
"""
import os
import stat
from pathlib import PurePosixPath

if not hasattr(os, 'O_NOFOLLOW') or os.open not in os.supports_dir_fd:
    raise SystemExit('Plataforma sin O_NOFOLLOW/dir_fd: no es posible leer --docs de forma confinada.')

_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
_DIR_FLAGS = _FLAGS | os.O_DIRECTORY


def read_confined(root, relative):
    """Bytes de root/relative, o None si la ruta sale de root, atraviesa un enlace o no es un archivo regular.

    `root` debe ser un directorio ya resuelto (sin enlaces).
    """
    rel = PurePosixPath(relative)
    parts = rel.parts
    if rel.is_absolute() or not parts or any(p in ('', '.', '..') for p in parts):
        return None
    try:
        dirfd = os.open(root, _DIR_FLAGS)
    except OSError:
        return None
    try:
        for name in parts[:-1]:
            nxt = os.open(name, _DIR_FLAGS, dir_fd=dirfd)
            os.close(dirfd)
            dirfd = nxt
        fd = os.open(parts[-1], _FLAGS, dir_fd=dirfd)
    except OSError:
        return None
    finally:
        os.close(dirfd)
    with os.fdopen(fd, 'rb') as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return None
        return fh.read()
