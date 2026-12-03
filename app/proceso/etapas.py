"""Las 6 etapas del proceso de negocio: la atención de una cita médica.

Cada etapa es UNA transacción en UN motor (o en un motor más el registro de eventos).
Lo que no existe es una transacción que abarque a los tres motores: de eso se encarga
la saga (saga.py), que encadena las etapas y compensa si alguna falla.
"""

from datetime import datetime, timezone

from bson import ObjectId

from app.db import mongo, mysql, postgres
from app.metricas import medir

COSTO_CONSULTA = 500.0


class ErrorNegocio(Exception):
    """Una regla del negocio impide continuar (no es una falla de infraestructura)."""


def ahora():
    return datetime.now(timezone.utc).replace(microsecond=0)


# ------------------------------------------------------------------ consulta de apoyo

def obtener_cita(cita_id):
    """Datos de una cita con su médico, especialidad y sucursal (MySQL, con respaldo en la réplica)."""
    with mysql.lectura() as cur:
        cur.execute("""
            SELECT c.cita_id, c.paciente_id, c.medico_id, c.consultorio_id, c.estado, c.motivo,
                   co.sucursal_id, e.nombre AS especialidad
            FROM cita c
            JOIN medico m       ON m.medico_id = c.medico_id
            JOIN especialidad e ON e.especialidad_id = m.especialidad_id
            JOIN consultorio co ON co.consultorio_id = c.consultorio_id
            WHERE c.cita_id = %s""", (cita_id,))
        cita = cur.fetchone()
    if not cita:
        raise ErrorNegocio(f"La cita {cita_id} no existe")
    return cita


# ------------------------------------------------------------------ etapa 1: MySQL

