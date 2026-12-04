# Migración a las tres laptops

Todo el sistema se construyó y probó primero en PC1 (el Mac), levantando los tres composes en
la misma máquina. Esta guía lo reparte en las tres laptops reales.

| | PC1 — Mac (Ramiro) | PC2 — Windows (Juan) | PC3 — Windows (Sara) |
| --- | --- | --- | --- |
| Compose | `infra/pc1/docker-compose.yml` | `infra/pc2/docker-compose.yml` | `infra/pc3/docker-compose.yml` |
| Bases | MySQL primario, cfg1, shard1-a, shard2-a, mongos1 | PostgreSQL primario, cfg2, shard1-b, shard2-b, mongos2 | MySQL réplica, PostgreSQL standby, cfg3, shard1-c, shard2-c, mongos3 |
| Además | API, simulador, Prometheus, Grafana, exporters de MySQL y Mongo, `node_exporter` | exporter de PostgreSQL, `windows_exporter` | exporters de las copias, `windows_exporter` |

---

## Parte A — En casa, antes de ir (PC2 y PC3)

Hay que hacerla **antes** porque descarga varios GB: la red de la universidad puede ser lenta o
bloquear Docker Hub.

### A1. Requisitos

1. **Virtualización activada en el BIOS.** En el Administrador de tareas → Rendimiento → CPU
   debe decir *Virtualización: Habilitado*.
2. **Docker Desktop** para Windows con el motor **WSL 2**: https://www.docker.com/products/docker-desktop/
   Después de instalarlo, abrirlo una vez y esperar a que diga *Engine running*.
3. **Git** para Windows: https://git-scm.com/download/win

### A2. Clonar el repositorio

En PowerShell:

```powershell
cd $HOME\Desktop
git clone https://github.com/LuisRamiroVazquezLopez/HospitalDistribuido.git
cd HospitalDistribuido
```

El archivo `.gitattributes` obliga a que los scripts y configuraciones queden con finales de
línea de Linux (LF). Si alguien clonó el repositorio antes de que existiera, hay que correr
`git add --renormalize .`, o simplemente borrar la carpeta y clonar de nuevo.

### A3. Descargar las imágenes

```powershell
docker compose -f infra/pc2/docker-compose.yml pull     # Juan
docker compose -f infra/pc3/docker-compose.yml pull     # Sara
```

### A4. Instalar `windows_exporter` (CPU, RAM y disco de la laptop)

Va **nativo**, fuera de Docker: dentro de Docker mediría la máquina virtual y no la laptop.

1. Descargar el `.msi` **amd64** de la versión más reciente:
   https://github.com/prometheus-community/windows_exporter/releases
2. Instalar desde PowerShell **como administrador**, en la carpeta de descargas:

   ```powershell
   msiexec /i windows_exporter-<versión>-amd64.msi ENABLED_COLLECTORS="cpu,memory,logical_disk,os,net,system" ADD_FIREWALL_EXCEPTION=yes
   ```

3. Comprobar: abrir http://localhost:9182/metrics en el navegador. Debe mostrar texto con
   líneas que empiezan con `windows_`.

Queda como servicio de Windows y arranca solo con la laptop.

### A5. Abrir los puertos en el firewall de Windows

PowerShell **como administrador**:

```powershell
# Juan (PC2)
New-NetFirewallRule -DisplayName "HospitalDistribuido" -Direction Inbound -Protocol TCP -Action Allow -Profile Any `
  -LocalPort 27102,27202,27302,27018,5433,9187,9182

# Sara (PC3)
New-NetFirewallRule -DisplayName "HospitalDistribuido" -Direction Inbound -Protocol TCP -Action Allow -Profile Any `
  -LocalPort 27103,27203,27303,27019,3308,5434,9105,9188,9182
```

Si Windows pregunta si Docker Desktop puede comunicarse en redes públicas y privadas, responder
que **sí** en las dos.

---

## Parte B — El día de la prueba, en la universidad

### B1. Red

1. Conectar las tres laptops **a la misma red**.
2. Anotar la IP de cada una:
   - Mac: `ipconfig getifaddr en0`
   - Windows: `ipconfig` → *Dirección IPv4* del adaptador Wi-Fi
3. Probar que se ven entre sí, desde cada laptop hacia las otras dos: `ping <IP>`.

> **Si el ping no pasa**, la red tiene aislamiento de clientes (riesgo R-04). Plan B: el
> **hotspot de un celular** con las tres laptops conectadas a él, y volver al paso 2.

