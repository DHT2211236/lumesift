#!/bin/zsh
cd "${0:A:h}"
exec "$PWD/.venv/bin/python" -u app.py --port 5073 --no-browser
