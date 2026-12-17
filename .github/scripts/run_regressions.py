"""Run the full PR gate in two isolated processes on the same runner."""
import os
from pathlib import Path
import subprocess
import sys

from ci_tests import paths


class RequiredCoverage:
    def __init__(self):
        self.skipped = []
        self.executed = set()

    def pytest_runtest_logreport(self, report):
        if report.when == 'call':
            self.executed.add(report.nodeid.split('::', 1)[0])
        if report.skipped:
            self.skipped.append(report.nodeid)


def run(files):
    import pytest

    sys.path.insert(0, str(Path.cwd()))
    gate = RequiredCoverage()
    result = pytest.main(['-p', 'anyio.pytest_plugin', '-q', '--tb=short',
                          '--durations=10', '--durations-min=1', *files], plugins=[gate])
    if gate.skipped:
        raise SystemExit('Required tests skipped: ' + ', '.join(gate.skipped))
    if not result and (missing := set(files) - gate.executed):
        raise SystemExit('Missing test execution: ' + ', '.join(sorted(missing)))
    return result


def main(scope):
    files = paths(scope)
    if scope != 'full':
        return run(files)

    prefixes = ('tests/test_shop_', 'tests/test_pos_', 'tests/test_order_')
    commerce = [p for p in files if p.startswith(prefixes)]
    remaining = sorted(set(files) - set(commerce))
    env = os.environ.copy()
    for key, value in os.environ.items():
        if key.endswith('DATABASE_URL') and value == os.environ['DATABASE_URL']:
            env[key] = value.rsplit('/', 1)[0] + '/booking_analytics_test_commerce'
    with subprocess.Popen([sys.executable, __file__, '--commerce', *commerce], env=env) as worker:
        result = run(remaining)
    return result or worker.returncode


if __name__ == '__main__':
    if sys.argv[1] == '--commerce':
        sys.exit(run(sys.argv[2:]))
    sys.exit(main(sys.argv[1]))
