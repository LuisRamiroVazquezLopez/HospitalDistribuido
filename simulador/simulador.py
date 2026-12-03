#!/usr/bin/env python3
"""
Simulador de transacciones del hospital distribuido.

Lanza procesos de atención completos (las 6 etapas sobre los tres motores) contra la API,
con varios trabajadores en paralelo y sin intervención manual. No usa librerías externas.

Uso (desde la raíz del repositorio, con la API corriendo):
  python simulador/simulador.py --total 1000                 1,000 atenciones con 10 trabajadores
  python simulador/simulador.py --total 10000 --trabajadores 50
  python simulador/simulador.py --continuo                   sin fin, hasta Ctrl+C (para las pruebas de falla)
  python simulador/simulador.py --total 100 --api http://192.168.18.135:8000
"""

import argparse
import json
import signal
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

ESTADOS = ["completo", "completo_con_pendientes", "compensado", "fallido", "error_http"]


class Marcador:
    """Lleva la cuenta de resultados y latencias; lo comparten todos los trabajadores."""

    def __init__(self):
        self.candado = threading.Lock()
        self.estados = Counter()
        self.etapas_fallidas = Counter()
        self.latencias = []
        self.inicio = time.perf_counter()

    def anotar(self, estado, segundos, etapas_fallidas=()):
        with self.candado:
            self.estados[estado] += 1
            self.latencias.append(segundos)
            for etapa in etapas_fallidas:
                self.etapas_fallidas[etapa] += 1

    def total(self):
        return sum(self.estados.values())


def una_atencion(api, marcador, tiempo_limite):
    """Pide a la API un proceso de atención completo y anota cómo terminó."""
    peticion = urllib.request.Request(f"{api}/procesos/atencion", method="POST")
    inicio = time.perf_counter()
    try:
        with urllib.request.urlopen(peticion, timeout=tiempo_limite) as respuesta:
            cuerpo = json.load(respuesta)
        fallidas = [e["etapa"] for e in cuerpo["etapas"] if not e["ok"]]
        marcador.anotar(cuerpo["estado"], time.perf_counter() - inicio, fallidas)
    except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
        # 503 de la API, API apagada o tiempo agotado: cuenta como error y el simulador sigue
        marcador.anotar("error_http", time.perf_counter() - inicio)


def linea_de_avance(marcador):
    transcurrido = time.perf_counter() - marcador.inicio
    with marcador.candado:
        e = dict(marcador.estados)
    total = sum(e.values())
    return (f"[{transcurrido:6.1f} s] {total:>6} atenciones · {total / transcurrido:6.1f}/s · "
            f"completas {e.get('completo', 0)} · pendientes {e.get('completo_con_pendientes', 0)} · "
            f"compensadas {e.get('compensado', 0)} · fallidas {e.get('fallido', 0)} · "
            f"error API {e.get('error_http', 0)}")


def resumen(marcador):
    transcurrido = time.perf_counter() - marcador.inicio
    total = marcador.total()
    print("\n================ RESUMEN ================")
    print(f"Atenciones:         {total:,}")
    print(f"Tiempo:             {transcurrido:.1f} s")
    print(f"Rendimiento:        {total / transcurrido:.1f} atenciones/s  "
          f"(~{6 * total / transcurrido:.0f} etapas/s)")
    print("Resultados:")
    for estado in ESTADOS:
        n = marcador.estados.get(estado, 0)
        if n:
            print(f"  {estado:<25} {n:>7,}  ({100 * n / total:5.1f} %)")
    if marcador.etapas_fallidas:
        print("Etapas que fallaron:")
        for etapa, n in sorted(marcador.etapas_fallidas.items()):
            print(f"  {etapa:<25} {n:>7,}")
    if len(marcador.latencias) >= 2:
        lat = sorted(marcador.latencias)
        pct = statistics.quantiles(lat, n=100)
        print(f"Latencia por atención (las 6 etapas):")
        print(f"  promedio {1000 * statistics.mean(lat):.0f} ms · p50 {1000 * pct[49]:.0f} ms · "
              f"p95 {1000 * pct[94]:.0f} ms · p99 {1000 * pct[98]:.0f} ms · máx {1000 * lat[-1]:.0f} ms")


def main():
    parser = argparse.ArgumentParser(description="Simulador de transacciones del hospital distribuido")
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--total", type=int, default=100, help="atenciones a ejecutar (10, 100, 1000, 10000...)")
    grupo.add_argument("--continuo", action="store_true", help="no se detiene hasta Ctrl+C")
    parser.add_argument("--trabajadores", type=int, default=10, help="atenciones en paralelo (por omisión 10)")
    parser.add_argument("--api", default="http://localhost:8000", help="dirección de la API")
    parser.add_argument("--tiempo-limite", type=float, default=30, help="segundos máximos por atención")
    args = parser.parse_args()

    api = args.api.rstrip("/")
    try:
        with urllib.request.urlopen(f"{api}/salud", timeout=5) as r:
            salud = json.load(r)
        caidos = [s for s, arriba in salud["servicios"].items() if not arriba]
        print(f"API en {api} · servicios caídos: {', '.join(caidos) if caidos else 'ninguno'}")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise SystemExit(f"No se pudo contactar la API en {api}: {e}")

    modo = "continuo (Ctrl+C para terminar)" if args.continuo else f"{args.total:,} atenciones"
    print(f"Simulando {modo} con {args.trabajadores} trabajadores...\n")

    marcador = Marcador()
    detener = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: detener.set())

    def reportar():
        while not detener.wait(5):
            print(linea_de_avance(marcador), flush=True)

    threading.Thread(target=reportar, daemon=True).start()

    def trabajador(cuantas):
        hechas = 0
        while not detener.is_set() and (cuantas is None or hechas < cuantas):
            una_atencion(api, marcador, args.tiempo_limite)
            hechas += 1

    # Se reparte el total entre los trabajadores; en modo continuo cada uno trabaja sin límite
    if args.continuo:
        cuotas = [None] * args.trabajadores
    else:
        base, resto = divmod(args.total, args.trabajadores)
        cuotas = [base + (1 if i < resto else 0) for i in range(args.trabajadores)]

    with ThreadPoolExecutor(max_workers=args.trabajadores) as grupo_trabajo:
        futuros = [grupo_trabajo.submit(trabajador, cuota) for cuota in cuotas]
        # Ctrl+C solo activa la señal `detener`: cada trabajador termina la atención en curso y sale
        while not all(f.done() for f in futuros):
            time.sleep(0.2)
    detener.set()
    print(linea_de_avance(marcador))
    resumen(marcador)


if __name__ == "__main__":
    main()
