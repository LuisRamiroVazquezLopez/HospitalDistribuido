#!/usr/bin/env bash
# Conecta la réplica de MySQL (PC3) con el primario (PC1) usando GTID y SSL.
# Se corre solo en PC1, cuando mysql-primario (PC1) y mysql-replica (PC3) ya están arriba.
# Se puede correr varias veces: no rompe nada si ya estaba configurada.

set -euo pipefail

cd "$(dirname "$0")/../.."

set -a
source infra/pc1/.env        # PC1_IP, PC3_IP, MYSQL_ROOT_PASSWORD, MYSQL_REPL_USER, MYSQL_REPL_PASSWORD
set +a

export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"   # el cliente mysql lee la contraseña de aquí

# Todo se ejecuta con el cliente mysql que trae el contenedor del primario.
# Para la réplica se conecta por red a PC3, así el script corre completo desde PC1.
sql_primario() { docker exec -i -e MYSQL_PWD mysql-primario mysql -uroot -h127.0.0.1 -P3306 "$@"; }
sql_replica()  { docker exec -i -e MYSQL_PWD mysql-primario mysql -uroot -h"$PC3_IP" -P3308 "$@"; }

# Espera a que un servidor acepte conexiones por TCP (no solo por socket).
esperar() {
  echo "  esperando a $1..."
  until "$2" -e "SELECT 1" >/dev/null 2>&1; do
    sleep 2
  done
}

echo "== 1/4 esperando a los servidores"
esperar "mysql-primario" sql_primario
esperar "mysql-replica"  sql_replica

echo "== 2/4 usuario de replicación en el primario"
sql_primario <<SQL
CREATE USER IF NOT EXISTS '${MYSQL_REPL_USER}'@'%' IDENTIFIED BY '${MYSQL_REPL_PASSWORD}';
GRANT REPLICATION SLAVE ON *.* TO '${MYSQL_REPL_USER}'@'%';
SQL

echo "== 3/4 conectando la réplica al primario"
sql_replica <<SQL
STOP REPLICA;
CHANGE REPLICATION SOURCE TO
  SOURCE_HOST = '${PC1_IP}',
  SOURCE_PORT = 3307,
  SOURCE_USER = '${MYSQL_REPL_USER}',
  SOURCE_PASSWORD = '${MYSQL_REPL_PASSWORD}',
  SOURCE_AUTO_POSITION = 1,
  SOURCE_SSL = 1,
  SOURCE_CONNECT_RETRY = 10,
  SOURCE_RETRY_COUNT = 8640;
START REPLICA;
SET PERSIST super_read_only = ON;
SQL

echo "== 4/4 verificando"
for i in $(seq 1 15); do
  estado=$(sql_replica -e "SHOW REPLICA STATUS\G")
  if echo "$estado" | grep -q "Replica_IO_Running: Yes" &&
     echo "$estado" | grep -q "Replica_SQL_Running: Yes"; then
    echo "$estado" | grep -E "Replica_IO_Running:|Replica_SQL_Running:|Executed_Gtid_Set:"
    echo "Replicación de MySQL activa."
    exit 0
  fi
  sleep 2
done

echo "La réplica no arrancó. Errores:"
echo "$estado" | grep -E "Last_IO_Error:|Last_SQL_Error:"
exit 1