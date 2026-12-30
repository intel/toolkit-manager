#!/bin/sh
# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
#
# Starts qatmgr for the QAT VFs this container was given, then runs the real command (Envoy).
# /run/qat must be writable (an emptyDir). Without a QAT VF, qatmgr is not started and Envoy
# falls back to CPU (the QAT key provider is configured with fallback: true).
# Envoy must never see a QAT VF without a qatmgr: its QAT library then crashes.
set -e
mkdir -p /run/qat
if ls /dev/vfio/[0-9]* >/dev/null 2>&1; then
  qatmgr --policy="${QATMGR_POLICY:-0}" &
  i=0; while [ ! -S /run/qat/qatmgr.sock ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
  if [ ! -S /run/qat/qatmgr.sock ]; then
    # Starting Envoy now would crash it inside its QAT library; stop with a clear reason instead.
    echo "qat-entry: QAT devices are present but qatmgr did not start (see its messages above)." >&2
    echo "qat-entry: turn gateway_qat_enabled off, or fix the QAT setup (install intel_qat), then restart." >&2
    exit 1
  fi
else
  echo "qat-entry: no QAT device in this container; Envoy will use CPU" >&2
fi
exec "$@"
