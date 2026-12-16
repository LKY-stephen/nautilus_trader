FROM public.ecr.aws/docker/library/rust:1.100.1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS rust
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS base

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1

FROM base AS build
COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY --from=rust /usr/local/rustup /usr/local/rustup
ENV CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup PATH="/usr/local/cargo/bin:$PATH" \
    PYO3_PYTHON=/usr/local/bin/python CARGO_BUILD_JOBS=4 CARGO_PROFILE_RELEASE_STRIP=debuginfo
RUN apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config
COPY Cargo.toml Cargo.lock ./
COPY crates/ crates/
COPY gate_dashboard/native/Cargo.toml gate_dashboard/native/Cargo.lock gate_dashboard/native/
COPY gate_dashboard/native/src/ gate_dashboard/native/src/
# A cached target can be newer than a different checkout's sources. Rebuild
# local crates whenever the source layer changes, keeping registry dependencies.
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/app/gate_dashboard/native/target \
    find crates gate_dashboard/native/src -name '*.rs' -exec touch {} + \
    && cargo build --locked --release --manifest-path gate_dashboard/native/Cargo.toml --bin gate-desk \
    && cp gate_dashboard/native/target/release/gate-desk /app/gate-desk

FROM base AS runtime
COPY gate_dashboard/dependencies.txt /app/
RUN python -m pip install --no-cache-dir --only-binary=:all: -r dependencies.txt
COPY --from=build /app/gate-desk /app/gate_dashboard/native/target/release/
COPY python/nautilus_trader/ python/nautilus_trader/
COPY gate_dashboard/*.py /app/gate_dashboard/
COPY gate_dashboard/native/*.py /app/gate_dashboard/native/
COPY gate_dashboard/strategies/ /app/gate_dashboard/strategies/
COPY gate_dashboard/static/ /app/gate_dashboard/static/
COPY shared_data/*.py /app/shared_data/
USER 10001:10001
RUN python -m gate_dashboard --validate-strategies --strategy-root /app/gate_dashboard
ENTRYPOINT ["python", "-m", "gate_dashboard", "--strategy-root", "/strategy"]
