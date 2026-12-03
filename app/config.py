"""Configuración de la API: IPs, puertos y credenciales, leídos del .env de PC1."""

import os
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def _leer_env(ruta):
    env = {}
    for linea in Path(ruta).read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if linea and not linea.startswith("#") and "=" in linea:
            clave, valor = linea.split("=", 1)
            env[clave.strip()] = valor.strip()
    return env


# Se puede apuntar a otro archivo con la variable HOSPITAL_ENV (útil para pruebas)
_env = _leer_env(os.environ.get("HOSPITAL_ENV", RAIZ / "infra" / "pc1" / ".env"))

PC1_IP, PC2_IP, PC3_IP = _env["PC1_IP"], _env["PC2_IP"], _env["PC3_IP"]

# MySQL: escrituras al primario (PC1); lecturas al primario o, si no responde, a la réplica (PC3)
MYSQL_PRIMARIO = (PC1_IP, 3307)
MYSQL_REPLICA = (PC3_IP, 3308)
MYSQL_USUARIO = _env["MYSQL_APP_USER"]
MYSQL_PASSWORD = _env["MYSQL_APP_PASSWORD"]

# PostgreSQL: primario en PC2, standby en PC3
POSTGRES_PRIMARIO = (PC2_IP, 5433)
POSTGRES_STANDBY = (PC3_IP, 5434)
POSTGRES_USUARIO = _env["POSTGRES_APP_USER"]
POSTGRES_PASSWORD = _env["POSTGRES_APP_PASSWORD"]

# MongoDB: los tres mongos; el driver usa el que responda
MONGOS = [(PC1_IP, 27017), (PC2_IP, 27018), (PC3_IP, 27019)]
MONGO_USUARIO = _env["MONGO_APP_USER"]
MONGO_PASSWORD = _env["MONGO_APP_PASSWORD"]
