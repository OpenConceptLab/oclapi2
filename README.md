# oclapi2

[![DPG Badge](https://img.shields.io/badge/Verified-DPG-3333AB?logo=data:image/svg%2bxml;base64,PHN2ZyB3aWR0aD0iMzEiIGhlaWdodD0iMzMiIHZpZXdCb3g9IjAgMCAzMSAzMyIgZmlsbD0ibm9uZSIgeG1sbnM9Imh0dHA6Ly93d3cudzMub3JnLzIwMDAvc3ZnIj4KPHBhdGggZD0iTTE0LjIwMDggMjEuMzY3OEwxMC4xNzM2IDE4LjAxMjRMMTEuNTIxOSAxNi40MDAzTDEzLjk5MjggMTguNDU5TDE5LjYyNjkgMTIuMjExMUwyMS4xOTA5IDEzLjYxNkwxNC4yMDA4IDIxLjM2NzhaTTI0LjYyNDEgOS4zNTEyN0wyNC44MDcxIDMuMDcyOTdMMTguODgxIDUuMTg2NjJMMTUuMzMxNCAtMi4zMzA4MmUtMDVMMTEuNzgyMSA1LjE4NjYyTDUuODU2MDEgMy4wNzI5N0w2LjAzOTA2IDkuMzUxMjdMMCAxMS4xMTc3TDMuODQ1MjEgMTYuMDg5NUwwIDIxLjA2MTJMNi4wMzkwNiAyMi44Mjc3TDUuODU2MDEgMjkuMTA2TDExLjc4MjEgMjYuOTkyM0wxNS4zMzE0IDMyLjE3OUwxOC44ODEgMjYuOTkyM0wyNC44MDcxIDI5LjEwNkwyNC42MjQxIDIyLjgyNzdMMzAuNjYzMSAyMS4wNjEyTDI2LjgxNzYgMTYuMDg5NUwzMC42NjMxIDExLjExNzdMMjQuNjI0MSA5LjM1MTI3WiIgZmlsbD0id2hpdGUiLz4KPC9zdmc+Cg==)](https://digitalpublicgoods.net/r/open-concept-lab)
The new and improved OCL terminology service v2


### Dev Setup
1. Once, put the [required secrets](#required-secrets) in `.env`
2. `sysctl -w vm.max_map_count=262144` #required by Elasticsearch
3. `docker compose up -d`
4. Go to http://localhost:8000/swagger/ to benefit.


### Dev Setup with KeyCloak (SSO)
1. Once, put the [required secrets](#required-secrets) in `.env`
2. `sysctl -w vm.max_map_count=262144` #required by Elasticsearch
3. `docker compose -f docker-compose.yml -f docker-compose.sso.yml up -d`
4. Go to http://localhost:8000/swagger/ to benefit.
5. Go to http://localhost:8080 for keyCloak.

### Dev Setup on Apple Silicon / arm64
The published `openconceptlab/oclapi2` Docker images are amd64-only. On arm64 hosts (Apple M-series Macs, arm64 Linux) they run under Rosetta/QEMU emulation, and under load — especially Celery's post-restart indexing — the emulated cores saturate hard enough to block the API for tens of seconds. Use the local-build override to compile from the local Dockerfile instead:
1. Once, put the [required secrets](#required-secrets) in `.env`
2. `sysctl -w vm.max_map_count=262144` #required by Elasticsearch (no-op on Docker Desktop / OrbStack)
3. `docker compose -f docker-compose.yml -f docker-compose.local.yml up -d`
4. Go to http://localhost:8000/swagger/ to benefit.

If you previously pulled the amd64 image and have it cached, force a one-time rebuild before step 3: `docker compose -f docker-compose.yml -f docker-compose.local.yml build api`.

### Configuration
#### Required secrets
Unless `ENVIRONMENT` is `development`, `dev` or `ci` (`docker-compose.yml` defaults it to `production`), the API refuses to start until these are set to unique values:
- `SECRET_KEY`: Django's secret key, e.g. `python -c "import secrets; print(secrets.token_urlsafe(50))"`.
- `API_SUPERUSER_PASSWORD`: the password of the `ocladmin` superuser.
- `API_SUPERUSER_TOKEN`: the API token of the `ocladmin` superuser, 22 to 40 characters, e.g. `python -c "import secrets; print(secrets.token_hex(20))"`.

`ocladmin`'s password and token are reset from these on every API start. In development they fall back to public defaults. To create them in `.env`:
```
cat >> .env <<EOF
SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(50))")
API_SUPERUSER_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(16))")
API_SUPERUSER_TOKEN=$(python3 -c "import secrets; print(secrets.token_hex(20))")
EOF
```
Keep `.env` out of version control (it is git-ignored). The API, Celery, beat and Flower start scripts refuse to run when `ENVIRONMENT` is unset, so set it on every container, and give them all the same `SECRET_KEY`. Outside those scripts (`manage.py`, tests) an unset `ENVIRONMENT` means development.

#### Authentication
OCL API supports authentication using 2 methods. One is Django Auth (integrated into API) and the other is SSO using external service supporting OpenID such as Keycloak, Active Directory, etc.

In order to setup SSO using OpenID one needs to provide the following environment variables:
```
OIDC_SERVER_URL=${OIDC_SERVER_URL-http://localhost:8080}
OIDC_SERVER_INTERNAL_URL=${OIDC_SERVER_INTERNAL_URL-http://host.docker.internal:8080} # only for dev env
OIDC_REALM=${OIDC_REALM-ocl}
```
API supports the OpenID implicit flow.

If `OIDC_SERVER_URL` and `OIDC_REALM` are not provided then the Django Auth is enabled by default.

#### Capacity limit on heavy calls
Semantic `$match` calls (kNN search and/or the in-request rerank) and `$rerank` calls are heavy: each holds an API worker for seconds. The capacity limit counts how many run at once in Redis lanes (cluster-wide, per API process host, semantic kNN, per plan tier and per user) and sends `X-OCL-Capacity-*` headers on those responses. It has three modes:
- `off`: nothing is counted.
- `shadow` (the default): calls are counted and logged, and none is refused.
- `enforce`: a call that finds a lane full gets a 429 with `Retry-After`, before any work or quota charge. With `enforce_for=aware` (the default) only clients that send `"capacity_aware": "true"` in `X-OCL-Event-Metadata` are refused; the rest stay in shadow mode.

The mode and all the numbers are runtime settings, changed by staff with `GET`/`PATCH`/`PUT /capacity/config/` or `python manage.py capacity show|set|reset|history|status`. Each change is kept in `/capacity/config/history/`, and every API process picks it up within `CAPACITY_CONFIG_CACHE_SECONDS` (10). `CAPACITY_LIMIT_MODE` sets the mode until staff first change it. If Redis can't be reached, calls go ahead uncounted.

FHIR's operations and searches have a limit of their own, by load alone and the same for every caller (`fhir` in the same settings; how it works is in `core/fhir/load.py`). It starts in `enforce`: `CAPACITY_FHIR_LIMIT_MODE` sets its mode until staff first change it, and `CAPACITY_LIMIT_MODE` doesn't.

### Run Checks
(use the `docker exec` command in a service started with `docker compose up -d`)
1. Pylint (pep8):
   
   `docker exec -it oclapi2-api-1 pylint -j2 core` 

    or

   `docker compose -f docker-compose.yml -f docker-compose.ci.yml run --rm api pylint -j0 core`
2. Coverage

   `docker exec -it oclapi2-api-1 bash coverage.sh`

   or

   `docker compose -f docker-compose.yml -f docker-compose.ci.yml run --rm api bash coverage.sh`
3. Tests

    `docker exec -it oclapi2-api-1  python manage.py test --keepdb -v3` 

    or

    `docker exec -it oclapi2-api-1  python manage.py test --keepdb -v3 -- core.sources.tests.tests.SourceTest` 

    or

    `docker compose -f docker-compose.yml -f docker-compose.ci.yml run --rm api python manage.py test --keepdb -v3`

### DB migrations
After modifying model you need to create migration files. Run:

`docker compose run --rm api python manage.py makemigrations`

Make sure to commit newly created migration files.

### Indexing in ES:
- `cd oclapi2/`
- `docker exec -it oclapi2-api-1 python manage.py search_index --populate -f --parallel` -- for populating all indexes
- `docker exec -it oclapi2-api-1  python manage.py search_index --rebuild -f --parallel --use-alias` -- for rebuild all indexes: builds new timestamped indexes, then swaps the aliases to them. Keep `--use-alias` once `concepts`/`mappings` are aliases: without it the rebuild deletes the indexes behind them.
You can also populate/re-index specific indexes, [read more](https://django-elasticsearch-dsl.readthedocs.io/en/latest/management.html)


### Debugging

In order to debug tests or api you can use PDB. Set a breakpoint in code with:

`import pdb; pdb.set_trace()`

Run tests with:

`docker compose run --rm api python manage.py test core.code_systems --keepdb -v3`

Run api with:

`docker compose run --rm --service-ports api`

### Profiler
#### We use [django-silk](https://github.com/jazzband/django-silk) as our profiler #####
#### Skip to step 3 if not first time
1. `docker compose run --rm api python manage.py migrate`
2. `docker compose run --rm api python manage.py collectstatic`
3. Go to http://localhost:8000/silk/

### Importing FHIR resources

In order to import FHIR resources run:

`docker compose run --no-deps --rm -v $(pwd)/../fhir_imports:/fhir api python tools/import.py -f /fhir -t 
http://api:8000/orgs/test -s <API_SUPERUSER_TOKEN> -c http://api:8000/orgs/test`

For help run:

`docker compose run --no-deps --rm api python tools/fhir_import.py -h`

### Release

Every build is a candidate for release.

In order to release please trigger the release build step in [our CI](https://ci.openmrs.org/browse/OCL-OCLAPI2/latest). Please note
that the maintenance version will be automatically increased after a successful release. It is desired only, if you are releasing the latest build and
should be turned off by setting the increaseMaintenanceRelease variable to false on the Run stage "Release" popup in other cases.

A deployment release will be automatically created and pushed to the staging environment.

#### Major/minor version increase

In order to increase major/minor version you need to set the new version in [core/\_\_init\_\_.py](core/__init__.py). Alongside you need to login to our CI and update the next release version on a deployment plan [here](https://ci.openmrs.org/deploy/config/configureDeploymentProjectVersioning.action?id=205619201) with the same value.

### Deployment

In order to deploy please trigger the deployment [here](https://ci.openmrs.org/deploy/viewDeploymentProjectEnvironments.action?id=205619201).
Please use an existing deployment release.


## Contributing to OCLAPI2
We welcome contributions. Please see [CONTRIBUTING.md](CONTRIBUTING.md) to get started!

## License

This repository is part of the [OCL Digital Public Good](https://github.com/OpenConceptLab/.github/blob/main/DIGITAL-PUBLIC-GOOD.md). It is licensed under the [Mozilla Public License 2.0](LICENSE.md) with the [OCL Healthcare Disclaimer](HEALTHCARE-DISCLAIMER.md).
