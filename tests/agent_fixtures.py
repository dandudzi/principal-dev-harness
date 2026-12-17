import sys


STARTER_OPENCODE_MODEL = "opencode-go/kimi-k3.1-pro"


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


OPENCODE_DOUBLE = """\
import json
import os
import re
import sys
from pathlib import Path

arguments = sys.argv[1:]
log = Path(os.environ['OPENCODE_FIXTURE_LOG'])
operations = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
entry = {'argv': arguments, 'cwd': os.getcwd()}
with log.open('a') as stream:
    print(json.dumps(entry), file=stream)

model = {'providerID': PROVIDER, 'id': MODEL,
         'variants': [{'id': 'low'}, {'id': 'high'}]}
if arguments[:1] == ['api']:
    operation = arguments[1]
    if operation == 'model.default':
        value = None
    elif operation == 'model.list':
        if os.environ.get('OPENCODE_FIXTURE_BAD_METADATA'):
            print('malformed metadata')
            raise SystemExit
        value = [model]
    elif operation == 'config.get':
        print(json.dumps([{'type': 'document', 'info': {
            'model': {'providerID': PROVIDER, 'model': MODEL},
        }}]))
        raise SystemExit
    elif operation == 'skill.list':
        value = [] if os.environ.get('OPENCODE_FIXTURE_SKILL') == 'missing' else [{'id': 'grilling'}]
    elif operation == 'agent.list':
        denied = os.environ.get('OPENCODE_FIXTURE_SKILL') == 'denied' or Path('disable-opencode-skill').exists()
        effect = 'deny' if denied else 'ask'
        value = [{'id': 'build', 'mode': 'primary', 'hidden': False,
                  'permissions': [{'action': 'skill', 'resource': '*', 'effect': effect}]}]
    elif operation == 'session.create':
        if os.environ.get('OPENCODE_FIXTURE_EXIT') == 'launch':
            raise SystemExit(1)
        count = sum(item.get('argv', [])[:2] == ['api', 'session.create'] for item in operations)
        value = {'id': f'ses_fixture{count + 1}'}
    else:
        raise AssertionError(arguments)
    print(json.dumps({'data': value}))
    raise SystemExit

assert arguments[0] == '--session', arguments
assert sys.stdin.isatty() and sys.stdout.isatty()
with log.open('a') as stream:
    print(json.dumps({'launch': arguments[1], 'cwd': os.getcwd(),
                      'inline': os.environ.get('OPENCODE_CLI_CONFIG_CONTENT')}), file=stream)
mode = os.environ.get('OPENCODE_FIXTURE_EXIT', 'write')
if mode == 'nonzero':
    raise SystemExit(8)
if mode == 'missing' or (mode == 'retry' and arguments[1] == 'ses_fixture1'):
    raise SystemExit(0)
prompt = arguments[-1]
for value in re.findall(r'^Input file: (.+)$', prompt, re.M):
    assert Path(json.loads(value)).read_text() == 'Draft from Codex'
for value in re.findall(r'^Write output file: (.+)$', prompt, re.M):
    output = Path(json.loads(value))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text('Result from OpenCode', encoding='utf-8')
"""


def install_opencode_fixture(directory, *, model="openrouter/vendor/model"):
    executable = directory / "opencode"
    directory.mkdir(exist_ok=True)
    provider, model_id = model.split("/", 1)
    executable.write_text(
        f"#!{sys.executable}\nPROVIDER = {provider!r}\nMODEL = {model_id!r}\n{OPENCODE_DOUBLE}",
        encoding="utf-8",
    )
    executable.chmod(0o755)
