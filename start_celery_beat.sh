#!/bin/bash

set -e

source ./require_environment.sh

./wait_for_it.sh ${API_HOST}:${API_PORT} -t 0 # Wait for API to run any DB migrations before running scheduled tasks

celery -A core beat -l info -S django