def agendar(paciente_id, medico_id, consultorio_id, fecha_hora, motivo):
    """Valida paciente, médico y consultorio e inserta la cita como 'programada'."""
    with medir("1_agendar", "mysql"), mysql.escritura() as cur:
        cur.execute("SELECT paciente_id FROM paciente_datos WHERE paciente_id = %s", (paciente_id,))
        if not cur.fetchone():
            raise ErrorNegocio(f"El paciente {paciente_id} no existe")

        cur.execute("""SELECT e.nombre AS especialidad FROM medico m
                       JOIN especialidad e ON e.especialidad_id = m.especialidad_id
                       WHERE m.medico_id = %s AND m.activo""", (medico_id,))
        medico = cur.fetchone()
        if not medico:
            raise ErrorNegocio(f"El médico {medico_id} no existe o no está activo")

        cur.execute("SELECT sucursal_id FROM consultorio WHERE consultorio_id = %s", (consultorio_id,))
        consultorio = cur.fetchone()
        if not consultorio:
            raise ErrorNegocio(f"El consultorio {consultorio_id} no existe")

        cur.execute("""INSERT INTO cita (paciente_id, medico_id, consultorio_id, fecha_hora, motivo)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (paciente_id, medico_id, consultorio_id, fecha_hora.replace(tzinfo=None), motivo))
        cita_id = cur.lastrowid

    return {"cita_id": cita_id, "paciente_id": paciente_id, "medico_id": medico_id,
            "consultorio_id": consultorio_id, "sucursal_id": consultorio["sucursal_id"],
            "especialidad": medico["especialidad"], "motivo": motivo, "estado": "programada"}


# ------------------------------------------------------------------ etapa 2: MySQL

def check_in(cita):
    """El paciente llega: la cita pasa de 'programada' a 'en_espera'."""
    with medir("2_check_in", "mysql"), mysql.escritura() as cur:
        cur.execute("UPDATE cita SET estado = 'en_espera' WHERE cita_id = %s AND estado = 'programada'",
                    (cita["cita_id"],))
        if cur.rowcount == 0:
            raise ErrorNegocio(f"La cita {cita['cita_id']} no está programada")
    return {"estado": "en_espera"}


# ------------------------------------------------------------------ etapa 3: MongoDB

def registrar_nota(cita, diagnostico, signos_vitales, plan):
    """Inserta la nota de consulta y la agrega al expediente del paciente.

    Las dos escrituras van en UNA transacción de MongoDB. Como notas_consulta y expedientes
    pueden vivir en shards distintos, es una transacción distribuida que coordina el mongos.
    """
    nota_id = ObjectId()
    fecha = ahora()
    nota = {"_id": nota_id, "paciente_id": cita["paciente_id"], "cita_id": cita["cita_id"],
            "medico_id": cita["medico_id"], "especialidad": cita["especialidad"], "fecha": fecha,
            "motivo": cita["motivo"] or "Consulta", "diagnostico": diagnostico,
            "signos_vitales": signos_vitales, "plan": plan, "estudios_solicitados": []}

    def transaccion(sesion):
        mongo.db.notas_consulta.insert_one(nota, session=sesion)
        mongo.db.expedientes.update_one(
            {"paciente_id": cita["paciente_id"]},
            {"$push": {"consultas": {"nota_id": nota_id, "fecha": fecha, "medico_id": cita["medico_id"]}},
             "$set": {"actualizado_en": fecha},
             "$setOnInsert": {"alergias": [], "creado_en": fecha}},   # por si el paciente es nuevo
            upsert=True, session=sesion)

    with medir("3_nota", "mongodb"), mongo.cliente.start_session() as sesion:
        sesion.with_transaction(transaccion)
    return {"nota_id": str(nota_id)}


# ------------------------------------------------------------------ etapa 4: MongoDB

def solicitar_estudios(cita, nota_id, claves):
    """Valida los estudios contra el catálogo y crea una orden 'solicitado' por cada uno."""
    nota_id = ObjectId(nota_id)
    with medir("4_estudios", "mongodb"):
        catalogo = {e["clave"]: e for e in mongo.db.catalogo_estudios.find(
            {"clave": {"$in": claves}, "activo": True}, {"clave": 1, "precio": 1})}
        faltan = [c for c in claves if c not in catalogo]
        if faltan:
            raise ErrorNegocio(f"Estudios no válidos: {', '.join(faltan)}")

        fecha = ahora()
        mongo.db.resultados_laboratorio.insert_many([
            {"paciente_id": cita["paciente_id"], "nota_id": nota_id, "clave_estudio": c,
             "estado": "solicitado", "solicitado_en": fecha} for c in claves])
        mongo.db.notas_consulta.update_one({"_id": nota_id, "paciente_id": cita["paciente_id"]},
                                           {"$set": {"estudios_solicitados": claves}})
    costo = sum(float(catalogo[c]["precio"].to_decimal()) for c in claves)
    return {"estudios": claves, "costo": costo}


# ------------------------------------------------------------------ etapa 5: PostgreSQL

def surtir_receta(cita, inventario_id=None, cantidad=1, indicaciones="1 cada 8 horas por 5 días"):
    """Receta y surtido en la farmacia de la sucursal de la cita, en UNA transacción:
    inserta la receta, descuenta el inventario y registra el movimiento en la partición de esa sucursal.
    Si el producto queda bajo el mínimo, se reabastece en la misma transacción."""
    sucursal = cita["sucursal_id"]
    with medir("5_receta", "postgresql"), postgres.escritura() as cur:
        if inventario_id is None:      # el simulador no elige medicamento: se toma uno con existencia
            cur.execute("""SELECT inventario_id FROM inventario_farmacia
                           WHERE sucursal_id = %s AND existencia >= %s ORDER BY random() LIMIT 1""",
                        (sucursal, cantidad))
            fila = cur.fetchone()
            if not fila:
                raise ErrorNegocio(f"La sucursal {sucursal} no tiene existencias")
            inventario_id = fila["inventario_id"]

        # FOR UPDATE bloquea el renglón: dos surtidos simultáneos del mismo producto no se pisan
        cur.execute("""SELECT medicamento, existencia, stock_minimo, precio_unitario FROM inventario_farmacia
                       WHERE inventario_id = %s AND sucursal_id = %s FOR UPDATE""", (inventario_id, sucursal))
        producto = cur.fetchone()
        if not producto:
            raise ErrorNegocio(f"El producto {inventario_id} no existe en la sucursal {sucursal}")
        if producto["existencia"] < cantidad:
            raise ErrorNegocio(f"Existencia insuficiente de {producto['medicamento']}")

        cur.execute("""INSERT INTO receta (sucursal_id, inventario_id, cita_id, paciente_id, medico_id,
                                           cantidad, indicaciones, estado, surtida_en)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, 'surtida', now()) RETURNING receta_id""",
                    (sucursal, inventario_id, cita["cita_id"], cita["paciente_id"], cita["medico_id"],
                     cantidad, indicaciones))
        receta_id = cur.fetchone()["receta_id"]
        cur.execute("""UPDATE inventario_farmacia SET existencia = existencia - %s, actualizado_en = now()
                       WHERE inventario_id = %s""", (cantidad, inventario_id))
        cur.execute("""INSERT INTO movimiento_inventario (sucursal_id, inventario_id, tipo, cantidad)
                       VALUES (%s, %s, 'surtido', %s)""", (sucursal, inventario_id, -cantidad))

        if producto["existencia"] - cantidad < producto["stock_minimo"]:
            cur.execute("""UPDATE inventario_farmacia SET existencia = existencia + 200, actualizado_en = now()
                           WHERE inventario_id = %s""", (inventario_id,))
            cur.execute("""INSERT INTO movimiento_inventario (sucursal_id, inventario_id, tipo, cantidad)
                           VALUES (%s, %s, 'reabasto', 200)""", (sucursal, inventario_id))

    return {"receta_id": receta_id, "medicamento": producto["medicamento"],
            "costo": float(producto["precio_unitario"]) * cantidad}


# ------------------------------------------------------------------ etapa 6: MySQL

def cerrar_cita(cita, costo_extra=0.0):
    """Cierre y facturación: lee la aseguradora del fragmento sensible y marca la cita como completada."""
    with medir("6_cierre", "mysql"), mysql.escritura() as cur:
        cur.execute("""SELECT s.aseguradora, s.numero_poliza FROM cita c
                       JOIN paciente_sensible s ON s.paciente_id = c.paciente_id
                       WHERE c.cita_id = %s""", (cita["cita_id"],))
        seguro = cur.fetchone() or {}
        cur.execute("UPDATE cita SET estado = 'completada' WHERE cita_id = %s AND estado = 'en_espera'",
                    (cita["cita_id"],))
        if cur.rowcount == 0:
            raise ErrorNegocio(f"La cita {cita['cita_id']} no está en espera")
    return {"estado": "completada", "aseguradora": seguro.get("aseguradora"),
            "total": round(COSTO_CONSULTA + costo_extra, 2)}


# ------------------------------------------------------------------ compensación

def cancelar_cita(cita_id):
    """Compensación de la saga: la cita queda cancelada en MySQL."""
    with medir("compensacion", "mysql"), mysql.escritura() as cur:
        cur.execute("UPDATE cita SET estado = 'cancelada' WHERE cita_id = %s AND estado <> 'completada'",
                    (cita_id,))