### B2. Archivos secretos (Ramiro los pasa por mensaje privado, nunca por el repositorio)

1. Ramiro actualiza `PC1_IP`, `PC2_IP` y `PC3_IP` en su `infra/pc1/.env` con las IPs del paso B1.
2. Envía ese **mismo archivo** a Juan y a Sara. Cada uno lo guarda como `infra/pc2/.env` (Juan)
   o `infra/pc3/.env` (Sara). Es un solo archivo para las tres: las contraseñas **deben ser
   idénticas** en las tres laptops.
3. Envía también `infra/mongo/keyfile`, que cada uno guarda en `infra/mongo/keyfile`. Es la llave
   con la que se reconocen los 12 procesos de MongoDB.

### B3. Limpiar el Mac (solo PC1, solo la primera vez)

El Mac tiene los datos de prueba de cuando se simulaban las tres máquinas. Hay que bajar los tres
composes **con sus volúmenes**, porque el cluster de Mongo guardó las IPs viejas:

```bash
cp infra/pc1/.env infra/pc1/mac.env      # respaldo para volver al modo de una sola máquina
docker compose -f infra/pc1/docker-compose.yml down -v
docker compose -f infra/pc2/docker-compose.yml down -v
docker compose -f infra/pc3/docker-compose.yml down -v
```

### B4. Levantar cada laptop

Cada quien, **solo su compose**:

```bash
docker compose -f infra/pc1/docker-compose.yml up -d     # Ramiro
docker compose -f infra/pc2/docker-compose.yml up -d     # Juan
docker compose -f infra/pc3/docker-compose.yml up -d     # Sara
```

El standby de PostgreSQL (PC3) espera solo a que el primario (PC2) esté listo y se clona por
sí mismo. En su log (`docker logs -f postgres-standby`) aparece el progreso y después
`started streaming WAL from primary`.

### B5. Comprobar la red de puerto a puerto (PC1)

```bash
./scripts/verificar_puertos.sh
```

Debe terminar en `Todos los puertos responden`. Un puerto CERRADO es el firewall de esa laptop
(paso A5), un contenedor que no levantó (`docker ps` en esa laptop) o una IP mal escrita en el `.env`.

### B6. Inicializar todo (PC1, en este orden)

```bash
./scripts/mongo/iniciar_cluster.sh                 # replica sets, shards, usuarios admin y app_hospital
./scripts/mysql/iniciar_replicacion.sh             # conecta la réplica de PC3 al primario de PC1
./scripts/monitoreo/crear_usuarios_exporters.sh    # usuario exporter en los tres motores
source .venv/bin/activate
python datos/generar_datos.py                      # carga los 50,000+ registros de cada motor
```

### B7. Arrancar la aplicación (PC1)

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000             # terminal 1
python3 simulador/simulador.py --continuo                   # terminal 2
```

- API: `http://<PC1_IP>:8000/docs`; `/salud` debe dar los 7 servicios en `true`.
- Grafana: `http://<PC1_IP>:3000` (usuario `admin`).
- Prometheus: `http://<PC1_IP>:9090/targets`: todo `UP`, incluidas las dos laptops Windows.

### B8. Comprobar la replicación entre laptops

```bash
# En PC3 (Sara): la réplica de MySQL y el standby de PostgreSQL tienen los datos
docker exec -it mysql-replica mysql -uroot -p hospital -e "SELECT COUNT(*) FROM cita;"
docker exec postgres-standby psql -U postgres -d hospital -c "SELECT COUNT(*) FROM movimiento_inventario;"

# En PC2 (Juan): el primario de PostgreSQL ve al standby de PC3, ahora con la IP real de PC3
docker exec postgres-primario psql -U postgres -c "SELECT client_addr, state FROM pg_stat_replication;"
```

---

## Volver al modo de una sola máquina (plan C: si la red no funciona)

Todo vuelve a correr en el Mac, como se desarrolló:

```bash
docker compose -f infra/pc1/docker-compose.yml down -v
cp infra/pc1/mac.env infra/pc1/.env
cp infra/pc1/.env infra/pc2/.env && cp infra/pc1/.env infra/pc3/.env
docker compose -f infra/pc1/docker-compose.yml up -d
docker compose -f infra/pc2/docker-compose.yml up -d
docker compose -f infra/pc3/docker-compose.yml up -d
```

Y después el paso B6 completo.
