"""API del hospital distribuido.

Arranque (desde la raíz del repositorio, en PC1):
    uvicorn app.main:app --host 0.0.0.0 --port 8000

    /docs      documentación interactiva (Swagger)
    /salud     estado de los 7 servicios de bases de datos
    /metrics   métricas para Prometheus
"""

import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime

from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from prometheus_client import make_asgi_app
from pydantic import BaseModel, Field

from app import config
from app.db import mongo, mysql, postgres
from app.metricas import SERVICIO_ARRIBA
from app.proceso import etapas, saga

# ------------------------------------------------------------------ estado de los servicios

SERVICIOS = {
    "mysql_primario": lambda: mysql.responde(*config.MYSQL_PRIMARIO),
    "mysql_replica": lambda: mysql.responde(*config.MYSQL_REPLICA),
    "postgres_primario": lambda: postgres.responde(*config.POSTGRES_PRIMARIO),
    "postgres_standby": lambda: postgres.responde(*config.POSTGRES_STANDBY),
    "mongos1": lambda: mongo.responde(*config.MONGOS[0]),
    "mongos2": lambda: mongo.responde(*config.MONGOS[1]),
    "mongos3": lambda: mongo.responde(*config.MONGOS[2]),
}
_estado = {}


def _vigilar_servicios():
    """Hilo de fondo: cada 5 s revisa los 7 servicios y actualiza la métrica hospital_servicio_arriba."""
    while True:
        for nombre, prueba in SERVICIOS.items():
            arriba = prueba()
            _estado[nombre] = arriba
            SERVICIO_ARRIBA.labels(nombre).set(1 if arriba else 0)
        time.sleep(5)


@asynccontextmanager
async def ciclo_de_vida(_app):
    threading.Thread(target=_vigilar_servicios, daemon=True).start()
    yield


app = FastAPI(title="Hospital distribuido", version="1.0",
              description="Atención de citas médicas sobre MySQL, PostgreSQL y MongoDB",
              lifespan=ciclo_de_vida)
app.mount("/metrics", make_asgi_app())


