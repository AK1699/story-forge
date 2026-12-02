#!/usr/bin/env python3
"""story-forge creative-stage engine (exec adapter).

This is the deterministic shim that lets story-forge participate in the
pipeline the same way image/voice/music/video-forge do: as `type: exec`
stages behind a provider abstraction, instead of the orchestrator shelling
`claude -p` directly.

One generic script drives every story-forge stage. The per-stage contract
(which command prompt, which files to read, which to write, which schema the
output must satisfy) already lives in `module.json`, so this file is stage-
agnostic — it looks the stage up by id.

Providers (pick with --engine):
  claude  — shell out to `claude -p`, reproducing today's behaviour exactly.
  ollama  — run the stage against a local Ollama model (fully Claude-free).
  mock    — stdlib stub: emit schema-shaped placeholder JSON, no model at all
            (offline smoke test of the plumbing, like the other forges' mocks).

Dependency-free (stdlib only), matching the orchestrator. The Ollama path
talks HTTP to the local daemon via urllib; nothing is pip-installed.

Invoked by the orchestrator as (project dir is always the final argument):
    ./sf <stage-id> --engine <claude|ollama|mock> [--story-model <name>] <project-dir>

On a capability gap (e.g. the Ollama daemon is not running) the stage exits
non-zero with a clear message on stderr — the orchestrator surfaces it and
fails only that stage, never the whole run.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent          # the story-forge directory
ROOT = HERE.parent                              # creative-minds root
SCHEMAS_DIR = ROOT / "schemas"
COMMANDS_DIR = HERE / ".claude" / "commands"
MODULE_JSON = HERE / "module.json"
GUIDELINES = HERE / "CLAUDE.md"                 # story-forge creative rules

OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
# Local 8B-class models need a roomy context (some stages read every scene plus
# all bibles) and headroom to emit many scene files in one shot.
OLLAMA_NUM_CTX = int(os.environ.get("SF_NUM_CTX", "16384"))
OLLAMA_NUM_PREDICT = int(os.environ.get("SF_NUM_PREDICT", "8192"))
OLLAMA_TEMPERATURE = float(os.environ.get("SF_TEMPERATURE", "0.6"))

# Stages that regenerate their whole glob output from scratch: clear stale
# matches before writing so a shorter retry can't leave orphans that pass
# validation. scene-fix is deliberately absent — it rewrites a subset in place.
CLEAR_GLOBS = {
    "scene-planning": ["scenes/scene-*.json"],
    "image-prompts": ["prompts/prompt-*.json"],
}


# ---------------------------------------------------------------------------
# contract lookup
# ---------------------------------------------------------------------------

def load_module():
    with open(MODULE_JSON) as f:
        return json.load(f)


def get_stage(stage_id):
    for s in load_module()["stages"]:
        if s["id"] == stage_id:
            return s
    die(f"unknown story-forge stage '{stage_id}'")


def stage_schemas(stage):
    """Parallel to 'writes': a schema name (or None) per declared output,
    matching the orchestrator's own rule."""
    writes = stage["writes"]
    schemas = stage.get("schemas")
    if not schemas:
        schemas = [stage.get("schema")] + [None] * (len(writes) - 1)
    return list(zip(writes, schemas))


def load_schema(name):
    with open(SCHEMAS_DIR / name) as f:
        return json.load(f)


def strip_frontmatter(md):
    """Drop a leading --- ... --- YAML block; return the instruction body."""
    m = re.match(r"^---\n.*?\n---\n(.*)$", md, re.DOTALL)
    return (m.group(1) if m else md).strip()


def command_prompt(stage_id, pdir):
    """The stage's slash-command body, with $ARGUMENTS bound to the project
    dir — the exact instructions the headless Claude command used."""
    path = COMMANDS_DIR / f"{stage_id}.md"
    if not path.exists():
        die(f"missing command definition {path}")
    body = strip_frontmatter(path.read_text())
    return body.replace("$ARGUMENTS", str(pdir))


# ---------------------------------------------------------------------------
# project i/o
# ---------------------------------------------------------------------------

