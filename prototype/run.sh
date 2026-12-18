#!/bin/sh
# Запуск сервера прототипа (Git Bash / Linux / macOS). Windows PowerShell: см. README.
cd "$(dirname "$0")"
PY=../.venv/Scripts/python; [ -x "$PY" ] || PY=../.venv/bin/python; [ -x "$PY" ] || PY=python
exec $PY -m uvicorn kot.web:app --port ${PORT:-8800}
