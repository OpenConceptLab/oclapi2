"""
FHIR's own terminology the engine knows without being sent it: the R4 (4.0.1) definitions in builtin/, as the FHIR
specification publishes them (hl7.fhir.r4.core 4.0.1, CC0; narrative and meta left out). These are the FHIR code
systems and value sets the IG's general test cases use without carrying them: a server is expected to know FHIR's
own. A request's resources come first; OCL's stored repositories come after these.
"""
import json
import os
from functools import lru_cache

from core.fhir.engine.resources import RequestResources, TxResource

FOLDER = os.path.join(os.path.dirname(__file__), 'builtin')


@lru_cache(maxsize=1)
def builtin_resources():
    """The built-in resources, read once per process, as RequestResources (never changed by a request)."""
    resources = []
    for name in sorted(os.listdir(FOLDER)):
        if name.endswith('.json'):
            with open(os.path.join(FOLDER, name), encoding='utf-8') as file:
                resources.append(TxResource(json.load(file)))
    return RequestResources(resources)
