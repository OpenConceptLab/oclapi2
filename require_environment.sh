#!/bin/bash
# Sourced by the container start scripts. Settings treat an unset ENVIRONMENT as development, with public secrets.

if [[ -z "${ENVIRONMENT// /}" ]]; then
  echo "ENVIRONMENT must be set: development, dev or ci locally, or the deployed environment's name (e.g. production)." >&2
  exit 1
fi
