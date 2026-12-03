"""Métricas de la aplicación para Prometheus: latencia y resultado de cada etapa, procesos por segundo
y disponibilidad de cada servicio."""

import time
from contextlib import contextmanager

from prometheus_client import Counter, Gauge, Histogram

ETAPA_SEGUNDOS = Histogram("hospital_etapa_segundos", "Duración de cada etapa del proceso",
                           ["etapa", "motor"], buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
ETAPAS = Counter("hospital_etapas_total", "Etapas ejecutadas, por resultado", ["etapa", "motor", "resultado"])
PROCESOS = Counter("hospital_procesos_total", "Procesos de atención completos, por resultado", ["resultado"])
SERVICIO_ARRIBA = Gauge("hospital_servicio_arriba", "1 si el servicio responde, 0 si no", ["servicio"])


@contextmanager
def medir(etapa, motor):
    """Mide cuánto tarda un bloque y cuenta si terminó bien o con error."""
    inicio = time.perf_counter()
    try:
        yield
    except Exception:
        ETAPAS.labels(etapa, motor, "error").inc()
        raise
    else:
        ETAPAS.labels(etapa, motor, "ok").inc()
    finally:
        ETAPA_SEGUNDOS.labels(etapa, motor).observe(time.perf_counter() - inicio)
