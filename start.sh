#!/usr/bin/env bash
node server.mjs &
if [ ! -f venv/bin/python ]; then
    python3 -m venv venv 2>/dev/null || true
fi
if [ -f venv/bin/python ]; then
    ./venv/bin/python -m pip install --upgrade pip wheel setuptools --quiet 2>/dev/null || true
    ./venv/bin/python -m pip install -r requirements.txt --no-build-isolation --quiet 2>/dev/null || true
    ./venv/bin/python -m pip install -e . --no-deps --quiet 2>/dev/null || true
    PYTHONPATH=src ./venv/bin/python -m discord_bot
else
    PYTHONPATH=src python3 -m discord_bot
fi
