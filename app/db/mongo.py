"""Conexión a MongoDB a través de los tres mongos."""

from urllib.parse import quote_plus

from pymongo import MongoClient
from pymongo.errors import PyMongoError

from app import config

_credenciales = f"{quote_plus(config.MONGO_USUARIO)}:{quote_plus(config.MONGO_PASSWORD)}"
_hosts = ",".join(f"{ip}:{puerto}" for ip, puerto in config.MONGOS)

# Con varios mongos en la URI, el driver reparte las operaciones y deja de usar el que se caiga.
# w="majority": una escritura se confirma cuando la tienen 2 de los 3 miembros del shard.
cliente = MongoClient(f"mongodb://{_credenciales}@{_hosts}/?authSource=admin",
                      serverSelectionTimeoutMS=3000, w="majority", retryWrites=True)
db = cliente["hospital"]


def responde(host, puerto):
    """Prueba un mongos en particular (conexión directa, sin pasar por los otros)."""
    try:
        with MongoClient(f"mongodb://{_credenciales}@{host}:{puerto}/?authSource=admin",
                         directConnection=True, serverSelectionTimeoutMS=1000) as c:
            c.admin.command("ping")
        return True
    except PyMongoError:
        return False
