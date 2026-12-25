# syntax=docker/dockerfile:1.20@sha256:26147acbda4f14c5add9946e2fd2ed543fc402884fd75146bd342a7f6271dc1d

# k3d publishes one binary per architecture; BuildKit downloads only the one it needs.
FROM scratch AS k3d-amd64
ADD --checksum=sha256:06d8f25bc3a971c4eb29e0ff08429b180402db0f4dec838c9eac427e296800a0 --chmod=755 \
    https://github.com/k3d-io/k3d/releases/download/v5.9.0/k3d-linux-amd64 /k3d

FROM scratch AS k3d-arm64
ADD --checksum=sha256:03cde5cf23e6e8e67de5a039ecf26e5b85aca82fba3e5d13dadf904cd218a250 --chmod=755 \
    https://github.com/k3d-io/k3d/releases/download/v5.9.0/k3d-linux-arm64 /k3d

FROM k3d-${TARGETARCH} AS k3d

FROM ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b AS uv

FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS base

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM base
# Not needed at run time, and pip bundles old libraries that scanners report.
RUN python -m pip uninstall --yes --root-user-action=ignore pip
COPY --from=k3d /k3d /usr/local/bin/k3d
COPY --from=build /app/.venv /app/.venv
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["/app/.venv/bin/py-cluster-autoscaler"]
