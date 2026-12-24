# -*- coding: utf-8 -*-
"""
Compares a rerank endpoint (TEI /rerank format) with the in-process reranker: its scores, and its speed under load.

Two steps, so the endpoint only has to run for the second:

  prepare  Builds rankings (a query and its candidates) from local concept files and scores them with the model
           in-process, as the API does. Needs sentence-transformers. Doesn't call the endpoint.
  run      Sends the same rankings to the endpoint, compares the scores, then times it with more and more rankings
           at once. Needs aiohttp only.

`run` reads RERANKER_SERVICE_URL (base URL, without /rerank) and RERANKER_SERVICE_TOKEN from the environment.

Candidates are picked by shared words, not by the API's search, and nothing here calls the API: the times are the
endpoint's own, from this machine, without the API's search, score cache or in-process fallback.

Examples:
    python tools/benchmark_rerank_endpoint.py prepare --queries names.csv --candidates concepts.json \\
        --candidate-class LOINC --cases rerank_cases.json
    python tools/benchmark_rerank_endpoint.py run --cases rerank_cases.json
"""
import argparse
import asyncio
import collections
import csv
import difflib
import heapq
import json
import math
import os
import random
import re
import statistics
import sys
import time
from urllib.parse import urlparse

MODEL = 'BAAI/bge-reranker-v2-m3'
LOCAL_MAX_TOKENS = 128  # the API's in-process limit, for the query and text together
MAX_SYNONYMS = 2  # the API's RERANKER_MAX_SYNONYMS default
MIN_CANDIDATES = 10


def get_words(text):
    return {word for word in re.findall(r'\w+', text.lower()) if len(word) > 2}


def get_percentile(values, percent):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(len(ordered) * percent / 100) - 1)]


# --- prepare ---

def read_query_names(path):
    """The Name column of a CSV."""
    csv.field_size_limit(10 ** 9)
    with open(path, encoding='utf-8', errors='replace', newline='') as file:
        names = [(row.get('Name') or row.get('name') or '').strip() for row in csv.DictReader(file)]
    return list(dict.fromkeys(name for name in names if get_words(name)))


def read_concepts(path, concept_class):
    """(name, synonyms) of each active concept in a file of OCL concepts, one JSON object per line."""
    concepts = []
    with open(path, encoding='utf-8') as file:
        for line in file:
            concept = json.loads(line) if line.strip() else {}
            if concept.get('retired') or (concept_class and concept.get('concept_class') != concept_class):
                continue
            names = [name for name in concept.get('names') or [] if name.get('name')]
            if names:
                preferred = [name for name in names if name.get('locale_preferred')]
                english = [name for name in preferred if (name.get('locale') or '').startswith('en')]
                display = (english or preferred or names)[0]['name'].strip()
                concepts.append((display, [name['name'].strip() for name in names]))
    return concepts


def get_candidate_texts(query, name, synonyms):
    """What the API scores for a candidate: its name and the synonyms closest in spelling to the query."""
    seen, others = {name.lower()}, []
    for synonym in synonyms:
        if synonym and synonym.lower() not in seen:
            seen.add(synonym.lower())
            others.append(synonym)
    others.sort(
        key=lambda other: difflib.SequenceMatcher(None, query.lower(), other.lower()).ratio(), reverse=True)
    return [name] + others[:MAX_SYNONYMS]


def build_rankings(args):
    print('Reading the concept files...')
    concepts = read_concepts(args.candidates, args.candidate_class)
    if not concepts:
        sys.exit('No active concepts found in the candidates file. Check --candidate-class.')
    index = collections.defaultdict(list)
    for position, (name, _) in enumerate(concepts):
        for word in get_words(name):
            index[word].append(position)

    rand = random.Random(args.seed)
    queries = read_query_names(args.queries)
    rand.shuffle(queries)
    # Some queries are a candidate's own name, so part of the scores fall near the top of the scale.
    exact = [concepts[position][0] for position in rand.sample(range(len(concepts)), min(len(concepts), args.exact))]
    rankings = []
    for query in exact + queries:
        if len(rankings) == args.rankings:
            break
        weights = collections.Counter()
        for word in get_words(query):
            for position in index.get(word, ()):
                weights[position] += math.log(len(concepts) / len(index[word])) + 0.01
        best = heapq.nlargest(args.candidates_per_ranking, weights.items(), key=lambda item: item[1])
        if len(best) >= MIN_CANDIDATES:
            rankings.append({
                'query': query,
                'candidates': [get_candidate_texts(query, *concepts[position]) for position, _ in best],
            })

    # Texts over the in-process limit, which the endpoint reads further: scored on their own, not as rankings. Each is
    # paired with its concept's name, so the scores aren't all near 0.
    longest = [(name, max(synonyms, key=len)) for name, synonyms in rand.sample(concepts, min(len(concepts), 3000))]
    longest = heapq.nlargest(400, dict.fromkeys(longest), key=lambda pair: len(pair[1]))
    return rankings, [list(pair) for pair in rand.sample(longest, min(len(longest), args.long))]


