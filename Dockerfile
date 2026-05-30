# syntax=docker/dockerfile:1.9
#
# Multi-stage build for the AI GitLab Pipeline Reviewer.
#
# Stage 1 (builder): python:3.12-slim — installs project + dependencies
#                    into an isolated /opt/venv. Has compilers + headers
#                    so wheels without a manylinux build (rare) still work.
# Stage 2 (runtime): Chainguard distroless Python 3.12 — no shell, no
#                    package manager, runs as non-root by default. Drop-in
#                    glibc/manylinux compatible target for the venv built
#                    in stage 1.
#
# Hardening (per design § Security Considerations / Requirement 12.4):
#   - Non-root UID (Chainguard `nonroot` = 65532)
#   - Read-only root filesystem compatible (only /tmp written at runtime)
#   - No build tools, no shell, no package manager in the final image
#   - Reproducible: pip install with hash checking once a lockfile exists
#
# Production should pin both base images by digest (FROM image@sha256:...)
# and have CI verify with `cosign verify` against the upstream signers.

ARG PYTHON_VERSION=3.12
ARG BUILDER_IMAGE=python:${PYTHON_VERSION}-slim-bookworm
ARG RUNTIME_IMAGE=cgr.dev/chainguard/python:latest

# ---------------------------------------------------------------------------
# Stage 1: builder
# ---------------------------------------------------------------------------
FROM ${BUILDER_IMAGE} AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore

# Build tools needed for any sdist-only dependency (most are manylinux wheels,
# but keep these so a transitive sdist does not break the build).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
        ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# Create the isolated virtualenv we will copy into the runtime image.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

# Copy only the metadata needed for dependency resolution first so layer
# caching survives source-only edits.
COPY pyproject.toml README.md ./
COPY src ./src

# Upgrade installer toolchain, then install the project and its runtime
# dependencies. Once a lockfile exists (uv.lock or requirements.txt with
# hashes), swap this for `pip install --require-hashes -r requirements.txt`.
RUN python -m pip install --upgrade pip wheel setuptools \
 && python -m pip install .

# ---------------------------------------------------------------------------
# Stage 2: distroless runtime
# ---------------------------------------------------------------------------
FROM ${RUNTIME_IMAGE} AS runtime

# Chainguard's `python:latest` provides /usr/bin/python3 (3.12.x) and runs as
# uid 65532 (`nonroot`) by default. There is no shell or package manager.

WORKDIR /app

# Copy the venv built in stage 1 plus our application source.
# The venv is glibc/manylinux compatible with Chainguard's wolfi base.
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /build/src /app/src

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH="/app/src" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

USER nonroot

EXPOSE 8000

# Liveness expects /healthz on the API process; the worker overrides the
# entrypoint via Kubernetes command/args.
HEALTHCHECK NONE

# Default to the API process. The worker is launched by overriding
# the entrypoint at deploy time, e.g. `arq app.main:WorkerSettings`.
ENTRYPOINT ["/opt/venv/bin/python", "-m", "uvicorn", \
            "app.main:asgi_app", \
            "--host", "0.0.0.0", \
            "--port", "8000"]
