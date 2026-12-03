#!/usr/bin/env bash
# Crea el usuario "exporter" (solo lectura de métricas) en los tres motores.
# Se corre en PC1, con todo levantado. Se puede correr varias veces: no duplica nada.
#
#   MySQL       en el primario (PC1); llega a la réplica por replicación
#   PostgreSQL  en el primario (PC2), por red; llega al standby por replicación
#   MongoDB     a nivel cluster (por mongos, para rs-config) y uno local en cada shard
set -euo pipefail

cd "$(dirname "$0")/../.."
set -a
source infra/pc1/.env      # PC*_IP, MYSQL_ROOT_PASSWORD, POSTGRES_PASSWORD, MONGO_ADMIN_PASSWORD, EXPORTER_PASSWORD
set +a

echo "== 1/4 MySQL (primario PC1)"
MYSQL_PWD="$MYSQL_ROOT_PASSWORD" docker exec -i -e MYSQL_PWD mysql-primario mysql -uroot <<SQL
CREATE USER IF NOT EXISTS 'exporter'@'%' IDENTIFIED BY '${EXPORTER_PASSWORD}' WITH MAX_USER_CONNECTIONS 3;
GRANT PROCESS, REPLICATION CLIENT, SELECT ON *.* TO 'exporter'@'%';
SQL

echo "== 2/4 PostgreSQL (primario PC2)"
# Se usa el psql de la imagen de PostgreSQL, conectándose por red al primario
docker run --rm -i -e PGPASSWORD="$POSTGRES_PASSWORD" postgres:18.7 \
  psql -v ON_ERROR_STOP=1 -h "$PC2_IP" -p 5433 -U postgres -d hospital -v pass="$EXPORTER_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE exporter LOGIN PASSWORD %L', :'pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'exporter') \gexec
GRANT pg_monitor TO exporter;
SQL

echo "== 3/4 MongoDB, usuario del cluster (lo usa el exporter de rs-config)"
docker exec -e MONGO_ADMIN_PASSWORD -e EXPORTER_PASSWORD mongos1 mongosh --port 27017 --quiet --eval '
const a = db.getSiblingDB("admin");
a.auth("admin", process.env.MONGO_ADMIN_PASSWORD);
if (!a.getUser("exporter")) {
  a.createUser({ user: "exporter", pwd: process.env.EXPORTER_PASSWORD,
                 roles: [ { role: "clusterMonitor", db: "admin" }, { role: "read", db: "local" } ] });
}
print("  listo");'

# Los usuarios creados por mongos viven en los config servers. Un exporter que se conecta
# DIRECTO a un shard no los ve: cada shard necesita sus propios usuarios ("shard-local").
# El primero se crea con la localhost exception, conectándose desde dentro del contenedor
# que es PRIMARY de ese shard. Después ya se entra con el admin local.
echo "== 4/4 MongoDB, usuarios locales de cada shard"
for rs in 1 2; do
  hecho=no
  for miembro in a b c; do
    contenedor="shard${rs}-${miembro}"
    docker ps --format '{{.Names}}' | grep -qx "$contenedor" || continue      # no corre en esta PC
    puerto=$(docker port "$contenedor" | head -1 | sed 's/.*://')
    primario=$(docker exec "$contenedor" mongosh --port "$puerto" --quiet --eval 'db.hello().isWritablePrimary')
    [ "$primario" = "true" ] || continue
    echo "  rs-shard${rs}: PRIMARY es ${contenedor}"
    docker exec -e MONGO_ADMIN_PASSWORD -e EXPORTER_PASSWORD "$contenedor" mongosh --port "$puerto" --quiet --eval '
      const a = db.getSiblingDB("admin");
      let dentro = false;
      try { dentro = a.auth("admin", process.env.MONGO_ADMIN_PASSWORD).ok === 1; } catch (e) {}
      if (!dentro) {      // shard sin usuarios todavía: localhost exception
        a.createUser({ user: "admin", pwd: process.env.MONGO_ADMIN_PASSWORD, roles: [ "root" ] });
        a.auth("admin", process.env.MONGO_ADMIN_PASSWORD);
      }
      if (!a.getUser("exporter")) {
        a.createUser({ user: "exporter", pwd: process.env.EXPORTER_PASSWORD,
                       roles: [ { role: "clusterMonitor", db: "admin" }, { role: "read", db: "local" } ] });
      }
      print("  listo");'
    hecho=si
    break
  done
  if [ "$hecho" = no ]; then
    echo "  rs-shard${rs}: su PRIMARY no está en esta PC. Corre este script en la PC donde esté."
  fi
done

echo "== Usuarios de los exporters listos"
