#!/usr/bin/env python3
"""
Genera y carga los datos iniciales del hospital en los tres motores.

  MySQL      (primario PC1:3307)  especialidades, consultorios, médicos, pacientes (2 fragmentos), citas
  PostgreSQL (primario PC2:5433)  sucursales, inventario, camas, turnos, recetas, movimientos (5 particiones)
  MongoDB    (mongos 27017-27019) catálogo de estudios, expedientes, notas, resultados, eventos

Todos los datos se generan primero en memoria y después se cargan, así los IDs
coinciden entre motores: la receta 123 de PostgreSQL apunta a una cita que existe
en MySQL, y la nota de MongoDB a esa misma cita y paciente.

Uso (desde la raíz del repositorio, en PC1):
  python datos/generar_datos.py                 carga los tres motores (deben estar vacíos)
  python datos/generar_datos.py --reiniciar     borra los datos anteriores y vuelve a cargar
  python datos/generar_datos.py --solo mysql    carga solo un motor (mysql, postgres o mongo)
"""

import argparse
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote_plus

import psycopg
import pymysql
from bson import ObjectId
from bson.decimal128 import Decimal128
from faker import Faker
from pymongo import MongoClient
from pymongo.errors import OperationFailure

# ---------------------------------------------------------------- parámetros

SEMILLA = 42                     # misma semilla = mismos datos en cada corrida
N_PACIENTES = 15_000
N_MEDICOS = 300
N_CITAS = 25_000
DIAS_HISTORIA = 730              # citas de los últimos 2 años...
DIAS_FUTURO = 30                 # ...y del próximo mes
DIAS_TURNOS = 60                 # turnos del personal de los últimos 60 días

# Sesgo a propósito: la sede 1 es el hospital grande. Más consultorios = más
# citas = más recetas = partición más grande de movimiento_inventario (skew).
CONSULTORIOS_POR_SUCURSAL = {1: 40, 2: 20, 3: 15, 4: 15, 5: 10}

RAIZ = Path(__file__).resolve().parent.parent
# Fecha de referencia FIJA: con ella y la semilla, cualquier recarga (de un motor o de
# los tres, hoy o mañana) produce exactamente los mismos datos y las fechas cuadran entre motores.
AHORA = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
# ---------------------------------------------------------------- catálogos fijos

ESPECIALIDADES = [
    ("Medicina General", "Atención primaria y consulta externa"),
    ("Pediatría", "Atención de niños y adolescentes"),
    ("Ginecología", "Salud de la mujer"),
    ("Cardiología", "Corazón y sistema circulatorio"),
    ("Dermatología", "Piel, pelo y uñas"),
    ("Traumatología", "Lesiones del sistema musculoesquelético"),
    ("Neurología", "Sistema nervioso"),
    ("Oftalmología", "Ojos y visión"),
    ("Otorrinolaringología", "Oído, nariz y garganta"),
    ("Endocrinología", "Glándulas y hormonas"),
    ("Gastroenterología", "Aparato digestivo"),
    ("Neumología", "Aparato respiratorio"),
    ("Urología", "Vías urinarias"),
    ("Psiquiatría", "Salud mental"),
    ("Medicina Interna", "Enfermedades del adulto"),
]

SUCURSALES = [
    (1, "Hospital Central", "Aguascalientes", "Av. Adolfo López Mateos 1001, Centro", "4499100001"),
    (2, "Clínica Norte", "Jesús María", "Blvd. a Zacatecas 500", "4499100002"),
    (3, "Clínica Calvillo", "Calvillo", "Calle Hidalgo 12, Centro", "4959560003"),
    (4, "Clínica Rincón", "Rincón de Romos", "Av. Juárez 230", "4659510004"),
    (5, "Clínica Pabellón", "Pabellón de Arteaga", "Calle Morelos 88", "4659580005"),
]

