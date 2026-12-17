"""Reuse only a successful same-repository PR run for the exact merged tree."""
import hashlib
from importlib.metadata import distributions
import json
import os
import subprocess
import sys

from ci_tests import MODULES, git


def fingerprint():
    packages = sorted((p.name, p.version) for p in distributions())
    inputs = (git('rev-parse', 'HEAD^{tree}'), sys.version, packages)
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def api(path):
    return json.loads(subprocess.check_output(
        ['gh', 'api', f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"], timeout=8))


def verified():
    parents = git('show', '-s', '--format=%P', 'HEAD').split()
    if len(parents) != 2:
        return 'none'
    head = parents[1]
    runs = api(f'workflows/booking-funnel.yml/runs?event=pull_request&status=success&head_sha={head}')
    key = fingerprint()
    for run in runs['workflow_runs'][:3]:
        if (run['head_sha'] != head or run['head_repository']['full_name'] != os.environ['GITHUB_REPOSITORY']
                or run['event'] != 'pull_request' or run['conclusion'] != 'success'):
            continue
        artifacts = api(f"runs/{run['id']}/artifacts")['artifacts']
        for name in ['full', *MODULES]:
            marker = f"verified-{key}-{run['run_attempt']}-{name}"
            if any(not a['expired'] and a['name'] == marker for a in artifacts):
                return name
    return 'none'


if __name__ == '__main__':
    if sys.argv[1] == 'mark':
        print(f'key={fingerprint()}')
    else:
        try:
            result = verified()
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            print(f'PR evidence unavailable ({type(error).__name__}), running all checks', file=sys.stderr)
            result = 'none'
        print(f'scope={result}')
