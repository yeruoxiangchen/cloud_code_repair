#!/bin/bash
# Keep Agent-issued unittest commands on the exact same repository environment
# and trusted telemetry entry point as independent benchmark verification.
if [[ ${1:-} == -m && ${2:-} == unittest ]]; then
    shift 2
    exec /opt/miniconda3/envs/testbed/bin/python -B /tools/swt_probe.py "$@"
fi
exec /opt/miniconda3/envs/testbed/bin/python "$@"