# (medicamento, [presentaciones], precio base)
MEDICAMENTOS = [
    ("Paracetamol", ["tabletas 500 mg c/20", "jarabe 120 ml"], 35),
    ("Ibuprofeno", ["tabletas 400 mg c/20", "suspensión 100 ml"], 48),
    ("Amoxicilina", ["cápsulas 500 mg c/12", "suspensión 250 mg/5 ml"], 95),
    ("Omeprazol", ["cápsulas 20 mg c/14", "cápsulas 40 mg c/7"], 60),
    ("Metformina", ["tabletas 850 mg c/30", "tabletas 500 mg c/30"], 55),
    ("Losartán", ["tabletas 50 mg c/30", "tabletas 100 mg c/30"], 80),
    ("Enalapril", ["tabletas 10 mg c/30", "tabletas 20 mg c/30"], 45),
    ("Atorvastatina", ["tabletas 20 mg c/30", "tabletas 40 mg c/30"], 120),
    ("Salbutamol", ["inhalador 100 mcg", "jarabe 120 ml"], 150),
    ("Loratadina", ["tabletas 10 mg c/10", "jarabe 60 ml"], 40),
    ("Naproxeno", ["tabletas 250 mg c/30", "suspensión 100 ml"], 50),
    ("Diclofenaco", ["tabletas 100 mg c/20", "gel 1% 60 g"], 45),
    ("Ciprofloxacino", ["tabletas 500 mg c/14", "solución oftálmica 5 ml"], 110),
    ("Azitromicina", ["tabletas 500 mg c/3", "suspensión 200 mg/5 ml"], 130),
    ("Insulina glargina", ["pluma 100 UI/ml", "frasco 10 ml"], 650),
    ("Levotiroxina", ["tabletas 50 mcg c/50", "tabletas 100 mcg c/50"], 90),
    ("Clonazepam", ["tabletas 2 mg c/30", "gotas 2.5 mg/ml"], 140),
    ("Sertralina", ["tabletas 50 mg c/14", "tabletas 100 mg c/14"], 170),
    ("Ranitidina", ["tabletas 150 mg c/20", "jarabe 150 ml"], 55),
    ("Metoclopramida", ["tabletas 10 mg c/20", "solución inyectable 10 mg"], 40),
    ("Butilhioscina", ["grageas 10 mg c/10", "solución inyectable 20 mg"], 65),
    ("Ketorolaco", ["tabletas 10 mg c/10", "solución inyectable 30 mg"], 70),
    ("Prednisona", ["tabletas 5 mg c/20", "tabletas 50 mg c/20"], 60),
    ("Dexametasona", ["tabletas 0.5 mg c/30", "solución inyectable 8 mg"], 85),
    ("Ácido fólico", ["tabletas 5 mg c/20", "tabletas 0.4 mg c/90"], 30),
    ("Sulfato ferroso", ["tabletas 200 mg c/30", "jarabe 120 ml"], 35),
    ("Clopidogrel", ["tabletas 75 mg c/14", "tabletas 75 mg c/28"], 210),
    ("Ácido acetilsalicílico", ["tabletas 100 mg c/30", "tabletas 500 mg c/20"], 25),
    ("Fluconazol", ["cápsulas 150 mg c/1", "cápsulas 100 mg c/10"], 75),
    ("Suero oral", ["sobre 27.9 g", "solución 500 ml"], 20),
]

# Estudios: (clave, nombre, tipo, precio, [(parámetro, unidad, mín, máx)])
ESTUDIOS = [
    ("BH", "Biometría hemática", "laboratorio", 180, [
        ("Hemoglobina", "g/dL", 12.0, 17.5), ("Leucocitos", "10^3/uL", 4.5, 11.0),
        ("Plaquetas", "10^3/uL", 150, 450)]),
    ("QS3", "Química sanguínea de 3 elementos", "laboratorio", 220, [
        ("Glucosa", "mg/dL", 70, 100), ("Urea", "mg/dL", 15, 45), ("Creatinina", "mg/dL", 0.6, 1.2)]),
    ("PL", "Perfil de lípidos", "laboratorio", 350, [
        ("Colesterol total", "mg/dL", 0, 200), ("Triglicéridos", "mg/dL", 0, 150),
        ("HDL", "mg/dL", 40, 90), ("LDL", "mg/dL", 0, 130)]),
    ("HBA1C", "Hemoglobina glucosilada", "laboratorio", 300, [("HbA1c", "%", 4.0, 5.6)]),
    ("EGO", "Examen general de orina", "laboratorio", 120, [
        ("Densidad", "", 1.005, 1.030), ("pH", "", 4.5, 8.0)]),
    ("PFH", "Pruebas de función hepática", "laboratorio", 400, [
        ("ALT", "U/L", 7, 56), ("AST", "U/L", 10, 40), ("Bilirrubina total", "mg/dL", 0.1, 1.2)]),
    ("TSH", "Hormona estimulante de tiroides", "laboratorio", 280, [("TSH", "mUI/L", 0.4, 4.0)]),
    ("ELEC", "Electrolitos séricos", "laboratorio", 260, [
        ("Sodio", "mmol/L", 135, 145), ("Potasio", "mmol/L", 3.5, 5.1), ("Cloro", "mmol/L", 98, 107)]),
    ("PCR", "Proteína C reactiva", "laboratorio", 200, [("PCR", "mg/L", 0, 10)]),
    ("TP", "Tiempos de coagulación", "laboratorio", 230, [("TP", "s", 11, 13.5), ("TTP", "s", 25, 35)]),
    ("RXT", "Radiografía de tórax", "imagen", 450, []),
    ("USGA", "Ultrasonido abdominal", "imagen", 900, []),
    ("TACC", "Tomografía de cráneo", "imagen", 2800, []),
    ("ECG", "Electrocardiograma", "imagen", 350, []),
    ("MAST", "Mastografía", "imagen", 1100, []),
]
CLAVES_LAB = [e[0] for e in ESTUDIOS if e[2] == "laboratorio"]
CLAVES_IMG = [e[0] for e in ESTUDIOS if e[2] == "imagen"]
ESTUDIO_POR_CLAVE = {e[0]: e for e in ESTUDIOS}

