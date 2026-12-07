#!/bin/bash
# 起夹具服务 → 在工具包目录执行命令 → 停服务。全部在同一条命令里完成。
# 用法：app/scripts/parity_withsrv.sh "python3 parity_check.py check --target app --app-url http://127.0.0.1:5080/ --views home"
# 退出码：命令自身的退出码；夹具服务没起来时为 3（并打印服务日志末尾）。
HERE="$(cd "$(dirname "${0}")" && pwd)"; REPO="$(cd "${HERE}/../.." && pwd)"
PORT="${PARITY_PORT:-5080}"; LOG="${PARITY_LOG:-/tmp/fx-${PORT}.log}"
up() { python3 -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:${PORT}/', timeout=1)" 2>/dev/null; }
if up; then echo "端口 ${PORT} 已被占用，先停掉旧的夹具服务" >&2; exit 3; fi
cd "${REPO}/app"
python3 -c "import imagehash" 2>/dev/null || export PYTHONPATH="${REPO}/handoff/sandbox-shims${PYTHONPATH:+:${PYTHONPATH}}"  # 无网络沙箱兜底
python3 -u scripts/parity_fixture_server.py --port "${PORT}" > "${LOG}" 2>&1 &
pid=$!
ok=0
for i in $(seq 1 120); do
  if ! kill -0 ${pid} 2>/dev/null; then break; fi
  if up; then ok=1; break; fi
  sleep 0.5
done
if [ ${ok} -ne 1 ]; then
  echo "夹具服务未能启动（日志 ${LOG}）：" >&2; tail -20 "${LOG}" >&2
  kill ${pid} 2>/dev/null; wait ${pid} 2>/dev/null; exit 3
fi
cd "${REPO}/lumesift-parity-kit"
bash -c "${1}"; rc=$?
kill ${pid} 2>/dev/null; wait ${pid} 2>/dev/null
for i in $(seq 1 20); do up || break; sleep 0.25; done  # 等端口释放，避免下一次启动撞端口
exit ${rc}