def _manejar(funcion):
    """Traduce los errores: regla de negocio → 409; falla de una base de datos → 503."""
    try:
        return funcion()
    except etapas.ErrorNegocio as e:
        raise HTTPException(status_code=409, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Servicio no disponible: {e}")


# ------------------------------------------------------------------ modelos de entrada

class NuevaCita(BaseModel):
    paciente_id: int = Field(gt=0, examples=[42])
    medico_id: int = Field(gt=0, examples=[7])
    consultorio_id: int = Field(gt=0, examples=[3])
    fecha_hora: datetime = Field(examples=["2026-12-10T16:00:00Z"])
    motivo: str = Field(examples=["Dolor de cabeza"])


class Nota(BaseModel):
    diagnostico: str = Field(examples=["Cefalea tensional"])
    plan: str = Field(examples=["Paracetamol y revaloración en 7 días"])
    signos_vitales: dict = Field(default_factory=dict,
                                 examples=[{"presion_sistolica": 120, "presion_diastolica": 80, "temperatura": 36.6}])


class Estudios(BaseModel):
    nota_id: str
    claves: list[str] = Field(examples=[["BH", "QS3"]])


class Receta(BaseModel):
    inventario_id: int | None = None
    cantidad: int = Field(default=1, gt=0)
    indicaciones: str = "1 cada 8 horas por 5 días"


# ------------------------------------------------------------------ rutas generales

@app.get("/", include_in_schema=False)
def inicio():
    return RedirectResponse("/docs")


@app.get("/salud", tags=["General"])
def salud():
    """Estado de cada servicio según la última revisión (cada 5 s)."""
    return {"servicios": _estado, "todo_arriba": bool(_estado) and all(_estado.values())}


@app.get("/pacientes/{paciente_id}", tags=["General"])
def paciente(paciente_id: int):
    """Reconstruye al paciente uniendo sus dos fragmentos de MySQL y le agrega su expediente de MongoDB."""
    def consulta():
        with mysql.lectura() as cur:
            cur.execute("""SELECT d.*, s.curp, s.telefono, s.aseguradora
                           FROM paciente_datos d JOIN paciente_sensible s ON s.paciente_id = d.paciente_id
                           WHERE d.paciente_id = %s""", (paciente_id,))
            datos = cur.fetchone()
        if not datos:
            raise etapas.ErrorNegocio(f"El paciente {paciente_id} no existe")
        expediente = mongo.db.expedientes.find_one({"paciente_id": paciente_id}, {"_id": 0})
        if expediente:
            expediente["consultas"] = [{**c, "nota_id": str(c["nota_id"])} for c in expediente["consultas"][-5:]]
        return {"paciente": datos, "expediente": expediente}
    return _manejar(consulta)


# ------------------------------------------------------------------ las 6 etapas, una por una

@app.post("/citas", tags=["Proceso por etapas"], status_code=201)
def agendar(cita: NuevaCita):
    """Etapa 1 (MySQL): agenda una cita."""
    def ejecutar():
        nueva = etapas.agendar(cita.paciente_id, cita.medico_id, cita.consultorio_id, cita.fecha_hora, cita.motivo)
        saga.registrar_evento("cita_agendada", nueva, "mysql")
        return nueva
    return _manejar(ejecutar)


@app.post("/citas/{cita_id}/check-in", tags=["Proceso por etapas"])
def check_in(cita_id: int):
    """Etapa 2 (MySQL + evento en MongoDB): el paciente llega."""
    def ejecutar():
        cita = etapas.obtener_cita(cita_id)
        salida = etapas.check_in(cita)
        saga.registrar_evento("check_in", cita, "mysql")
        return salida
    return _manejar(ejecutar)


@app.post("/citas/{cita_id}/nota", tags=["Proceso por etapas"])
def nota(cita_id: int, nota: Nota):
    """Etapa 3 (MongoDB): nota de consulta y expediente, en una transacción distribuida."""
    def ejecutar():
        cita = etapas.obtener_cita(cita_id)
        salida = etapas.registrar_nota(cita, nota.diagnostico, nota.signos_vitales, nota.plan)
        saga.registrar_evento("nota_registrada", cita, "mongodb", detalle=salida)
        return salida
    return _manejar(ejecutar)


@app.post("/citas/{cita_id}/estudios", tags=["Proceso por etapas"])
def estudios(cita_id: int, estudios: Estudios):
    """Etapa 4 (MongoDB): órdenes de laboratorio validadas contra el catálogo."""
    def ejecutar():
        if not ObjectId.is_valid(estudios.nota_id):
            raise etapas.ErrorNegocio("nota_id no es válido")
        cita = etapas.obtener_cita(cita_id)
        salida = etapas.solicitar_estudios(cita, estudios.nota_id, estudios.claves)
        saga.registrar_evento("estudio_solicitado", cita, "mongodb", detalle=salida)
        return salida
    return _manejar(ejecutar)


@app.post("/citas/{cita_id}/receta", tags=["Proceso por etapas"])
def receta(cita_id: int, receta: Receta):
    """Etapa 5 (PostgreSQL): receta, descuento de inventario y movimiento en la partición de la sucursal."""
    def ejecutar():
        cita = etapas.obtener_cita(cita_id)
        salida = etapas.surtir_receta(cita, receta.inventario_id, receta.cantidad, receta.indicaciones)
        saga.registrar_evento("receta_surtida", cita, "postgresql", detalle=salida)
        return salida
    return _manejar(ejecutar)


@app.post("/citas/{cita_id}/cierre", tags=["Proceso por etapas"])
def cierre(cita_id: int):
    """Etapa 6 (MySQL): cierre y facturación."""
    def ejecutar():
        cita = etapas.obtener_cita(cita_id)
        salida = etapas.cerrar_cita(cita)
        saga.registrar_evento("cita_cerrada", cita, "mysql", detalle=salida)
        return salida
    return _manejar(ejecutar)


# ------------------------------------------------------------------ proceso completo (simulador)

@app.post("/procesos/atencion", tags=["Proceso completo"])
def atencion_completa():
    """Recorre las 6 etapas con datos al azar, como saga. Es lo que llama el simulador."""
    return _manejar(lambda: saga.atender_cita(saga.solicitud_aleatoria()))


@app.get("/eventos/{cita_id}", tags=["Proceso completo"])
def eventos(cita_id: int):
    """El rastro de una cita en la colección eventos, en orden."""
    return _manejar(lambda: list(mongo.db.eventos.find({"cita_id": cita_id}, {"_id": 0}).sort("fecha", 1)))
