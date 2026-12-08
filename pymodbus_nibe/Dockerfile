# Image fuer nibe-frequenz-regler: Abhaengigkeiten werden beim Bauen installiert,
# nicht bei jedem Containerstart (Start klappt damit auch ohne Internet).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN pip install pymodbus==3.5.2

WORKDIR /app
COPY regler_pid.py config.json ./

# python ist PID 1 und bekommt SIGTERM direkt (docker stop) -> Failsafe greift.
CMD ["python", "-u", "regler_pid.py"]
