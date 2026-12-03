"""La saga: encadena las 6 etapas de la atención de una cita sobre los tres motores.

No hay transacción global entre MySQL, PostgreSQL y MongoDB. Cada etapa confirma su propia
transacción local y, si una etapa posterior falla, no se hace rollback de lo anterior: se
ejecuta una COMPENSACIÓN y se deja rastro en la colección `eventos`.

  Falla en 1 (agendar)          nada que compensar: la cita no llegó a existir
  Falla en 2, 3 o 4             la cita se CANCELA en MySQL. La nota clínica, si ya se escribió,
                                no se borra (un registro clínico no se destruye): queda el evento
  Falla en 5 (farmacia)         la consulta sí ocurrió: la receta queda PENDIENTE y se sigue al cierre
  Falla en 6 (cierre)           la cita queda en espera, pendiente de cerrar
"""

import random
import sys

from app.db import mongo, mysql
from app.metricas import PROCESOS
from app.proceso import etapas

DIAGNOSTICOS = [
    ("Dolor de garganta y fiebre", "Faringoamigdalitis aguda"),
    ("Tos y escurrimiento nasal", "Infección de vías respiratorias altas"),
    ("Dolor abdominal", "Gastritis aguda"),
    ("Control de glucosa", "Diabetes mellitus tipo 2 en control"),
    ("Control de presión arterial", "Hipertensión arterial sistémica"),
    ("Dolor de cabeza", "Cefalea tensional"),
    ("Dolor lumbar", "Lumbalgia mecánica"),
    ("Revisión general", "Paciente sano"),
]
ESTUDIOS_LAB = ["BH", "QS3", "PL", "HBA1C", "EGO", "PFH", "TSH", "ELEC", "PCR", "TP"]


def registrar_evento(tipo, cita, motor, exito=True, error=None, detalle=None):
    """Deja rastro en MongoDB. Si Mongo no responde, se avisa en consola y el proceso sigue."""
    evento = {"tipo": tipo, "paciente_id": cita["paciente_id"], "cita_id": cita["cita_id"],
              "motor": motor, "exito": exito, "fecha": etapas.ahora()}
    if error:
        evento["error"] = str(error)[:500]
    if detalle:
        evento["detalle"] = detalle
    try:
        mongo.db.eventos.insert_one(evento)
    except Exception as e:
        print(f"[eventos] no se pudo registrar {tipo} de la cita {cita['cita_id']}: {e}", file=sys.stderr)