def get_texts(ranking):
    return list(dict.fromkeys(text for texts in ranking['candidates'] for text in texts))


def prepare(args):
    rankings, long_pairs = build_rankings(args)
    if not rankings:
        sys.exit('No query shares enough words with the candidates to build a ranking.')
    from sentence_transformers import CrossEncoder  # pylint: disable=import-outside-toplevel
    print(f'Loading {MODEL}...')
    encoder = CrossEncoder(MODEL, device='cpu', max_length=LOCAL_MAX_TOKENS)

    pairs = [(ranking['query'], text) for ranking in rankings for text in get_texts(ranking)]
    pairs = list(dict.fromkeys(pairs + [tuple(pair) for pair in long_pairs]))
    print(f'Scoring {len(pairs)} texts in-process...')
    started_at = time.monotonic()
    scores = encoder.predict(pairs, show_progress_bar=False)
    print(f'  {time.monotonic() - started_at:.0f} s on this machine')
    tokens = [
        len(ids) for ids in encoder.tokenizer(
            [query for query, _ in pairs], [text for _, text in pairs], truncation=False, verbose=False)['input_ids']]
    with open(args.cases, 'w', encoding='utf-8') as file:
        json.dump({
            'model': MODEL,
            'rankings': rankings,
            'long_pairs': long_pairs,
            'scores': [
                {'query': query, 'text': text, 'score': float(score), 'tokens': size}
                for (query, text), score, size in zip(pairs, scores, tokens)],
        }, file, ensure_ascii=False)
    over = sum(size > LOCAL_MAX_TOKENS for size in tokens)
    print(f'Wrote {args.cases}: {len(rankings)} rankings, {len(pairs)} texts, {over} over {LOCAL_MAX_TOKENS} tokens.')


# --- run ---

class EndpointError(Exception):
    pass


def read_batch_scores(answer, size):
    """A batch's scores in the order of its texts, or EndpointError for an answer the API's client would refuse."""
    if not isinstance(answer, list) or len(answer) != size:
        raise EndpointError('incomplete answer')
    scores = [None] * size
    for item in answer:
        index, score = (item.get('index'), item.get('score')) if isinstance(item, dict) else (None, None)
        if type(index) is not int or not 0 <= index < size or scores[index] is not None:  # pylint: disable=unidiomatic-typecheck
            raise EndpointError('invalid index in the answer')
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
            raise EndpointError('invalid score in the answer')
        scores[index] = float(score)
    return scores


