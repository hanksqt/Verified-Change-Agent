#!/usr/bin/env bash
# Wait until every SR Linux node of a topology answers gNMI Capabilities over TLS verified with the
# lab CA, as vca-ro. The password goes through the environment, never argv. Usage: wait-gnmi.sh TOPO
set -euo pipefail

topo=$1
deadline=$((SECONDS + ${WAIT_SECONDS:-300}))
mapfile -t lines < <(uv run python -c '
import sys, yaml
t = yaml.safe_load(open(sys.argv[1]))
print(t["name"])
for name, node in t["topology"]["nodes"].items():
    if node["kind"] == "nokia_srlinux":
        print(name)
' "$topo")
lab=${lines[0]}
ca="$(dirname "$topo")/clab-$lab/.tls/ca/ca.pem"
export GNMIC_USERNAME=vca-ro
GNMIC_PASSWORD=$(<.secrets/srl_vca_ro)
export GNMIC_PASSWORD

for node in "${lines[@]:1}"; do
  until gnmic -a "clab-$lab-$node:57400" --tls-ca "$ca" --timeout 5s capabilities >/dev/null 2>&1; do
    if ((SECONDS >= deadline)); then
      echo "wait-gnmi: clab-$lab-$node did not answer gNMI Capabilities in time" >&2
      exit 1
    fi
    sleep 5
  done
  echo "wait-gnmi: clab-$lab-$node answers gNMI"
done