# (motivo, diagnóstico)
CUADROS = [
    ("Dolor de garganta y fiebre", "Faringoamigdalitis aguda"),
    ("Tos y escurrimiento nasal", "Infección de vías respiratorias altas"),
    ("Dolor abdominal", "Gastritis aguda"),
    ("Diarrea", "Gastroenteritis infecciosa"),
    ("Control de glucosa", "Diabetes mellitus tipo 2 en control"),
    ("Control de presión arterial", "Hipertensión arterial sistémica"),
    ("Dolor de cabeza", "Cefalea tensional"),
    ("Dolor lumbar", "Lumbalgia mecánica"),
    ("Erupción en la piel", "Dermatitis de contacto"),
    ("Ardor al orinar", "Infección de vías urinarias"),
    ("Revisión general", "Paciente sano"),
    ("Dificultad para respirar", "Crisis asmática leve"),
    ("Cansancio", "Anemia ferropénica"),
    ("Dolor de rodilla", "Esguince de rodilla grado I"),
    ("Ansiedad", "Trastorno de ansiedad generalizada"),
]
ALERGIAS = ["Penicilina", "Sulfas", "AINEs", "Látex", "Mariscos", "Polen", "Ácaros", "Yodo"]
CRONICAS = ["Diabetes tipo 2", "Hipertensión", "Asma", "Hipotiroidismo", "Dislipidemia",
            "Obesidad", "Enfermedad renal crónica", "Artritis reumatoide"]
ASEGURADORAS = ["IMSS", "ISSSTE", "GNP Seguros", "AXA Seguros", "MetLife", "Seguros Monterrey"]
INDICACIONES = ["1 cada 8 horas por 5 días", "1 cada 12 horas por 7 días", "1 cada 24 horas",
                "1 cada 6 horas si hay dolor", "Aplicar 2 veces al día", "1 en ayuno diario"]


# ---------------------------------------------------------------- utilidades

def leer_env(ruta):
    """Lee un archivo .env (CLAVE=valor) sin depender de librerías extra."""
    env = {}
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if linea and not linea.startswith("#") and "=" in linea:
            clave, valor = linea.split("=", 1)
            env[clave.strip()] = valor.strip()
    return env


def en_lotes(filas, tam=2000):
    for i in range(0, len(filas), tam):
        yield filas[i:i + tam]


def fecha_aleatoria(desde, hasta):
    return desde + timedelta(seconds=random.randint(0, int((hasta - desde).total_seconds())))


def sin_tz(dt):
    """MySQL DATETIME no guarda zona horaria: se guarda la hora UTC tal cual."""
    return dt.replace(tzinfo=None)


# ---------------------------------------------------------------- generación

