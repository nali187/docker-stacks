#!/bin/sh
echo "[BOOT] Installing python deps..."
pip install --no-cache-dir pymodbus==3.5.2 simple-pid
echo "[BOOT] Starting regler_pid.py..."
python -u regler_pid.py
