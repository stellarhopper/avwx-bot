"""The configurator's JavaScript and the bot's Python must agree on two things:
the link format, and what counts as a valid config. Node runs the site's own
modules so this tests the shipped code, not a copy of it."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from bot import guildcfg

SITE = Path(__file__).resolve().parent.parent / "site"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def run_node(script: str) -> str:
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30, cwd=SITE,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


DOC = {"schema_version": 1, "home_airports": ["KBJC"], "_guild": {"name": "Pilots ✈️", "channels": []}}


def test_python_link_decodes_in_javascript():
    text = guildcfg.encode_fragment(DOC)
    out = run_node(
        f"import {{ decodeFragment }} from './codec.js';"
        f"console.log(JSON.stringify(await decodeFragment({json.dumps(text)})));"
    )
    assert json.loads(out) == DOC


def test_javascript_link_decodes_in_python():
    out = run_node(
        f"import {{ encodeFragment }} from './codec.js';"
        f"console.log(await encodeFragment({json.dumps(DOC)}));"
    )
    assert guildcfg.decode_fragment(out) == DOC


@pytest.mark.parametrize(
    "doc",
    [
        guildcfg.defaults(),
        {"schema_version": 1, "brief": {"times": ["6:30"]}},
        {"schema_version": 1, "brief": {"times": []}},
        {"schema_version": 1, "brief": {"times": ["06:30", "18:00"]}},
        {"schema_version": 1, "brief": {"times": ["06:30", "06:30"]}},
        {"schema_version": 1, "brief": {"times": [f"{h:02d}:00" for h in range(24)] + ["00:30"]}},
        {"schema_version": 1, "brief": {"time": "06:30"}},
        {"schema_version": 1, "home_airports": ["KBJC", "KBJC"]},
        {"schema_version": 1, "alerts": {"area": {"radius_nm": 2}}},
        {"schema_version": 1, "nope": True},
        {"schema_version": 1, "brief": {"channel_id": 5}},
        {"schema_version": 1, "chat": {"enabled": True, "channel_ids": ["123456789012345678"], "idle_hours": 1.5}},
        {"schema_version": 1, "chat": {"idle_hours": 0.1}},
        {"schema_version": 1, "chat": {"daily_requests_per_user": 2.5}},
        {"schema_version": 1, "chat": {"channel_ids": ["123456789012345678", "123456789012345678"]}},
    ],
)
def test_javascript_validator_agrees_with_jsonschema(doc):
    schema = guildcfg.schema()
    out = run_node(
        "import { validate } from './validate.js';"
        f"console.log(JSON.stringify(validate({json.dumps(schema)}, {json.dumps(doc)})));"
    )
    assert bool(json.loads(out)) == bool(guildcfg.validate(doc))
