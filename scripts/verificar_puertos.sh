#!/usr/bin/env bash
# Revisa desde PC1 que se alcancen todos los puertos de las tres laptops.
# Se corre en PC1 cuando los tres composes ya están arriba. Un puerto CERRADO casi siempre es
# el firewall de esa PC, el contenedor apagado o una IP mal escrita en el .env.
set -uo pipefail

cd "$(dirname "$0")/.."
set -a
source infra/pc1/.env
set +a

revisar() {   # revisar <PC> <IP> <puerto> <servicio>
  if nc -z -G 2 "$2" "$3" >/dev/null 2>&1; then
    printf "  %-4s %-15s %-6s abierto   %s\n" "$1" "$2" "$3" "$4"
  else
    printf "  %-4s %-15s %-6s CERRADO   %s\n" "$1" "$2" "$3" "$4"
    fallas=$((fallas + 1))
  fi
}

fallas=0
echo "== PC1 ($PC1_IP)"
for p in "27101 cfg1" "27201 shard1-a" "27301 shard2-a" "27017 mongos1" "3307 mysql-primario" \
         "9104 mysql-exporter" "9216 mongo-exporter-config" "9217 mongo-exporter-shard1" \
         "9218 mongo-exporter-shard2" "9090 prometheus" "3000 grafana" "9100 node_exporter"; do
  revisar PC1 "$PC1_IP" ${p%% *} "${p#* }"
done

echo "== PC2 ($PC2_IP)"
for p in "27102 cfg2" "27202 shard1-b" "27302 shard2-b" "27018 mongos2" "5433 postgres-primario" \
         "9187 postgres-exporter" "9182 windows_exporter"; do
  revisar PC2 "$PC2_IP" ${p%% *} "${p#* }"
done

echo "== PC3 ($PC3_IP)"
for p in "27103 cfg3" "27203 shard1-c" "27303 shard2-c" "27019 mongos3" "3308 mysql-replica" \
         "5434 postgres-standby" "9105 mysql-exporter-replica" "9188 postgres-exporter-standby" \
         "9182 windows_exporter"; do
  revisar PC3 "$PC3_IP" ${p%% *} "${p#* }"
done

echo
if [ "$fallas" -eq 0 ]; then
  echo "Todos los puertos responden."
else
  echo "$fallas puerto(s) cerrados. Revisa el firewall de esa PC y que su compose esté arriba."
  exit 1
fi