def generar():
    random.seed(SEMILLA)
    Faker.seed(SEMILLA)
    fake = Faker("es_MX")
    d = {}

    # --- MySQL: catálogos
    d["especialidades"] = [(i + 1, n, desc) for i, (n, desc) in enumerate(ESPECIALIDADES)]

    d["consultorios"] = []
    for suc, cantidad in CONSULTORIOS_POR_SUCURSAL.items():
        for k in range(1, cantidad + 1):
            d["consultorios"].append((len(d["consultorios"]) + 1, suc, f"C-{k:02d}", (k - 1) // 10 + 1))
    suc_de_consultorio = {c[0]: c[1] for c in d["consultorios"]}

    d["medicos"] = []
    for i in range(1, N_MEDICOS + 1):
        nombre = fake.first_name_female() if random.random() < 0.5 else fake.first_name_male()
        d["medicos"].append((i, nombre, fake.last_name(), fake.last_name(), str(10_000_000 + i * 37),
                             random.randint(1, len(ESPECIALIDADES)), random.random() < 0.95))
    medicos_activos = [m[0] for m in d["medicos"] if m[6]]
    especialidad_de_medico = {m[0]: ESPECIALIDADES[m[5] - 1][0] for m in d["medicos"]}
    nombre_de_medico = {m[0]: f"{m[1]} {m[2]} {m[3]}" for m in d["medicos"]}

    # --- MySQL: paciente en sus dos fragmentos
    d["paciente_datos"], d["paciente_sensible"] = [], []
    sangre = ["O+", "O-", "A+", "A-", "B+", "B-", "AB+", "AB-"]
    for i in range(1, N_PACIENTES + 1):
        sexo = random.choices(["M", "F", "O"], weights=[49, 49, 2])[0]
        nombre = fake.first_name_male() if sexo == "M" else fake.first_name_female()
        registro = fecha_aleatoria(AHORA - timedelta(days=DIAS_HISTORIA + 365), AHORA - timedelta(days=DIAS_HISTORIA))
        d["paciente_datos"].append((
            i, nombre, fake.last_name(), fake.last_name(),
            fake.date_of_birth(minimum_age=0, maximum_age=95), sexo,
            random.choices(sangre, weights=[56, 2, 27, 1, 9, 1, 3, 1])[0], registro))
        asegurado = random.random() < 0.6
        d["paciente_sensible"].append((
            i, fake.unique.curp(), f"{fake.street_address()}, {fake.city()}"[:200],
            "449" + str(random.randint(1_000_000, 9_999_999)),
            fake.free_email() if random.random() < 0.7 else None,
            random.choice(ASEGURADORAS) if asegurado else None,
            f"POL-{random.randint(10_000_000, 99_999_999)}" if asegurado else None))
    registro_de_paciente = {p[0]: p[7] for p in d["paciente_datos"]}

    # --- MySQL: citas (ordenadas por fecha para que el ID crezca con el tiempo)
    fechas = []
    for _ in range(N_CITAS):
        f = fecha_aleatoria(AHORA - timedelta(days=DIAS_HISTORIA), AHORA + timedelta(days=DIAS_FUTURO))
        fechas.append(f.replace(hour=random.randint(8, 19), minute=random.choice([0, 20, 40]), second=0))
    fechas.sort()
    d["citas"] = []
    for i, f in enumerate(fechas, start=1):
        if f > AHORA:
            estado = "programada"
        else:
            estado = "completada" if random.random() < 0.85 else "cancelada"
        consultorio = random.randint(1, len(d["consultorios"]))
        motivo, diagnostico = random.choice(CUADROS)
        d["citas"].append({
            "id": i, "paciente": random.randint(1, N_PACIENTES), "medico": random.choice(medicos_activos),
            "consultorio": consultorio, "sucursal": suc_de_consultorio[consultorio],
            "fecha": f, "estado": estado, "motivo": motivo, "diagnostico": diagnostico,
            "creada": min(f, AHORA) - timedelta(days=random.randint(1, 20), hours=random.randint(0, 10)),
        })
    completadas = [c for c in d["citas"] if c["estado"] == "completada"]

    # --- PostgreSQL: inventario (el ID lo asigna PostgreSQL; aquí se usa la llave natural)
    d["inventario"] = []
    for suc, *_ in SUCURSALES:
        for med, presentaciones, precio in MEDICAMENTOS:
            for k, pres in enumerate(presentaciones):
                d["inventario"].append((suc, med, pres, random.randint(40, 600), 30,
                                        Decimal(precio * (1 + 0.4 * k)).quantize(Decimal("0.01"))))

    # --- PostgreSQL: camas
    areas = ["urgencias", "hospitalizacion", "terapia_intensiva", "pediatria"]
    d["camas"] = []
    for suc, cantidad in CONSULTORIOS_POR_SUCURSAL.items():
        for k in range(1, cantidad * 2 + 1):
            estado = random.choices(["ocupada", "disponible", "limpieza", "mantenimiento"], weights=[55, 30, 10, 5])[0]
            d["camas"].append((suc, f"{k:03d}", random.choices(areas, weights=[25, 50, 10, 15])[0],
                               (k - 1) // 20, estado,
                               random.randint(1, N_PACIENTES) if estado == "ocupada" else None))

    # --- PostgreSQL: turnos del personal
    d["turnos"] = []
    for suc, cantidad in CONSULTORIOS_POR_SUCURSAL.items():
        plantilla = {p: [fake.name() for _ in range(cantidad // 2 + 4)]
                     for p in ["enfermeria", "farmacia", "camillero", "administrativo"]}
        personal_por_turno = {"medico": max(1, cantidad // 10), "enfermeria": max(2, cantidad // 8),
                              "farmacia": 1, "camillero": 1, "administrativo": 1}
        for dia in range(DIAS_TURNOS):
            fecha = (AHORA - timedelta(days=dia)).date()
            for turno in ["matutino", "vespertino", "nocturno"]:
                vistos = set()
                for puesto, n in personal_por_turno.items():
                    if puesto == "medico":
                        elegidos = [(nombre_de_medico[m], m) for m in random.sample(medicos_activos, n)]
                    else:
                        elegidos = [(e, None) for e in random.sample(plantilla[puesto], n)]
                    for empleado, medico_id in elegidos:
                        if empleado not in vistos:
                            vistos.add(empleado)
                            d["turnos"].append((suc, empleado, puesto, medico_id, fecha, turno))

    # --- PostgreSQL: recetas (solo de citas completadas)
    d["recetas"] = []
    for c in completadas:
        if random.random() < 0.7:
            for _ in range(random.choice([1, 1, 2])):
                med, presentaciones, _precio = random.choice(MEDICAMENTOS)
                emitida = c["fecha"] + timedelta(minutes=30)
                estado = random.choices(["surtida", "pendiente", "cancelada"], weights=[90, 5, 5])[0]
                d["recetas"].append({
                    "sucursal": c["sucursal"], "llave": (c["sucursal"], med, random.choice(presentaciones)),
                    "cita": c["id"], "paciente": c["paciente"], "medico": c["medico"],
                    "cantidad": random.randint(1, 3), "indicaciones": random.choice(INDICACIONES),
                    "estado": estado, "emitida": emitida,
                    "surtida": emitida + timedelta(minutes=random.randint(5, 90)) if estado == "surtida" else None})

    # --- MongoDB: notas, resultados y expedientes
    d["notas"], d["resultados"] = [], []
    consultas_de_paciente = {}
    for c in completadas:
        fecha_nota = c["fecha"] + timedelta(minutes=15)
        nota_id = ObjectId()
        estudios = []
        if random.random() < 0.35:
            estudios = random.sample(CLAVES_LAB, random.choice([1, 1, 2]))
            if random.random() < 0.2:
                estudios.append(random.choice(CLAVES_IMG))
        c["nota_id"], c["estudios"] = nota_id, estudios
        d["notas"].append({
            "_id": nota_id, "paciente_id": c["paciente"], "cita_id": c["id"], "medico_id": c["medico"],
            "especialidad": especialidad_de_medico[c["medico"]], "fecha": fecha_nota,
            "motivo": c["motivo"], "diagnostico": c["diagnostico"],
            "signos_vitales": {
                "presion_sistolica": random.randint(100, 160), "presion_diastolica": random.randint(60, 100),
                "frecuencia_cardiaca": random.randint(58, 110), "temperatura": round(random.uniform(36.0, 39.2), 1),
                "peso": round(random.uniform(8, 120), 1)},
            "exploracion": {"general": "Consciente, orientado, hidratado",
                            "hallazgos": random.choice(["Sin alteraciones", "Faringe hiperémica",
                                                        "Dolor a la palpación", "Murmullo vesicular disminuido"])},
            "plan": random.choice(["Tratamiento sintomático y revaloración en 7 días",
                                   "Control mensual", "Estudios de laboratorio y cita de seguimiento",
                                   "Referencia a especialidad"]),
            "estudios_solicitados": estudios})
        consultas_de_paciente.setdefault(c["paciente"], []).append(
            {"nota_id": nota_id, "fecha": fecha_nota, "medico_id": c["medico"]})

        for clave in estudios:
            _, nombre, tipo, _, parametros = ESTUDIO_POR_CLAVE[clave]
            solicitado = fecha_nota + timedelta(minutes=5)
            reciente = AHORA - solicitado < timedelta(days=3)
            estado = (random.choice(["solicitado", "en_proceso"]) if reciente
                      else random.choices(["completado", "cancelado"], weights=[95, 5])[0])
            r = {"paciente_id": c["paciente"], "nota_id": nota_id, "clave_estudio": clave,
                 "estado": estado, "solicitado_en": solicitado}
            if estado == "completado":
                r["completado_en"] = solicitado + timedelta(hours=random.randint(2, 48))
                if tipo == "laboratorio":
                    r["resultados"] = []
                    for p, unidad, minimo, maximo in parametros:
                        ancho = maximo - minimo
                        valor = round(random.uniform(minimo - 0.2 * ancho, maximo + 0.2 * ancho), 2)
                        r["resultados"].append({"parametro": p, "valor": valor, "unidad": unidad,
                                                "fuera_de_rango": not (minimo <= valor <= maximo)})
                else:
                    r["informe"] = random.choice(["Sin hallazgos patológicos.",
                                                  "Hallazgos inespecíficos, correlacionar con clínica.",
                                                  "Se observan cambios leves, se sugiere control."])
            d["resultados"].append(r)

    d["expedientes"] = []
    for i in range(1, N_PACIENTES + 1):
        consultas = consultas_de_paciente.get(i, [])
        creado = registro_de_paciente[i]
        d["expedientes"].append({
            "paciente_id": i,
            "alergias": random.sample(ALERGIAS, random.choices([0, 1, 2], weights=[70, 22, 8])[0]),
            "enfermedades_cronicas": random.sample(CRONICAS, random.choices([0, 1, 2], weights=[60, 30, 10])[0]),
            "antecedentes": {"tabaquismo": random.random() < 0.2, "alcoholismo": random.random() < 0.15,
                             "heredofamiliares": random.sample(CRONICAS, random.randint(0, 2))},
            "consultas": consultas, "creado_en": creado,
            "actualizado_en": consultas[-1]["fecha"] if consultas else creado})

    # --- MongoDB: eventos (el rastro del proceso de negocio de cada cita)
    surtidas_por_cita = {}
    for r in d["recetas"]:
        if r["estado"] == "surtida":
            surtidas_por_cita.setdefault(r["cita"], []).append(r)
    d["eventos"] = []

    def evento(tipo, c, motor, fecha, detalle=None):
        e = {"tipo": tipo, "paciente_id": c["paciente"], "cita_id": c["id"], "motor": motor,
             "exito": True, "fecha": fecha}
        if detalle:
            e["detalle"] = detalle
        d["eventos"].append(e)

    for c in d["citas"]:
        evento("cita_agendada", c, "mysql", c["creada"], {"medico_id": c["medico"], "consultorio_id": c["consultorio"]})
        if c["estado"] != "completada":
            continue
        evento("check_in", c, "mysql", c["fecha"] - timedelta(minutes=10))
        evento("nota_registrada", c, "mongodb", c["fecha"] + timedelta(minutes=15), {"nota_id": str(c["nota_id"])})
        if c["estudios"]:
            evento("estudio_solicitado", c, "mongodb", c["fecha"] + timedelta(minutes=20), {"estudios": c["estudios"]})
        for r in surtidas_por_cita.get(c["id"], []):
            evento("receta_surtida", c, "postgresql", r["surtida"], {"sucursal_id": r["sucursal"], "medicamento": r["llave"][1]})
        evento("cita_cerrada", c, "mysql", c["fecha"] + timedelta(minutes=45))

    return d


# ---------------------------------------------------------------- carga: MySQL

def cargar_mysql(d, env, reiniciar):
    print("\n== MySQL (primario PC1:3307)")
    con = pymysql.connect(host=env["PC1_IP"], port=3307, user="root",
                          password=env["MYSQL_ROOT_PASSWORD"], database="hospital")
    cur = con.cursor()
    tablas = ["cita", "paciente_sensible", "paciente_datos", "medico", "consultorio", "especialidad"]

    cur.execute("SELECT COUNT(*) FROM paciente_datos")
    if cur.fetchone()[0] > 0:
        if not reiniciar:
            sys.exit("MySQL ya tiene datos. Usa --reiniciar para borrarlos y volver a cargar.")
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for t in tablas:
            cur.execute(f"TRUNCATE TABLE {t}")
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        print("  datos anteriores borrados")

    def insertar(sql, filas, nombre):
        for lote in en_lotes(filas):
            cur.executemany(sql, lote)
        con.commit()
        print(f"  {nombre:<18} {len(filas):>7,}")

    insertar("INSERT INTO especialidad (especialidad_id, nombre, descripcion) VALUES (%s, %s, %s)",
             d["especialidades"], "especialidad")
    insertar("INSERT INTO consultorio (consultorio_id, sucursal_id, numero, piso) VALUES (%s, %s, %s, %s)",
             d["consultorios"], "consultorio")
    insertar("INSERT INTO medico (medico_id, nombre, apellido_paterno, apellido_materno, cedula_profesional, "
             "especialidad_id, activo) VALUES (%s, %s, %s, %s, %s, %s, %s)", d["medicos"], "medico")
    insertar("INSERT INTO paciente_datos (paciente_id, nombre, apellido_paterno, apellido_materno, "
             "fecha_nacimiento, sexo, tipo_sangre, fecha_registro) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
             [p[:7] + (sin_tz(p[7]),) for p in d["paciente_datos"]], "paciente_datos")
    insertar("INSERT INTO paciente_sensible (paciente_id, curp, direccion, telefono, correo_electronico, "
             "aseguradora, numero_poliza) VALUES (%s, %s, %s, %s, %s, %s, %s)",
             d["paciente_sensible"], "paciente_sensible")
    insertar("INSERT INTO cita (cita_id, paciente_id, medico_id, consultorio_id, fecha_hora, estado, motivo, "
             "creada_en, actualizada_en) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
             [(c["id"], c["paciente"], c["medico"], c["consultorio"], sin_tz(c["fecha"]), c["estado"],
               c["motivo"], sin_tz(c["creada"]), sin_tz(min(c["fecha"], AHORA))) for c in d["citas"]], "cita")

    total = 0
    for t in tablas:
        cur.execute(f"SELECT COUNT(*) FROM {t}")
        total += cur.fetchone()[0]
    print(f"  {'TOTAL':<18} {total:>7,}")
    con.close()


# ---------------------------------------------------------------- carga: PostgreSQL

def cargar_postgres(d, env, reiniciar):
    print("\n== PostgreSQL (primario PC2:5433)")
    con = psycopg.connect(host=env["PC2_IP"], port=5433, user="postgres",
                          password=env["POSTGRES_PASSWORD"], dbname="hospital")
    cur = con.cursor()
    tablas = ["movimiento_inventario", "receta", "personal_turno", "cama", "inventario_farmacia", "sucursal"]

    cur.execute("SELECT COUNT(*) FROM sucursal")
    if cur.fetchone()[0] > 0:
        if not reiniciar:
            sys.exit("PostgreSQL ya tiene datos. Usa --reiniciar para borrarlos y volver a cargar.")
        cur.execute(f"TRUNCATE {', '.join(tablas)} RESTART IDENTITY")
        print("  datos anteriores borrados")

    def copiar(tabla, columnas, filas):
        # COPY es la carga masiva de PostgreSQL: mucho más rápido que un INSERT por fila
        with cur.copy(f"COPY {tabla} ({', '.join(columnas)}) FROM STDIN") as copia:
            for fila in filas:
                copia.write_row(fila)
        print(f"  {tabla:<22} {len(filas):>7,}")

    copiar("sucursal", ["sucursal_id", "nombre", "ciudad", "direccion", "telefono"], SUCURSALES)
    copiar("inventario_farmacia", ["sucursal_id", "medicamento", "presentacion", "existencia",
                                   "stock_minimo", "precio_unitario"], d["inventario"])

    # Los IDs del inventario los generó PostgreSQL: se leen para armar recetas y movimientos
    cur.execute("SELECT sucursal_id, medicamento, presentacion, inventario_id FROM inventario_farmacia")
    id_inventario = {(s, m, p): i for s, m, p, i in cur.fetchall()}

    copiar("cama", ["sucursal_id", "numero", "area", "piso", "estado", "paciente_id"], d["camas"])
    copiar("personal_turno", ["sucursal_id", "empleado", "puesto", "medico_id", "fecha", "turno"], d["turnos"])
    copiar("receta", ["sucursal_id", "inventario_id", "cita_id", "paciente_id", "medico_id", "cantidad",
                      "indicaciones", "estado", "emitida_en", "surtida_en"],
           [(r["sucursal"], id_inventario[r["llave"]], r["cita"], r["paciente"], r["medico"], r["cantidad"],
             r["indicaciones"], r["estado"], r["emitida"], r["surtida"]) for r in d["recetas"]])

    # Movimientos: un surtido por cada receta surtida, más reabastos y ajustes de cada producto
    movimientos = [(r["sucursal"], id_inventario[r["llave"]], "surtido", -r["cantidad"], r["surtida"])
                   for r in d["recetas"] if r["estado"] == "surtida"]
    for (suc, _m, _p), inv in id_inventario.items():
        dia = AHORA - timedelta(days=DIAS_HISTORIA)
        while dia < AHORA:
            movimientos.append((suc, inv, "reabasto", random.randint(20, 200), dia))
            dia += timedelta(days=random.randint(7, 14) * (1 if suc == 1 else 2))
        if random.random() < 0.5:
            movimientos.append((suc, inv, "ajuste", random.choice([-3, -2, -1, 1, 2]),
                                fecha_aleatoria(AHORA - timedelta(days=DIAS_HISTORIA), AHORA)))
    movimientos.sort(key=lambda m: m[4])
    copiar("movimiento_inventario", ["sucursal_id", "inventario_id", "tipo", "cantidad", "fecha_hora"], movimientos)
    con.commit()

    total = 0
    for t in tablas:
        cur.execute(f"SELECT COUNT(*) FROM {t}")
        total += cur.fetchone()[0]
    print(f"  {'TOTAL':<22} {total:>7,}")
    print("  movimiento_inventario por partición (fragmentación horizontal):")
    cur.execute("SELECT tableoid::regclass, COUNT(*) FROM movimiento_inventario GROUP BY 1 ORDER BY 1")
    for particion, n in cur.fetchall():
        print(f"    {str(particion):<26} {n:>7,}")
    con.close()


# ---------------------------------------------------------------- carga: MongoDB

def partir_expedientes(cliente):
    """expedientes usa shard key por rango: se corta a la mitad y cada mitad se
    manda a un shard distinto. Se hace con la colección vacía, así no hay datos
    que mover. No se asume cuál es el shard primario de la base: se mueven las dos."""
    mitad = N_PACIENTES // 2 + 1
    try:
        cliente.admin.command("split", "hospital.expedientes", middle={"paciente_id": mitad})
        print(f"  expedientes partido en paciente_id = {mitad}")
    except OperationFailure:
        print("  expedientes ya estaba partido")
    for desde, shard in [(1, "rs-shard1"), (mitad, "rs-shard2")]:
        try:
            cliente.admin.command("moveChunk", "hospital.expedientes", find={"paciente_id": desde}, to=shard)
            print(f"  chunk con paciente_id = {desde} movido a {shard}")
        except OperationFailure:
            print(f"  chunk con paciente_id = {desde} ya estaba en {shard}")


def cargar_mongo(d, env, reiniciar):
    print("\n== MongoDB (mongos PC1:27017, PC2:27018, PC3:27019)")
    uri = (f"mongodb://admin:{quote_plus(env['MONGO_ADMIN_PASSWORD'])}@"
           f"{env['PC1_IP']}:27017,{env['PC2_IP']}:27018,{env['PC3_IP']}:27019/?authSource=admin")
    cliente = MongoClient(uri, serverSelectionTimeoutMS=10_000)
    db = cliente["hospital"]
    colecciones = ["catalogo_estudios", "expedientes", "notas_consulta", "resultados_laboratorio", "eventos"]

    if db.expedientes.estimated_document_count() > 0:
        if not reiniciar:
            sys.exit("MongoDB ya tiene datos. Usa --reiniciar para borrarlos y volver a cargar.")
        for c in colecciones:
            db[c].delete_many({})   # delete y no drop: se conservan validadores, índices y sharding
        print("  datos anteriores borrados")

    partir_expedientes(cliente)

    catalogo = [{"clave": clave, "nombre": nombre, "tipo": tipo, "precio": Decimal128(f"{precio}.00"),
                 "activo": True,
                 "parametros": [{"nombre": p, "unidad": u, "rango_min": mn, "rango_max": mx}
                                for p, u, mn, mx in params]}
                for clave, nombre, tipo, precio, params in ESTUDIOS]

    for nombre, docs in [("catalogo_estudios", catalogo), ("expedientes", d["expedientes"]),
                         ("notas_consulta", d["notas"]), ("resultados_laboratorio", d["resultados"]),
                         ("eventos", d["eventos"])]:
        for lote in en_lotes(docs, 5000):
            db[nombre].insert_many(lote, ordered=False)
        print(f"  {nombre:<24} {len(docs):>7,}")

    total = sum(db[c].count_documents({}) for c in colecciones)
    print(f"  {'TOTAL':<24} {total:>7,}")
    cliente.close()


# ---------------------------------------------------------------- principal

def main():
    parser = argparse.ArgumentParser(description="Genera y carga los datos iniciales del hospital.")
    parser.add_argument("--reiniciar", action="store_true", help="borra los datos existentes antes de cargar")
    parser.add_argument("--solo", choices=["mysql", "postgres", "mongo"], help="carga solo este motor")
    args = parser.parse_args()

    env = leer_env(RAIZ / "infra" / "pc1" / ".env")
    inicio = time.time()
    print("Generando datos en memoria...")
    d = generar()
    print(f"  listo en {time.time() - inicio:.1f} s")

    if args.solo in (None, "mysql"):
        cargar_mysql(d, env, args.reiniciar)
    if args.solo in (None, "postgres"):
        cargar_postgres(d, env, args.reiniciar)
    if args.solo in (None, "mongo"):
        cargar_mongo(d, env, args.reiniciar)

    print(f"\nCarga terminada en {time.time() - inicio:.1f} s")


if __name__ == "__main__":
    main()
