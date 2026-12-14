FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
COPY gate_dashboard/dependencies.txt /app/
RUN python -m pip install --no-cache-dir --only-binary=:all: -r dependencies.txt \
    && python -c "import nautilus_trader, numpy, uvicorn"
COPY gate_dashboard/*.py /app/gate_dashboard/
COPY gate_dashboard/static/ /app/gate_dashboard/static/
COPY shared_data/*.py /app/shared_data/
USER 10001:10001
ENTRYPOINT ["python", "-m", "gate_dashboard", "--strategy-root", "/strategy"]