def read_inputs(pdir, reads):
    """Return [(relpath, text)] for every declared read that exists, expanding
    globs. Missing non-glob inputs are skipped (an earlier stage may legitimately
    have produced an empty set); the model is told what it did get."""
    out = []
    for rel in reads:
        if "*" in rel:
            for m in sorted(pdir.glob(rel)):
                out.append((str(m.relative_to(pdir)), m.read_text()))
        else:
            p = pdir / rel
            if p.exists():
                out.append((rel, p.read_text()))
    return out


def write_output_files(pdir, files, clear_globs):
    """files: {relpath: json-serialisable content}. Clears any regeneration
    globs first, then writes each file (pretty-printed, trailing newline)."""
    for pattern in clear_globs:
        for stale in pdir.glob(pattern):
            stale.unlink()
    written = []
    for rel, content in files.items():
        dest = (pdir / rel).resolve()
        if pdir.resolve() not in dest.parents:
            die(f"refusing to write outside project dir: {rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w") as f:
            json.dump(content, f, indent=2, ensure_ascii=False)
            f.write("\n")
        written.append(rel)
    return written


# ---------------------------------------------------------------------------
# provider: ollama
# ---------------------------------------------------------------------------

def build_llm_prompt(stage, pdir):
    """Assemble the user prompt: command instructions + input file contents +
    the output envelope spec with each output file's JSON schema inlined."""
    parts = [command_prompt(stage["id"], pdir)]

    inputs = read_inputs(pdir, stage["reads"])
    parts.append("\n\n===== INPUT FILES (from the project directory) =====")
    if not inputs:
        parts.append("(none present yet)")
    for rel, text in inputs:
        parts.append(f"\n--- {rel} ---\n{text}")

    parts.append("\n\n===== REQUIRED OUTPUT =====")
    parts.append(
        'Return ONE JSON object of the form {"files": {"<path>": <content>, ...}} '
        "mapping each output file path (relative to the project directory) to its "
        "JSON content. Output nothing else — no prose, no markdown fences."
    )
    for rel, schema_name in stage_schemas(stage):
        if "*" in rel:
            parts.append(
                f"\nProduce one file per item matching `{rel}` "
                "(zero-padded to 3 digits, numbered from 001, in order)."
            )
        else:
            parts.append(f"\nProduce `{rel}`.")
        if schema_name:
            schema = json.dumps(load_schema(schema_name), indent=2)
            parts.append(f"Each such file must conform to this JSON Schema:\n{schema}")

    errors = os.environ.get("CM_STAGE_ERRORS", "").strip()
    if errors:
        parts.append(
            "\n\n===== PREVIOUS ATTEMPT FAILED VALIDATION =====\n"
            + errors
            + "\nRegenerate every output file, fixing these problems."
        )
    return "\n".join(parts)


def ollama_chat(model, system, user):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "format": "json",   # constrained JSON decoding; broad version support
        "options": {
            "num_ctx": OLLAMA_NUM_CTX,
            "num_predict": OLLAMA_NUM_PREDICT,
            "temperature": OLLAMA_TEMPERATURE,
        },
    }
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=CLAUDE_TIMEOUT_S) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.URLError as e:
        die(f"capability gap: cannot reach Ollama at {OLLAMA_URL} ({e.reason}). "
            f"Start it with `ollama serve` and pull the model (`ollama pull {model}`).")
    except (TimeoutError, OSError) as e:
        die(f"Ollama request failed: {e}")
    return body.get("message", {}).get("content", "")