class Endpoint:
    """Calls the endpoint as the API's client does: batches one after another, a new connection per ranking."""
    def __init__(self, batch_size, timeout):
        self.url = os.environ.get('RERANKER_SERVICE_URL', '').strip().rstrip('/')
        token = os.environ.get('RERANKER_SERVICE_TOKEN', '').strip()
        parsed = urlparse(self.url)
        is_local = parsed.hostname in ('localhost', '127.0.0.1', '::1')
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            sys.exit('Set RERANKER_SERVICE_URL to the endpoint\'s URL.')
        if self.url.endswith('/rerank'):
            sys.exit('RERANKER_SERVICE_URL is the base URL: leave out /rerank.')
        if token and parsed.scheme != 'https' and not is_local:
            sys.exit('RERANKER_SERVICE_URL must be https, or the token is sent unencrypted.')
        if not token and not is_local:
            print('RERANKER_SERVICE_TOKEN is not set: a private endpoint will refuse the calls.')
        self.headers = {'Authorization': f'Bearer {token}'} if token else {}
        self.batch_size = batch_size
        self.timeout = timeout

    async def score(self, query, texts):
        """Each text's score, or EndpointError with a short reason."""
        import aiohttp  # pylint: disable=import-outside-toplevel
        scores = {}
        try:
            async with asyncio.timeout(self.timeout):
                async with aiohttp.ClientSession(headers=self.headers) as session:
                    for start in range(0, len(texts), self.batch_size):
                        batch = texts[start:start + self.batch_size]
                        body = {'query': query, 'texts': batch, 'truncate': True, 'raw_scores': False}
                        async with session.post(f'{self.url}/rerank', json=body, allow_redirects=False) as response:
                            if response.status != 200:
                                raise EndpointError(f'HTTP {response.status}')
                            answer = await response.json(content_type=None)
                        scores.update(zip(batch, read_batch_scores(answer, len(batch))))
        except TimeoutError as ex:
            raise EndpointError(f'no answer in {self.timeout:g} s') from ex
        except aiohttp.ClientError as ex:
            raise EndpointError(type(ex).__name__) from ex
        except ValueError as ex:
            raise EndpointError('unreadable answer') from ex
        return scores

    async def wait_until_ready(self, wait):
        """Waits out a cold start, which answers 502 or 503."""
        started_at = time.monotonic()
        while True:
            try:
                await self.score('malaria', ['Malaria fever'])
                break
            except EndpointError as ex:
                if str(ex) not in ('HTTP 502', 'HTTP 503') or time.monotonic() - started_at > wait:
                    sys.exit(f'The endpoint is not answering: {ex}')
                print(f'  starting up ({ex}), {time.monotonic() - started_at:.0f} s so far')
                await asyncio.sleep(10)
        print(f'Endpoint ready after {time.monotonic() - started_at:.1f} s')


def print_differences(label, pairs):
    if not pairs:
        print(f'  {label:<34} none')
        return
    differences = [abs(local - remote) * 100 for local, remote in pairs]
    print(
        f'  {label:<34} {len(pairs):>5} texts   mean {statistics.fmean(differences):6.3f}   '
        f'p99 {get_percentile(differences, 99):6.3f}   max {max(differences):6.3f}')


async def compare_scores(endpoint, cases, thresholds):
    local = {(item['query'], item['text']): item for item in cases['scores']}
    by_query = collections.defaultdict(list)
    for query, text in local:
        by_query[query].append(text)
    remote = {}
    for query, texts in by_query.items():
        remote.update({(query, text): score for text, score in (await endpoint.score(query, texts)).items()})

    print('\nSCORES: endpoint against in-process, in points out of 100')
    short = [(item['score'], remote[key]) for key, item in local.items() if item['tokens'] <= LOCAL_MAX_TOKENS]
    long = [(item['score'], remote[key]) for key, item in local.items() if item['tokens'] > LOCAL_MAX_TOKENS]
    print_differences(f'up to {LOCAL_MAX_TOKENS} tokens (should match)', short)
    print_differences(f'over {LOCAL_MAX_TOKENS} tokens (may differ)', long)
    print_ranking_changes(
        cases['rankings'], {key: item['score'] * 100 for key, item in local.items()},
        {key: score * 100 for key, score in remote.items()}, thresholds)


def print_ranking_changes(rankings, local, remote, thresholds):
    """What a user would notice: another top candidate, or one that crossed a Mapper threshold."""
    same_top, changes = 0, []
    for ranking in rankings:
        query = ranking['query']
        before = [max(local[(query, text)] for text in texts) for texts in ranking['candidates']]
        after = [max(remote[(query, text)] for text in texts) for texts in ranking['candidates']]
        # Ties count as the same top candidate.
        same_top += before[after.index(max(after))] >= max(before) - 0.01
        changes += [
            (old, new, query, texts[0]) for old, new, texts in zip(before, after, ranking['candidates'])]
    print(f'  Same top candidate: {same_top} of {len(rankings)} rankings')
    for threshold in thresholds:
        crossed = [change for change in changes if (change[0] >= threshold) != (change[1] >= threshold)]
        print(f'  Candidates that crossed {threshold:g}: {len(crossed)} of {len(changes)}')
        for old, new, query, name in crossed[:5]:
            print(f'    {old:6.2f} -> {new:6.2f}  "{query[:50]}" / "{name[:60]}"')


