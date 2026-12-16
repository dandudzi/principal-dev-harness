import sys


CODEX_METADATA = """\
import json
import os
import sys

if 'app-server' in sys.argv[1:]:
    for line in sys.stdin:
        request = json.loads(line)
        method = request['method']
        if method == 'initialized':
            continue
        if method == 'initialize':
            result = {}
        elif method == 'config/read':
            result = {'config': {'model': os.environ.get('CODEX_DEFAULT_MODEL')}}
        elif method == 'model/list':
            result = {'data': [
                {'id': 'gpt-6.2-sol', 'model': 'gpt-6.2-sol', 'isDefault': True,
                 'supportedReasoningEfforts': [{'reasoningEffort': value} for value in CODEX_LEVELS]},
                {'id': 'fixture-low-only', 'model': 'fixture-low-only', 'isDefault': False,
                 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}]},
            ], 'nextCursor': None}
        elif method == 'skills/list':
            result = {'data': [{'cwd': os.getcwd(), 'skills': [], 'errors': []}]}
        else:
            raise AssertionError(method)
        print(json.dumps({'id': request['id'], 'result': result}), flush=True)
    raise SystemExit
"""


def install_codex_fixture(directory, body, *, custom_metadata=False):
    executable = directory / "codex"
    directory.mkdir(exist_ok=True)
    if not custom_metadata:
        levels = ("low", "high", 'custom"level\\one')
        body = f"CODEX_LEVELS = {levels!r}\n{CODEX_METADATA}\n{body}"
    executable.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    executable.chmod(0o755)
    return executable