def extract_json_object(text):
    """Parse the model's reply as JSON; if it wrapped the object in stray text,
    fall back to the first balanced {...} span."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start == -1:
        die("model returned no JSON object")
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError as e:
                    die(f"model returned malformed JSON: {e}")
    die("model returned an unterminated JSON object")


def run_ollama(stage, pdir, model):
    system = (
        GUIDELINES.read_text()
        + "\n\n---\nYou are a headless JSON generator for the Story Forge "
        "pipeline. Follow the creative guidance above, but output ONLY valid "
        "JSON in the exact shape requested — never prose, explanations, or "
        "markdown code fences."
    )
    user = build_llm_prompt(stage, pdir)
    reply = ollama_chat(model, system, user)
    obj = extract_json_object(reply)
    files = obj.get("files", obj)   # tolerate a bare map if it skipped the envelope
    if not isinstance(files, dict) or not files:
        die("model output had no 'files' object")
    written = write_output_files(pdir, files, CLEAR_GLOBS.get(stage["id"], []))
    print(f"  [ollama:{model}] wrote {len(written)} file(s): {', '.join(written)}")


# ---------------------------------------------------------------------------
# provider: claude (parity with the original headless invocation)
# ---------------------------------------------------------------------------

def run_claude(stage, pdir):
    prompt = f"/{stage['id']} {pdir}"
    errors = os.environ.get("CM_STAGE_ERRORS", "").strip()
    if errors:
        prompt += "\n\n" + errors
    cmd = ["claude", "--permission-mode", "acceptEdits",
           "--add-dir", str(pdir), "-p", prompt]
    proc = subprocess.run(cmd, cwd=HERE)
    if proc.returncode != 0:
        die(f"claude exited {proc.returncode}")


# ---------------------------------------------------------------------------
# provider: mock (schema-shaped stub, offline)
# ---------------------------------------------------------------------------

def stub_from_schema(schema, scene_number=None):
    """Build a minimal instance satisfying the orchestrator's validation
    subset: type, enum, required/properties, minItems, minimum."""
    if "enum" in schema:
        return schema["enum"][0]
    t = schema.get("type")
    if t == "object":
        props = schema.get("properties", {})
        obj = {}
        for key, sub in props.items():
            if key == "scene_number" and scene_number is not None:
                obj[key] = scene_number
            else:
                obj[key] = stub_from_schema(sub, scene_number)
        for key in schema.get("required", []):
            obj.setdefault(key, "")
        return obj
    if t == "array":
        n = max(schema.get("minItems", 0), 0)
        item_schema = schema.get("items")
        if item_schema and n == 0:
            n = 1   # one sample item so downstream has something to chew on
        return [stub_from_schema(item_schema, scene_number) for _ in range(n)] if item_schema else []
    if t == "integer":
        return int(schema.get("minimum", 1))
    if t == "number":
        return float(schema.get("minimum", 1))
    if t == "boolean":
        return False
    return "placeholder"


def mock_scene_count(pdir):
    cd = pdir / "context" / "creative-direction.json"
    if cd.exists():
        try:
            return int(json.load(open(cd)).get("scene_count") or 3)
        except (ValueError, TypeError, json.JSONDecodeError):
            pass
    return 3


def run_mock(stage, pdir):
    files = {}
    n = mock_scene_count(pdir)
    for rel, schema_name in stage_schemas(stage):
        schema = load_schema(schema_name) if schema_name else {"type": "object"}
        if "*" in rel:
            for i in range(1, n + 1):
                name = rel.replace("*", f"{i:03d}")
                files[name] = stub_from_schema(schema, scene_number=i)
        else:
            files[rel] = stub_from_schema(schema)
    written = write_output_files(pdir, files, CLEAR_GLOBS.get(stage["id"], []))
    print(f"  [mock] wrote {len(written)} stub file(s): {', '.join(written)}")


# ---------------------------------------------------------------------------

CLAUDE_TIMEOUT_S = int(os.environ.get("SF_OLLAMA_TIMEOUT", "1800"))


def die(msg):
    print(f"sf_engine: {msg}", file=sys.stderr)
    sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="story-forge creative-stage engine")
    ap.add_argument("stage_id")
    ap.add_argument("--engine", default="claude", choices=["claude", "ollama", "mock"])
    ap.add_argument("--story-model", dest="model", default="llama3.1")
    ap.add_argument("project_dir")
    args = ap.parse_args()

    pdir = Path(args.project_dir).resolve()
    if not pdir.is_dir():
        die(f"project directory does not exist: {pdir}")
    stage = get_stage(args.stage_id)

    if args.engine == "claude":
        run_claude(stage, pdir)
    elif args.engine == "ollama":
        run_ollama(stage, pdir, args.model)
    else:
        run_mock(stage, pdir)


if __name__ == "__main__":
    main()
