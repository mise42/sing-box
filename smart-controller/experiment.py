"""Paired synthetic experiment. Never opens the live database or a socket."""

import argparse
import math
import random
from collections import defaultdict
from statistics import mean

from controller import DiscountedThompson, WindowBandit, instant


START = instant('2026-01-05T00:00:00+08:00')  # Monday
HOUR = 3_600_000_000
TAGS = ('a', 'b')


def traffic(seed):
    rng = random.Random(seed)
    for hour in range(14 * 24):
        day, local = divmod(hour, 24)
        peak = 18 <= local < 23 or (day % 7 >= 5 and 12 <= local < 18)
        shock = day >= 11
        phase = 'shock' if shock else 'peak' if peak else 'normal'
        at = START + hour * HOUR
        batch = []
        for _ in range(8):
            # Draw both potential outcomes and exploration coins independently
            # of the learner. Only the selected result enters its history.
            outcomes = {}
            for tag in TAGS:
                if tag == 'b':
                    failure, ms, mbps = .025, 150, 32
                elif shock:
                    failure, ms, mbps = .40, 750, 3
                elif peak:
                    failure, ms, mbps = .18, 420, 8
                else:
                    failure, ms, mbps = .005, 55, 80
                failed = rng.random() < failure
                ttfb = int(ms * 1000 * rng.lognormvariate(0, .35))
                duration = ttfb + 1_000_000
                size = int(mbps * 125_000 * rng.lognormvariate(0, .25))
                lag = 2 * HOUR if rng.random() < .1 else 0
                outcomes[tag] = dict(tag=tag, site='example.org', network='tcp',
                                     status='dial_error' if failed else 'ok',
                                     duration_us=duration, ttfb_us=0 if failed else ttfb,
                                     up=0, down=0 if failed else size, decision_us=at,
                                     available_us=at + duration + lag)
            batch.append((outcomes, rng.random(), rng.choice(TAGS)))
        yield at, phase, batch


def choose(policy, coin, exploration):
    if coin < policy['epsilon']:
        return exploration
    bucket = policy['context_buckets'].get('example.org', '')

    def score(tag):
        w = policy['feature_weights'].get(tag, {})
        return sum(w.get(k, 0) for k in ('bias', 'network:tcp', 'bucket:' + bucket))

    return max(TAGS, key=score)  # a wins ties, matching fallback_outbound.


def simulate(scorer, batches):
    selected = []
    results = defaultdict(list)
    for at, phase, batch in batches:
        visible = sorted((e for e in selected if e['available_us'] <= at),
                         key=lambda e: e['available_us'])
        policy = scorer.snapshot(visible[-4096:], at)
        for outcomes, coin, exploration in batch:
            event = outcomes[choose(policy, coin, exploration)]
            selected.append(event)
            if at >= START + 7 * 24 * HOUR:
                results[phase].append(event)
                results['all'].append(event)
    return results


def metrics(events):
    ok = [e for e in events if e['status'] == 'ok']
    times = sorted(e['ttfb_us'] / 1000 for e in ok if e['ttfb_us'])
    rates = [8 * e['down'] / e['duration_us'] for e in ok]
    return (len(events), len(ok), 100 * (len(events) - len(ok)) / len(events),
            *(times[math.ceil(len(times) * q) - 1] if times else math.nan for q in (.5, .95, .99)),
            mean(rates) if rates else math.nan)


def run(seed):
    batches = list(traffic(seed))
    options = dict(half_life=86400, tags=TAGS, timezone='Asia/Shanghai', seed=seed)
    models = {'v1': WindowBandit(),
              'decay': DiscountedThompson(**options, sample=False),
              'ts': DiscountedThompson(**options),
              'decay+period': DiscountedThompson(**options, sample=False, period='both'),
              'ts+period': DiscountedThompson(**options, period='both')}
    print('synthetic seed:', seed)
    print('model        phase       n    ok   fail%   p50ms   p95ms   p99ms   Mbps')
    for name, scorer in models.items():
        results = simulate(scorer, batches)
        for phase in ('all', 'normal', 'peak', 'shock'):
            print('%-12s %-7s %5d %5d %7.2f %7.1f %7.1f %7.1f %6.2f' %
                  (name, phase, *metrics(results[phase])))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--seed', type=int, default=42)
    run(parser.parse_args().seed)
