"""Conexiones a MySQL: escritura en el primario, lectura con respaldo en la réplica."""

from contextlib import contextmanager

import pymysql
from pymysql.cursors import DictCursor

from app import config


def _conectar(host, puerto):
    return pymysql.connect(host=host, port=puerto, user=config.MYSQL_USUARIO, password=config.MYSQL_PASSWORD,
                           database="hospital", connect_timeout=2, read_timeout=10, write_timeout=10,
                           autocommit=False, cursorclass=DictCursor)


@contextmanager
def escritura():
    """Una transacción en el primario. Si algo falla adentro, se hace rollback completo."""
    con = _conectar(*config.MYSQL_PRIMARIO)
    try:
        yield con.cursor()
        con.commit()
    except Exception:
        try:
            con.rollback()
        except pymysql.err.Error:
            pass                       # si el servidor se cayó a la mitad, no hay nada que deshacer aquí
        raise
    finally:
        con.close()


@contextmanager
def lectura():
    """Lee del primario; si no responde, de la réplica (que está al día por replicación)."""
    try:
        con = _conectar(*config.MYSQL_PRIMARIO)
    except pymysql.err.OperationalError:
        con = _conectar(*config.MYSQL_REPLICA)
    try:
        yield con.cursor()
    finally:
        con.close()


def responde(host, puerto):
    try:
        _conectar(host, puerto).close()
        return True
    except pymysql.err.Error:
        return False
