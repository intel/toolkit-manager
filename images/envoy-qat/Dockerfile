# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
#
# Envoy (contrib build) + Intel qatmgr, for the gateway's QAT TLS offload (gateway_qat_enabled).
# The contrib Envoy carries the QAT private key provider and a built-in copy of Intel qatlib;
# that qatlib needs a qatmgr of the same version (Envoy 1.40.2 bundles qatlib 26.02, which
# refuses qatmgr 24.02). qatmgr runs inside the gateway container, so it hands out exactly the
# QAT VFs the Intel QAT device plugin gave this container: no hostPath, no privileged pod.
#
# Build and push to a registry your cluster pulls from, then set gateway_qat_image:
#   docker build -t <registry>/envoy-qat:1.40.2-qatlib26.02.0 images/envoy-qat
#   docker push <registry>/envoy-qat:1.40.2-qatlib26.02.0
ARG ENVOY_IMAGE=docker.io/envoyproxy/envoy:contrib-v1.40.2
ARG QATLIB_VERSION=26.02.0
# Commit of the QATLIB_VERSION tag in https://github.com/intel/qatlib; change both together.
ARG QATLIB_COMMIT=9e22a2a83336a5210d8aa4df7f054815c15bead1

FROM ${ENVOY_IMAGE} AS builder
ARG QATLIB_VERSION
ARG QATLIB_COMMIT
ARG http_proxy
ARG https_proxy
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git build-essential autoconf \
      autoconf-archive automake libtool pkg-config nasm libssl-dev zlib1g-dev libnuma-dev \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 -b "${QATLIB_VERSION}" https://github.com/intel/qatlib.git /src \
    && test "$(git -C /src rev-parse HEAD)" = "${QATLIB_COMMIT}"
WORKDIR /src
RUN ./autogen.sh && ./configure --prefix=/opt/qat --enable-systemd=no && make -j"$(nproc)" qatmgr
RUN mkdir -p /out/licenses \
    && cp .libs/qatmgr /out/qatmgr 2>/dev/null || cp qatmgr /out/qatmgr; \
    cp -L /usr/lib/x86_64-linux-gnu/libnuma.so.1 /out/ \
    && cp LICENSE /out/licenses/qatlib-LICENSE \
    && /out/qatmgr --version

FROM ${ENVOY_IMAGE}
COPY --from=builder /out/qatmgr /usr/local/bin/qatmgr
COPY --from=builder /out/libnuma.so.1 /usr/lib/x86_64-linux-gnu/libnuma.so.1
COPY --from=builder /out/licenses/ /usr/share/doc/envoy-qat/
COPY NOTICE /usr/share/doc/envoy-qat/NOTICE
COPY qat-entry.sh /usr/local/bin/qat-entry
RUN chmod 0755 /usr/local/bin/qat-entry
LABEL org.opencontainers.image.title="envoy-qat" \
      org.opencontainers.image.description="Envoy contrib with Intel qatmgr for QAT TLS offload in Toolkit Manager. See /usr/share/doc/envoy-qat/NOTICE." \
      org.opencontainers.image.licenses="Apache-2.0 AND BSD-3-Clause"
