#!/bin/bash

set -e

source ./require_environment.sh

./wait_for_it.sh ${REDIS_HOST}:${REDIS_PORT} -t 0

celery -A core flower --basic_auth=${FLOWER_USER}:${FLOWER_PASSWORD} --conf=flowerconfig.py
