"""Conexiones a PostgreSQL: escritura en el primario, lectura con respaldo en el standby."""

from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from app import config


def _conectar(host, puerto):
    return psycopg.connect(host=host, port=puerto, user=config.POSTGRES_USUARIO,
                           password=config.POSTGRES_PASSWORD, dbname="hospital",
                           connect_timeout=2, row_factory=dict_row)


@contextmanager
def escritura():
    """Una transacción en el primario. psycopg hace commit al salir del bloque y rollback si hubo error."""
    with _conectar(*config.POSTGRES_PRIMARIO) as con:
        with con.transaction():
            yield con.cursor()


@contextmanager
def lectura():
    """Lee del primario; si no responde, del standby (hot standby: acepta lecturas)."""
    try:
        con = _conectar(*config.POSTGRES_PRIMARIO)
    except psycopg.OperationalError:
        con = _conectar(*config.POSTGRES_STANDBY)
    with con:
        yield con.cursor()


def responde(host, puerto):
    try:
        _conectar(host, puerto).close()
        return True
    except psycopg.Error:
        return False
