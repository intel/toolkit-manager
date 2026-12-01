#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (C) 2024-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import allure
import kr8s

from k8s_helper import assert_deployment_ready, get_one

NAMESPACE = "cert-manager"


@allure.testcase("DSPTV-T398")
def test_cert_manager_installed():
    deploys = list(kr8s.get("deployments", namespace=NAMESPACE,
                            label_selector={"app.kubernetes.io/name": "cert-manager"}))
    assert len(deploys) > 0, "cert-manager not installed"


@allure.testcase("DSPTV-T399")
def test_cert_manager_webhook_ready():
    assert_deployment_ready(NAMESPACE, "cert-manager-webhook")


def test_cert_manager_out_of_mesh():
    labels = get_one("namespaces", NAMESPACE).labels
    assert "istio.io/dataplane-mode" not in labels, (
        "cert-manager is in the mesh: it renews istiod's certificate, so the mesh "
        "cannot recover after an outage longer than that certificate's 1 h")
