#!/bin/sh
set -eu

echo "LushiTube: Node $(node -v) · FFmpeg $(ffmpeg -version | head -n 1)"

if [ -f /opt/bgutil/server/build/main.js ]; then
  echo "LushiTube: iniciando proveedor PO Token local en 127.0.0.1:4416..."
  node /opt/bgutil/server/build/main.js --host 127.0.0.1 --port 4416 >/tmp/pot-provider.log 2>&1 &
  POT_PID=$!

  cleanup() { kill "$POT_PID" 2>/dev/null || true; }
  trap cleanup EXIT INT TERM

  POT_READY=0
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if node -e "const n=require('net').connect(4416,'127.0.0.1');n.on('connect',()=>process.exit(0));n.on('error',()=>process.exit(1));"; then
      echo "LushiTube: proveedor PO Token listo en http://127.0.0.1:4416."
      POT_READY=1
      break
    fi
    sleep 1
  done

  if [ "$POT_READY" -ne 1 ]; then
    echo "LushiTube: aviso — el proveedor PO Token tardó en responder; revisa /tmp/pot-provider.log"
    cat /tmp/pot-provider.log || true
  fi
fi

echo "LushiTube: iniciando Gunicorn en 0.0.0.0:${PORT:-10000}..."
exec gunicorn app:app \
  --bind "0.0.0.0:${PORT:-10000}" \
  --workers 1 \
  --threads 4 \
  --timeout 1800 \
  --keep-alive 5 \
  --access-logfile - \
  --error-logfile -