def atender_cita(solicitud):
    """Recorre las 6 etapas. Devuelve el estado final y el detalle de cada etapa."""
    traza = []
    resultado = {"cita_id": None, "estado": None, "etapas": traza}

    def paso(nombre, motor, tipo_evento, funcion, cita):
        try:
            salida = funcion()
        except Exception as e:
            traza.append({"etapa": nombre, "motor": motor, "ok": False, "error": str(e)})
            if cita:
                registrar_evento(tipo_evento, cita, motor, exito=False, error=e)
            raise
        traza.append({"etapa": nombre, "motor": motor, "ok": True, **salida})
        if cita:
            registrar_evento(tipo_evento, cita, motor, detalle=salida)
        return salida

    # 1. Agendar (MySQL). Si falla, no hay nada que compensar.
    try:
        cita = etapas.agendar(solicitud["paciente_id"], solicitud["medico_id"], solicitud["consultorio_id"],
                              etapas.ahora(), solicitud["motivo"])
        traza.append({"etapa": "1_agendar", "motor": "mysql", "ok": True, "cita_id": cita["cita_id"]})
        registrar_evento("cita_agendada", cita, "mysql",
                         detalle={"medico_id": cita["medico_id"], "consultorio_id": cita["consultorio_id"]})
    except Exception as e:
        traza.append({"etapa": "1_agendar", "motor": "mysql", "ok": False, "error": str(e)})
        resultado["estado"] = "fallido"
        PROCESOS.labels("fallido").inc()
        return resultado
    resultado["cita_id"] = cita["cita_id"]

    # 2-4. Check-in (MySQL), nota y estudios (MongoDB). Si falla alguna, se cancela la cita.
    costo = 0.0
    try:
        paso("2_check_in", "mysql", "check_in", lambda: etapas.check_in(cita), cita)
        nota = paso("3_nota", "mongodb", "nota_registrada",
                    lambda: etapas.registrar_nota(cita, solicitud["diagnostico"],
                                                  solicitud["signos_vitales"], solicitud["plan"]), cita)
        if solicitud["estudios"]:
            estudios = paso("4_estudios", "mongodb", "estudio_solicitado",
                            lambda: etapas.solicitar_estudios(cita, nota["nota_id"], solicitud["estudios"]), cita)
            costo += estudios["costo"]
    except Exception as e:
        try:
            etapas.cancelar_cita(cita["cita_id"])
            registrar_evento("compensacion", cita, "mysql", detalle={"accion": "cita_cancelada", "causa": str(e)[:300]})
            traza.append({"etapa": "compensacion", "motor": "mysql", "ok": True, "accion": "cita_cancelada"})
        except Exception as e2:
            registrar_evento("compensacion", cita, "mysql", exito=False, error=e2,
                             detalle={"accion": "cita_cancelada", "causa": str(e)[:300]})
            traza.append({"etapa": "compensacion", "motor": "mysql", "ok": False, "error": str(e2)})
        resultado["estado"] = "compensado"
        PROCESOS.labels("compensado").inc()
        return resultado

    # 5. Receta (PostgreSQL). Si falla, la consulta ya ocurrió: la receta queda pendiente.
    pendientes = []
    try:
        receta = paso("5_receta", "postgresql", "receta_surtida",
                      lambda: etapas.surtir_receta(cita, cantidad=solicitud["cantidad"]), cita)
        costo += receta["costo"]
    except Exception as e:
        pendientes.append("receta")
        registrar_evento("compensacion", cita, "postgresql", detalle={"accion": "receta_pendiente", "causa": str(e)[:300]})

    # 6. Cierre y facturación (MySQL). Si falla, la cita queda en espera para cerrarse después.
    try:
        paso("6_cierre", "mysql", "cita_cerrada", lambda: etapas.cerrar_cita(cita, costo), cita)
    except Exception as e:
        pendientes.append("cierre")
        registrar_evento("compensacion", cita, "mysql", detalle={"accion": "cierre_pendiente", "causa": str(e)[:300]})

    resultado["estado"] = "completo" if not pendientes else "completo_con_pendientes"
    resultado["pendientes"] = pendientes
    PROCESOS.labels(resultado["estado"]).inc()
    return resultado


# ------------------------------------------------------------------ solicitudes aleatorias (simulador)

_catalogos = {}


def _cargar_catalogos():
    """IDs válidos para armar citas al azar. Se leen una vez (con respaldo en la réplica)."""
    with mysql.lectura() as cur:
        cur.execute("SELECT MAX(paciente_id) AS n FROM paciente_datos")
        _catalogos["max_paciente"] = cur.fetchone()["n"]
        cur.execute("SELECT medico_id FROM medico WHERE activo")
        _catalogos["medicos"] = [f["medico_id"] for f in cur.fetchall()]
        cur.execute("SELECT consultorio_id FROM consultorio")
        _catalogos["consultorios"] = [f["consultorio_id"] for f in cur.fetchall()]


def solicitud_aleatoria():
    if not _catalogos:
        _cargar_catalogos()
    motivo, diagnostico = random.choice(DIAGNOSTICOS)
    return {
        "paciente_id": random.randint(1, _catalogos["max_paciente"]),
        "medico_id": random.choice(_catalogos["medicos"]),
        "consultorio_id": random.choice(_catalogos["consultorios"]),
        "motivo": motivo, "diagnostico": diagnostico,
        "signos_vitales": {"presion_sistolica": random.randint(100, 160),
                           "presion_diastolica": random.randint(60, 100),
                           "frecuencia_cardiaca": random.randint(58, 110),
                           "temperatura": round(random.uniform(36.0, 39.0), 1),
                           "peso": round(random.uniform(10, 110), 1)},
        "plan": "Tratamiento y revaloración en 7 días",
        "estudios": random.sample(ESTUDIOS_LAB, random.choice([0, 0, 1, 2])),
        "cantidad": random.randint(1, 3),
    }
