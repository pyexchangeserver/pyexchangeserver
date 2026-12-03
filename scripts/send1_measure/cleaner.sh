#!/bin/bash
# Delete the scratch databases of finished runs (keep the newest run's), until the matrix log says exit=.
out="$1"; log="$2"
for i in $(seq 1 720); do
  current=$(ls -td "$out"/*/ 2>/dev/null | head -1)
  for d in "$out"/*/; do
    [ "$d" = "$current" ] && continue
    rm -f "$d"send1.db "$d"send1.db-wal "$d"send1.db-shm
  done
  grep -q '^exit=' "$log" 2>/dev/null && break
  sleep 20
done
