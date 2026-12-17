FROM python:3.14.11-alpine3.25@sha256:f7fe79c2ed17558835aaeeaa1a5236a14834ce5341bd1ef89d93646b9feaa7b3 AS base
# pip is not needed at runtime and scanners flag its vendored packages. The
# builder's venv still gets pip through ensurepip. -B keeps the uninstall from
# writing .pyc files of the standard library into the image.
RUN apk add --no-cache \
        libcrypto3=3.5.10-r0 \
        libssl3=3.5.10-r0 && \
    python -B -m pip uninstall -y pip

FROM base AS builder
WORKDIR /app
# Use the pip bundled with Python (ensurepip). Its version is fixed by the base
# image digest and moves along with every base image bump.
RUN python -m venv .venv
COPY        pyproject.toml /app/
COPY        src/ /app/src/
# A C toolchain is enough for dependencies without a wheel for the target
# platform (e.g. PyYAML); no Rust/C++ dependency is left since kubernetes 35.
RUN apk add --no-cache \
        gcc=15.2.0-r9 \
        musl-dev=1.2.6-r7 && \
    .venv/bin/pip install --no-cache-dir . && \
    .venv/bin/python -m pip uninstall -y pip && \
    find /app/.venv \( -type d -a -name test -o -name tests \) -o \( -type f -a -name '*.pyc' -o -name '*.pyo' \) -exec rm -rf '{}' \+


FROM base
LABEL org.opencontainers.image.title=k8s-sidecar
LABEL org.opencontainers.image.source=https://github.com/kiwigrid/k8s-sidecar
LABEL org.opencontainers.image.description="K8s sidecar image to collect configmaps and secrets as files"
LABEL org.opencontainers.image.licenses=MIT
ENV         PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=builder /app/.venv ./.venv
ENV PATH="/app/.venv/bin:$PATH"
# Use the nobody user's numeric UID/GID to satisfy MustRunAsNonRoot PodSecurityPolicies
# https://kubernetes.io/docs/concepts/policy/pod-security-policy/#users-and-groups
USER        65534:65534
ENTRYPOINT  [ "python", "-u", "-m", "sidecar" ]