async def measure_load(endpoint, cases, level, seconds):
    """Keeps `level` rankings in flight for `seconds`, then lets the last ones finish."""
    work = [(ranking['query'], get_texts(ranking)) for ranking in cases['rankings']]
    times, errors, sent = [], collections.Counter(), 0
    started_at = time.monotonic()

    async def send_rankings():
        nonlocal sent
        while time.monotonic() - started_at < seconds:
            query, texts = work[sent % len(work)]
            sent += 1
            call_started_at = time.monotonic()
            try:
                await endpoint.score(query, texts)
                times.append(time.monotonic() - call_started_at)
            except EndpointError as ex:
                errors[str(ex)] += 1
                await asyncio.sleep(0.5)  # an endpoint that refuses at once isn't flooded

    await asyncio.gather(*(send_rankings() for _ in range(level)))
    elapsed = time.monotonic() - started_at
    line = f'  {level:>7}   {len(times):>8}   {len(times) / elapsed:>7.1f}'
    if times:
        line += (f'   {statistics.median(times):>6.2f} s   {get_percentile(times, 95):>6.2f} s'
                 f'   {max(times):>6.2f} s')
    else:
        line += '        -          -          -'
    print(line + '   ' + (', '.join(f'{count} x {reason}' for reason, count in errors.items()) or '0'))
    return bool(errors)


async def run(args):
    with open(args.cases, encoding='utf-8') as file:
        cases = json.load(file)
    endpoint = Endpoint(args.batch_size, args.timeout)
    await endpoint.wait_until_ready(args.wait)
    try:
        await compare_scores(endpoint, cases, args.thresholds)
    except EndpointError as ex:
        sys.exit(f'Score comparison stopped: {ex}')
    if args.skip_load:
        return
    sizes = [len(get_texts(ranking)) for ranking in cases['rankings']]
    print(f'\nLOAD: {args.seconds} s per row, {statistics.fmean(sizes):.0f} texts per ranking on average')
    print('  at once   rankings   per sec     median        p95        max   errors')
    failed = False
    for level in args.levels:
        failed = await measure_load(endpoint, cases, level, args.seconds) or failed
    print('\nMapper sends up to 2 $rerank calls at once per user, so 10 busy users can mean 20 rankings at once.')
    if failed:
        sys.exit('Some calls failed under load.')


def get_numbers(kind):
    return lambda value: [kind(part) for part in value.split(',')]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_parser = commands.add_parser('prepare', help='build the rankings and score them in-process')
    prepare_parser.add_argument('--queries', required=True, help='CSV with a Name column')
    prepare_parser.add_argument('--candidates', required=True, help='OCL concepts, one JSON object per line')
    prepare_parser.add_argument('--candidate-class', help='only concepts of this class')
    prepare_parser.add_argument('--cases', required=True, help='file to write')
    prepare_parser.add_argument('--rankings', type=int, default=30)
    prepare_parser.add_argument('--candidates-per-ranking', type=int, default=30)
    prepare_parser.add_argument('--exact', type=int, default=8, help='queries that are a candidate\'s own name')
    prepare_parser.add_argument('--long', type=int, default=40, help='extra long texts to compare')
    prepare_parser.add_argument('--seed', type=int, default=1)
    run_parser = commands.add_parser('run', help='compare and time the endpoint')
    run_parser.add_argument('--cases', required=True, help='file written by prepare')
    run_parser.add_argument('--levels', type=get_numbers(int), default=[1, 5, 10, 20], help='rankings at once')
    run_parser.add_argument('--seconds', type=int, default=12, help='per level')
    run_parser.add_argument('--batch-size', type=int, default=32)
    run_parser.add_argument('--timeout', type=float, default=20, help='seconds per ranking, as the API\'s budget')
    run_parser.add_argument('--thresholds', type=get_numbers(float), default=[99, 70], help='Mapper\'s defaults')
    run_parser.add_argument('--wait', type=int, default=600, help='seconds to wait for a cold start')
    run_parser.add_argument('--skip-load', action='store_true', help='compare scores only')
    args = parser.parse_args()
    if args.command == 'prepare':
        prepare(args)
    else:
        asyncio.run(run(args))


if __name__ == '__main__':
    main()
