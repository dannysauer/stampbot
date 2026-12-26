#!/usr/bin/env bash
# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0
#
# Per-test-case setup hook for the `servicemonitor` CI install case.
#
# The chart's ServiceMonitor is a monitoring.coreos.com/v1 custom resource, so
# `helm install` fails with "no matches for kind ServiceMonitor" unless that CRD
# exists in the cluster. We install only the ServiceMonitor CRD (not the full
# Prometheus operator): the stampbot pod does not depend on the operator to
# become Ready, and this case validates that the chart's ServiceMonitor applies
# cleanly against the real CRD schema — not that scraping works end to end.
set -euo pipefail

# A tag can move, so download by commit and check the content. To update, change
# all three values together.
PROMETHEUS_OPERATOR_VERSION="v0.86.0"
PROMETHEUS_OPERATOR_COMMIT="3e17d60e4821ed1da315788620dddb3ee50695e2"  # pragma: allowlist secret
CRD_SHA256="77b50f32874196e4dc3ab72951a501df3a78ea16a6a34084564ef0bf3f4f23d6"  # pragma: allowlist secret
CRD_URL="https://raw.githubusercontent.com/prometheus-operator/prometheus-operator/${PROMETHEUS_OPERATOR_COMMIT}/example/prometheus-operator-crd/monitoring.coreos.com_servicemonitors.yaml"

echo "Installing ServiceMonitor CRD from prometheus-operator ${PROMETHEUS_OPERATOR_VERSION}"
crd_file="$(mktemp)"
trap 'rm -f "${crd_file}"' EXIT
curl --fail --silent --show-error --location --retry 3 --output "${crd_file}" "${CRD_URL}"
echo "${CRD_SHA256}  ${crd_file}" | sha256sum --check --strict
kubectl apply --server-side -f "${crd_file}"

# Wait for the CRD to be established before helm install references it.
kubectl wait --for=condition=established --timeout=60s \
  crd/servicemonitors.monitoring.coreos.com
