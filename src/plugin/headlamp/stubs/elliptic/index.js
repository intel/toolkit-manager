// Copyright (C) 2026 Intel Corporation
// SPDX-License-Identifier: Apache-2.0

// Replaces elliptic (CVE-2025-14505, no upstream fix); fail loudly if anything ever uses it.
module.exports = new Proxy(
  {},
  {
    get(_target, prop) {
      throw new Error(`elliptic is stubbed out (CVE-2025-14505); accessed "${String(prop)}"`);
    },
  }
);
