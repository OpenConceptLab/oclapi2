"""
Version strings: which versions a version names, and which of several versions is the newest.

- A version names itself only. A wildcard names every version that has its other segments: a segment that is x, X or
  * matches anything there, and a wildcard last matches whatever follows (1.x.x and 1.x both name 1.2.0, 1.0.x names
  1.0.0 and 1.0.1-draft). A shorter version isn't a wildcard: the HL7 Terminology Ecosystem IG's version cases treat
  an include of version 1 as an unknown version where 1.0.0 and 1.2.0 exist (version-w-bad). No version names every
  version.
- The newest is by the resource's versionAlgorithm (FHIR R5's version-algorithm codes): semver (semver.org 2.0.0,
  pre-releases before their release, build metadata ignored), integer, date (ISO 8601: year, month, day), alpha (as
  text) and natural (runs of digits compared as numbers). Without one, or with one a version doesn't fit, semver when
  both versions are semver, else natural. Digits are 0 to 9 (any other, ² say, is text), as many as a version has:
  they're read as Decimals, as int() refuses more than 4,300.
"""
import re
from decimal import Decimal
from functools import cmp_to_key

WILDCARDS = frozenset(('x', 'X', '*'))
SEMVER = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)'
                    r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$', re.ASCII)
DATE = re.compile(r'^\d{4}(-\d{2}(-\d{2})?)?$', re.ASCII)
INTEGER = re.compile(r'^-?\d+$', re.ASCII)
DIGITS = re.compile(r'(\d+)', re.ASCII)


def is_wildcard(spec):
    """Whether a version is a wildcard: one of its segments is x, X or *."""
    return isinstance(spec, str) and any(segment in WILDCARDS for segment in spec.split('.'))


def matches(spec, version):
    """Whether `spec` (a version, a wildcard, or none) names `version`."""
    if not spec or version is None or not is_wildcard(spec):
        return not spec or spec == version
    wanted, have = spec.split('.'), version.split('.')
    if wanted[-1] in WILDCARDS:  # a wildcard last matches whatever follows
        wanted.pop()
        have = have[:len(wanted)]
    have += ['*'] * (len(wanted) - len(have))  # a shorter version: its missing segments match only wildcards
    return len(have) == len(wanted) and all(
        segment in WILDCARDS or segment == own for segment, own in zip(wanted, have))


def semver_key(version):
    """semver.org's precedence as a sort key, or None when the version isn't semver."""
    found = SEMVER.match(version)
    if not found:
        return None
    major, minor, patch, pre = found.groups()
    if pre is None:
        return Decimal(major), Decimal(minor), Decimal(patch), (1,)
    identifiers = tuple((0, Decimal(part)) if part.isdigit() else (1, part) for part in pre.split('.'))
    return Decimal(major), Decimal(minor), Decimal(patch), (0, identifiers)


def natural_key(version):
    """Runs of digits as numbers, the rest as text."""
    return tuple((0, Decimal(part)) if index % 2 else (1, part) for index, part in enumerate(DIGITS.split(version)))


KEYS = {  # each algorithm's sort key, None for a version it doesn't fit
    'semver': semver_key,
    'integer': lambda version: Decimal(version) if INTEGER.match(version) else None,
    'date': lambda version: version if DATE.match(version) else None,
    'alpha': lambda version: version,
    'natural': natural_key,
}


def key_of(version, algorithm):
    """The sort key of a version by an algorithm, or None when it doesn't fit or the algorithm is unknown."""
    key = KEYS.get(algorithm)
    return key(version) if key else None


def sign(left, right):
    return (left > right) - (left < right)


def compare(left, right, algorithm=None):
    """-1, 0 or 1 as `left` is older than, as new as, or newer than `right`."""
    if algorithm:
        keys = key_of(left, algorithm), key_of(right, algorithm)
        if None not in keys:
            return sign(*keys)
    keys = semver_key(left), semver_key(right)
    if None not in keys:
        return sign(*keys)
    return sign(natural_key(left), natural_key(right))


def newest(versions, algorithm=None):
    """The newest of the versions (None left out), or None."""
    known = [version for version in versions if version is not None]
    if not known:
        return None
    return max(known, key=cmp_to_key(lambda left, right: compare(left, right, algorithm)))


def pick(spec, versions, algorithm=None):
    """The newest version `spec` names, or None."""
    return newest([version for version in versions if matches(spec, version)], algorithm)


def algorithm_of(resource):
    """A resource's versionAlgorithm code (versionAlgorithmString, or versionAlgorithmCoding's code), or None."""
    if not isinstance(resource, dict):
        return None
    coding = resource.get('versionAlgorithmCoding')
    found = resource.get('versionAlgorithmString') or (coding.get('code') if isinstance(coding, dict) else None)
    return found if isinstance(found, str) else None
