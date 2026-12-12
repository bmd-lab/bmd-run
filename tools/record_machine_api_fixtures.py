"""Record BMD Compute machine-API v1 responses for bmd-run's offline tests.

Run this from a bmd-compute checkout at the reference commit, inside that
checkout's own test environment (it imports Compute's application and the
in-memory fake POWER from Compute's test suite)::

    python tools/record_machine_api_fixtures.py record  --compute-checkout PATH
    python tools/record_machine_api_fixtures.py compare --compute-checkout PATH

(``record-main-f428ed0`` / ``compare-main-f428ed0`` record the set for bmd-compute
main at f428ed0; set ``BMD_SUBMISSION_IDENTITY_SECRET=fixture-only`` for it.)

Nothing here opens a network connection. Requests go to Compute's FastAPI
application in-process (Starlette ``TestClient``), every remote operation goes
to Compute's own in-memory fake POWER (no SSH, no scheduler) and tokens are
generated for the run, written only to a temporary token store and never
recorded.

Normalisations (documented in tests/fixtures/compute_api_v1/RECORDING.md):

* M1 UTC timestamps (``created_at``, ``checked_at``) -> ``2026-10-10T00:00:00Z``;
* M2 local submission time (``submitted_at_local``) -> ``2026-10-10 00:00:00``.

Everything else is byte-for-byte Compute's JSON (re-serialised with sorted
keys and two-space indentation).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "compute_api_v1"
V1_FIXTURES = ROOT / "tests" / "fixtures" / "compute_v1.0.0"
REFERENCE_COMMIT = "e3fbb3beaf5c0084023df9fcdd76deea4edc4778"
# The phonon Desired Output was added later (bmd-compute PR #46); its plan is recorded
# separately, from that commit, so the main set above stays pinned to its own commit.
PHONON_REFERENCE_COMMIT = "93cfe16b212d356e271e62c4805433d3a9f19046"
PHONON_FIXTURES = ROOT / "tests" / "fixtures" / "compute_api_v1_phonons"
# Automatic Resource Selection R1 (plan digest version 2, QOS, resource_selection),
# recorded from this commit ("Add automatic hardware resource selection R1", on bmd-compute main).
AUTOMATIC_RESOURCES_BASE_COMMIT = "90d1c2391760af03730769efd1e23285d46f1b30"
AUTOMATIC_RESOURCES_FIXTURES = ROOT / "tests" / "fixtures" / "compute_api_v1_automatic_resources"
ATTEMPT_AUTOMATIC = "7a1c3e55-0b2d-4f6e-9a81-2c3d4e5f6a7b"
# Relaxed Energy (bmd-compute E1, PR #53), recorded from bmd-compute main at its merge.
RELAXED_ENERGY_COMMIT = "228cc59502ebc118c3d4128cbce8652e04b88f72"
RELAXED_ENERGY_FIXTURES = ROOT / "tests" / "fixtures" / "compute_api_v1_relaxed_energy"
ATTEMPT_RELAXED_ENERGY = "8b2d4f66-1c3e-4a7f-8b92-3d4e5f6a7b8c"
# Compatibility with bmd-compute main at f428ed0 (automatic SOC with non-collinear MAGMOM,
# selection_state "unsupported_for_workflow"). Structures come from Compute's own tests.
MAIN_F428ED0_COMMIT = "f428ed065a42cd2037de94f46f590de4495debcb"
MAIN_F428ED0_FIXTURES = ROOT / "tests" / "fixtures" / "compute_api_v1_main_f428ed0"
ATTEMPT_F428ED0_SI = "9c3e5a77-2d4f-4b80-9ca3-4e5f6a7b8c9d"
ATTEMPT_F428ED0_BI2SE3 = "ad4f6b88-3e50-4c91-8db4-5f6a7b8c9d0e"
LOOPBACK = ("127.0.0.1", 50000)

ATTEMPT_MAIN = "6f1d2c3b-4a59-4e68-8b7a-9c0d1e2f3a4b"
ATTEMPT_DIGEST_MISMATCH = "0a1b2c3d-4e5f-4a6b-8c7d-8e9f0a1b2c3d"
ATTEMPT_SCOPE = "1b2c3d4e-5f6a-4b7c-9d8e-9f0a1b2c3d4e"
ATTEMPT_UNKNOWN = "2c3d4e5f-6a7b-4c8d-ae9f-0a1b2c3d4e5f"
ATTEMPT_UNCERTAIN = "3d4e5f6a-7b8c-4d9e-bf0a-1b2c3d4e5f6a"
ATTEMPT_SUBMIT_FAILED = "4e5f6a7b-8c9d-4e0f-8a1b-2c3d4e5f6a7b"
ATTEMPT_CAPPED = "5f6a7b8c-9d0e-4f1a-9b2c-3d4e5f6a7b8c"
ATTEMPT_LABELLED = "15152671-4724-4962-8d4c-78425ed6b968"

_UTC = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_LOCAL = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$")


def _normalise(value, key=None):
    if isinstance(value, dict):
        return {k: _normalise(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalise(v) for v in value]
    if isinstance(value, str):
        if key in ("created_at", "checked_at") and _UTC.match(value):
            return "2026-10-10T00:00:00Z"  # M1
        if key == "submitted_at_local" and _LOCAL.match(value):
            return "2026-10-10 00:00:00"  # M2
    return value


def _setup(compute: Path, workdir: Path):
    sys.path[:0] = [str(compute / "tests"), str(compute)]
    os.chdir(compute)
    import backend.paramiko_remote as paramiko_remote  # noqa: E402
    import main  # noqa: E402
    from backend.remote import RemoteCommandResult  # noqa: E402
    from compute_api import auth as api_auth  # noqa: E402
    from compute_api import execution  # noqa: E402
    from compute_api import ledger as ledger_module  # noqa: E402
    from starlette.testclient import TestClient  # noqa: E402
    from test_machine_api_execution import FakePower  # noqa: E402

    power = FakePower()
    execution.RUNNER_FACTORY = power.factory
    paramiko_remote.SUBMISSION_ATTEMPT_STATE_WAIT_S = 0.05
    paramiko_remote.SUBMISSION_ATTEMPT_STATE_POLL_S = 0.01

    state = workdir / "api_state"
    state.mkdir(mode=0o700)
    os.environ[ledger_module.STATE_DIR_ENV] = str(state)

    scopes = {
        "runner": ["plan", "read", "prepare", "submit"],
        "preparer": ["plan", "read", "prepare"],
        "planner": ["plan", "read"],
        "submit_only": ["submit"],
        # Another client of the same Compute API that sets labels (bmd-run itself sends none).
        "labelling_client": ["plan", "read", "prepare", "submit"],
    }
    entries, tokens = [], {}
    for principal, granted in scopes.items():
        token, token_id, verifier = api_auth.generate_token()
        tokens[principal] = token
        entries.append({"principal": principal, "token_id": token_id, "verifier": verifier,
                        "scopes": granted, "enabled": True})
    store = workdir / "api_tokens.json"
    store.write_text(json.dumps({"schema": "bmd_compute.api_tokens", "schema_version": 1,
                                 "principals": entries}), encoding="utf-8")
    os.chmod(store, 0o600)
    os.environ[api_auth.TOKENS_FILE_ENV] = str(store)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        client = TestClient(main.app, client=LOOPBACK)
    return client, tokens, power, RemoteCommandResult, ledger_module


def _structures():
    from pymatgen.core import Structure
    from pymatgen.io.cif import CifWriter

    si = (V1_FIXTURES / "Si.POSCAR").read_text(encoding="utf-8")
    nio = (V1_FIXTURES / "NiO.POSCAR").read_text(encoding="utf-8")
    cif = str(CifWriter(Structure.from_str(si, fmt="poscar")))
    return si, nio, cif


def record_all(compute: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="bmd-run-api-fixtures-") as tmp:
        cwd = os.getcwd()
        try:
            client, tokens, power, RemoteCommandResult, ledger_module = _setup(compute, Path(tmp))
            return _cases(client, tokens, power, RemoteCommandResult, ledger_module)
        finally:
            os.chdir(cwd)


def record_phonons(compute: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="bmd-run-api-fixtures-") as tmp:
        cwd = os.getcwd()
        try:
            client, tokens, _power, _result, _ledger = _setup(compute, Path(tmp))
            si = (V1_FIXTURES / "Si.POSCAR").read_text(encoding="utf-8")
            body = {"structure": {"format": "poscar", "text": si}, "workflow": {"desired_output": "phonons"}}
            response = client.post("/api/v1/plans", headers={"Authorization": f"Bearer {tokens['planner']}"}, json=body)
            case = {
                "case": "plan_si_poscar_phonons",
                "request": {"method": "POST", "path": "/api/v1/plans", "principal": "planner", "body": body},
                "response": {"status": response.status_code, "content_type": response.headers.get("content-type"),
                             "body": _normalise(response.json())},
            }
            return {"structures": {}, "cases": {"plan_si_poscar_phonons": case}, "tokens": tokens}
        finally:
            os.chdir(cwd)


def record_automatic_resources(compute: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="bmd-run-api-fixtures-") as tmp:
        cwd = os.getcwd()
        try:
            client, tokens, _power, _result, _ledger = _setup(compute, Path(tmp))
            si = (V1_FIXTURES / "Si.POSCAR").read_text(encoding="utf-8")
            cases = {}

            def call(name, method, path, token, body, principal):
                headers = {"Authorization": f"Bearer {tokens[token]}"}
                response = client.post(path, headers=headers, json=body) if method == "POST" else \
                    client.put(path, headers=headers, json=body)
                cases[name] = {
                    "case": name,
                    "request": {"method": method, "path": path, "principal": principal, "body": body},
                    "response": {"status": response.status_code, "content_type": response.headers.get("content-type"),
                                 "body": _normalise(response.json())},
                }
                return response.json()

            def plan(resources=None):
                body = {"structure": {"format": "poscar", "text": si}, "workflow": {"desired_output": "energy_only"}}
                if resources is not None:
                    body["resources"] = resources
                return body

            p = "/api/v1/plans"
            automatic = call("plan_si_energy_automatic", "POST", p, "planner", plan(), "planner")
            call("plan_si_energy_partial", "POST", p, "planner", plan({"cpus": 48}), "planner")
            call("plan_si_energy_manual_2400h", "POST", p, "planner",
                 plan({"cpus": 48, "memory_gb": 64, "walltime": "2400:00:00"}), "planner")
            a = f"/api/v1/attempts/{ATTEMPT_AUTOMATIC}"
            for name, submit in (("attempt_prepare_automatic", False), ("attempt_submit_automatic", True)):
                body = {**plan(), "expected_plan_digest": automatic["plan_digest"], "submit": submit}
                call(name, "PUT", a, "runner", body, "runner")
            return {"structures": {}, "cases": cases, "tokens": tokens}
        finally:
            os.chdir(cwd)


def record_relaxed_energy(compute: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="bmd-run-api-fixtures-") as tmp:
        cwd = os.getcwd()
        try:
            client, tokens, _power, _result, _ledger = _setup(compute, Path(tmp))
            si = (V1_FIXTURES / "Si.POSCAR").read_text(encoding="utf-8")
            nio = (V1_FIXTURES / "NiO.POSCAR").read_text(encoding="utf-8")
            cases = {}

            def call(name, method, path, principal, body=None):
                headers = {"Authorization": f"Bearer {tokens[principal]}"}
                if method == "GET":
                    response = client.get(path, headers=headers)
                elif method == "POST":
                    response = client.post(path, headers=headers, json=body)
                else:
                    response = client.put(path, headers=headers, json=body)
                cases[name] = {
                    "case": name,
                    "request": {"method": method, "path": path, "principal": principal, "body": body},
                    "response": {"status": response.status_code, "content_type": response.headers.get("content-type"),
                                 "body": _normalise(response.json())},
                }
                return response.json()

            def plan(structure, desired_output=None, custom=None, resources=None):
                workflow = {"custom": custom} if custom is not None else {"desired_output": desired_output}
                body = {"structure": {"format": "poscar", "text": structure}, "workflow": workflow}
                if resources is not None:
                    body["resources"] = resources
                return body

            def stage(stage_type):
                return {"stage_type": stage_type, "theory": "pbe", "modifiers": [], "options": {}}

            p = "/api/v1/plans"
            relaxed = call("plan_si_poscar_relaxed_energy", "POST", p, "planner", plan(si, "relaxed_energy"))
            call("plan_nio_poscar_relaxed_energy", "POST", p, "planner", plan(nio, "relaxed_energy"))
            call("plan_si_relaxed_energy_manual", "POST", p, "planner",
                 plan(si, "relaxed_energy", resources={"cpus": 48, "memory_gb": 64, "walltime": "12:00:00"}))
            # The historical single point and a Custom workflow shaped like Relaxed Energy, on the same Compute.
            call("plan_si_poscar_energy_only_e1", "POST", p, "planner", plan(si, "energy_only"))
            call("plan_si_custom_relax_relax_static", "POST", p, "planner",
                 plan(si, custom={"stages": [stage("relax"), stage("relax"), stage("static")]}))
            call("plan_error_unknown_relaxed_energies", "POST", p, "planner", plan(si, "relaxed_energies"))
            a = f"/api/v1/attempts/{ATTEMPT_RELAXED_ENERGY}"
            for name, submit in (("attempt_prepare_relaxed_energy", False), ("attempt_submit_relaxed_energy", True)):
                body = {**plan(si, "relaxed_energy"), "expected_plan_digest": relaxed["plan_digest"], "submit": submit}
                call(name, "PUT", a, "runner", body)
            call("attempt_get_relaxed_energy", "GET", a, "runner")
            return {"structures": {}, "cases": cases, "tokens": tokens}
        finally:
            os.chdir(cwd)


def _compute_test_constant(compute: Path, module: str, name: str) -> str:
    """A string constant from one of Compute's own test modules, read without importing it."""

    import ast

    tree = ast.parse((compute / "tests" / f"{module}.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == [name]:
            value = ast.literal_eval(node.value)
            if isinstance(value, str):
                return value
    raise SystemExit(f"{name} not found in Compute tests/{module}.py")


def record_main_f428ed0(compute: Path) -> dict:
    structures = {
        "Si.POSCAR": _compute_test_constant(compute, "test_input_reference_contract", "SI_POSCAR"),
        "NiO.POSCAR": _compute_test_constant(compute, "test_input_reference_contract", "NIO_POSCAR"),
        "Bi2Se3.POSCAR": _compute_test_constant(compute, "test_automatic_soc", "BI2SE3_POSCAR"),
    }
    os.environ.setdefault("BMD_SUBMISSION_IDENTITY_SECRET", "fixture-only")
    with tempfile.TemporaryDirectory(prefix="bmd-run-api-fixtures-") as tmp:
        cwd = os.getcwd()
        try:
            client, tokens, power, _result, _ledger = _setup(compute, Path(tmp))
            si, nio, bi2se3 = structures["Si.POSCAR"], structures["NiO.POSCAR"], structures["Bi2Se3.POSCAR"]
            cases = {}

            def call(name, method, path, principal, body=None):
                headers = {"Authorization": f"Bearer {tokens[principal]}"}
                if method == "GET":
                    response = client.get(path, headers=headers)
                elif method == "POST":
                    response = client.post(path, headers=headers, json=body)
                else:
                    response = client.put(path, headers=headers, json=body)
                cases[name] = {
                    "case": name,
                    "request": {"method": method, "path": path, "principal": principal, "body": body},
                    "response": {"status": response.status_code, "content_type": response.headers.get("content-type"),
                                 "body": _normalise(response.json())},
                }
                return response.json()

            def plan(structure, desired_output=None, custom=None, resources=None):
                workflow = {"custom": custom} if custom is not None else {"desired_output": desired_output}
                body = {"structure": {"format": "poscar", "text": structure}, "workflow": workflow}
                if resources is not None:
                    body["resources"] = resources
                return body

            def stage(stage_type, theory):
                return {"stage_type": stage_type, "theory": theory, "modifiers": [], "options": {}}

            p = "/api/v1/plans"
            si_relaxed = call("plan_si_poscar_relaxed_energy", "POST", p, "planner", plan(si, "relaxed_energy"))
            call("plan_nio_poscar_relaxed_energy", "POST", p, "planner", plan(nio, "relaxed_energy"))
            bi_energy = call("plan_bi2se3_poscar_energy_only", "POST", p, "planner", plan(bi2se3, "energy_only"))
            call("plan_bi2se3_poscar_relaxed_energy", "POST", p, "planner", plan(bi2se3, "relaxed_energy"))
            call("plan_bi2se3_poscar_electronic_dos", "POST", p, "planner", plan(bi2se3, "electronic_dos"))
            call("plan_si_poscar_electronic_band_structure", "POST", p, "planner",
                 plan(si, "electronic_band_structure"))
            call("plan_si_relaxed_energy_manual", "POST", p, "planner",
                 plan(si, "relaxed_energy", resources={"cpus": 48, "memory_gb": 64, "walltime": "12:00:00"}))
            call("plan_si_custom_pbe_relax_hse06_static", "POST", p, "planner",
                 plan(si, custom={"stages": [stage("relax", "pbe"), stage("static", "hse06")]}))
            # Attempts, exactly as bmd-run sends them (no labels), against Compute's in-memory fake POWER.
            for attempt_id, base, digest, stem in (
                (ATTEMPT_F428ED0_SI, plan(si, "relaxed_energy"), si_relaxed["plan_digest"], "si_relaxed_energy"),
                (ATTEMPT_F428ED0_BI2SE3, plan(bi2se3, "energy_only"), bi_energy["plan_digest"], "bi2se3_energy_only"),
            ):
                a = f"/api/v1/attempts/{attempt_id}"
                call(f"attempt_prepare_{stem}", "PUT", a, "runner", {**base, "expected_plan_digest": digest, "submit": False})
                call(f"attempt_get_prepared_{stem}", "GET", a, "runner")
                submitted = call(f"attempt_submit_{stem}", "PUT", a, "runner",
                                 {**base, "expected_plan_digest": digest, "submit": True})
                call(f"attempt_get_submitted_{stem}", "GET", a, "runner")
                if stem == "si_relaxed_energy":
                    power.job_states[submitted["submission"]["job_id"]] = "COMPLETED"
                    call(f"attempt_get_completed_{stem}", "GET", a, "runner")
            return {"structures": structures, "cases": cases, "tokens": tokens}
        finally:
            os.chdir(cwd)


def _cases(client, tokens, power, RemoteCommandResult, ledger_module) -> dict:
    si, nio, cif = _structures()
    out = {"structures": {"Si.POSCAR": si, "NiO.POSCAR": nio, "Si.cif": cif}, "cases": {}, "tokens": tokens}

    def call(name, method, path, token, body=None, principal=None):
        headers = {"Authorization": f"Bearer {token}"}
        if method == "GET":
            response = client.get(path, headers=headers)
        elif method == "POST":
            response = client.post(path, headers=headers, json=body)
        else:
            response = client.put(path, headers=headers, json=body)
        out["cases"][name] = {
            "case": name,
            "request": {"method": method, "path": path, "principal": principal, "body": body},
            "response": {
                "status": response.status_code,
                "content_type": response.headers.get("content-type"),
                "body": _normalise(response.json()),
            },
        }
        return response

    def plan(structure, fmt="poscar", desired_output=None, custom=None, resources=None):
        workflow = {"custom": custom} if custom is not None else {"desired_output": desired_output}
        body = {"structure": {"format": fmt, "text": structure}, "workflow": workflow}
        if resources is not None:
            body["resources"] = resources
        return body

    def stage(stage_type, theory, modifiers=()):
        return {"stage_type": stage_type, "theory": theory, "modifiers": list(modifiers), "options": {}}

    p = "/api/v1/plans"
    si_energy = plan(si, desired_output="energy_only")
    call("plan_si_poscar_energy_only", "POST", p, tokens["planner"], si_energy, "planner")
    call("plan_si_cif_energy_only", "POST", p, tokens["planner"], plan(cif, fmt="cif", desired_output="energy_only"), "planner")
    call("plan_nio_poscar_electronic_dos", "POST", p, tokens["planner"], plan(nio, desired_output="electronic_dos"), "planner")
    call("plan_si_custom_relax_static", "POST", p, tokens["planner"],
         plan(si, custom={"stages": [stage("relax", "pbe"), stage("static", "pbe")]}), "planner")
    call("plan_si_energy_only_resources", "POST", p, tokens["planner"],
         plan(si, desired_output="energy_only", resources={"cpus": 48, "memory_gb": 64, "walltime": "12:00:00"}), "planner")
    call("plan_error_unauthenticated", "POST", p, "bmdc1.0000000000000000." + "A" * 43, si_energy, None)
    call("plan_error_insufficient_scope", "POST", p, tokens["submit_only"], si_energy, "submit_only")
    call("plan_error_structure_invalid", "POST", p, tokens["planner"], plan("not a structure\n", desired_output="energy_only"), "planner")
    call("plan_error_calculation_invalid", "POST", p, tokens["planner"],
         plan(si, custom={"stages": [stage("static", "hse06", ["soc"])]}), "planner")
    call("plan_error_unknown_desired_output", "POST", p, tokens["planner"], plan(si, desired_output="nonsense_output"), "planner")
    bad_resources = plan(si, desired_output="energy_only")
    bad_resources["resources"] = {"cpus": 48, "nodes": 2}
    call("plan_error_invalid_request", "POST", p, tokens["planner"], bad_resources, "planner")

    digest = out["cases"]["plan_si_poscar_energy_only"]["response"]["body"]["plan_digest"]

    def attempt(submit, base=si_energy, expected=digest):
        body = json.loads(json.dumps(base))
        body["expected_plan_digest"] = expected
        body["submit"] = submit
        return body

    a = f"/api/v1/attempts/{ATTEMPT_MAIN}"
    # bmd-run sends no labels; the bodies below are exactly what it sends.
    call("attempt_prepare", "PUT", a, tokens["runner"], attempt(False), "runner")
    call("attempt_prepare_repeat", "PUT", a, tokens["runner"], attempt(False), "runner")
    call("attempt_get_prepared", "GET", a, tokens["runner"], None, "runner")
    call("attempt_submit", "PUT", a, tokens["runner"], attempt(True), "runner")
    call("attempt_submit_repeat", "PUT", a, tokens["runner"], attempt(True), "runner")
    call("attempt_get_submitted", "GET", a, tokens["runner"], None, "runner")
    changed = attempt(True)
    changed["resources"] = {"cpus": 48}
    call("attempt_error_request_mismatch", "PUT", a, tokens["runner"], changed, "runner")
    call("attempt_error_get_unauthenticated", "GET", a, "bmdc1.0000000000000000." + "A" * 43, None, None)

    call("attempt_error_plan_digest_mismatch", "PUT", f"/api/v1/attempts/{ATTEMPT_DIGEST_MISMATCH}", tokens["runner"],
         attempt(False, expected="sha256:" + "0" * 64), "runner")
    call("attempt_error_insufficient_scope", "PUT", f"/api/v1/attempts/{ATTEMPT_SCOPE}", tokens["preparer"],
         attempt(True), "preparer")
    call("attempt_error_not_found", "GET", f"/api/v1/attempts/{ATTEMPT_UNKNOWN}", tokens["runner"], None, "runner")

    power.submit_error_result = RemoteCommandResult(command="sbatch", returncode=1, stderr="sbatch: error: invalid account")
    call("attempt_error_submit_failed", "PUT", f"/api/v1/attempts/{ATTEMPT_SUBMIT_FAILED}", tokens["runner"],
         attempt(True), "runner")
    power.submit_error_result = None

    power.submit_exception = TimeoutError("connection lost after sbatch")
    u = f"/api/v1/attempts/{ATTEMPT_UNCERTAIN}"
    call("attempt_error_submission_uncertain", "PUT", u, tokens["runner"], attempt(True), "runner")
    power.submit_exception = None
    call("attempt_get_uncertain", "GET", u, tokens["runner"], None, "runner")

    # ATTEMPT_MAIN (submitted) and ATTEMPT_UNCERTAIN (uncertain) are both active.
    call("attempt_error_active_job_cap", "PUT", f"/api/v1/attempts/{ATTEMPT_CAPPED}", tokens["runner"],
         attempt(True), "runner")

    saved = os.environ.pop(ledger_module.STATE_DIR_ENV)
    call("attempt_error_execution_not_configured", "PUT", f"/api/v1/attempts/{ATTEMPT_CAPPED}", tokens["runner"],
         attempt(False), "runner")
    os.environ[ledger_module.STATE_DIR_ENV] = saved

    # A completed, labelled attempt created by another client (live POWER acceptance shape):
    # labels are a documented request field, and bmd-run status must read such attempts.
    labelled = attempt(False)
    labelled["labels"] = {"campaign": "phase1b-acceptance", "cell": "si-pbe-static-prepare"}
    path = f"/api/v1/attempts/{ATTEMPT_LABELLED}"
    call("attempt_labelled_prepare", "PUT", path, tokens["labelling_client"], labelled, "labelling_client")
    labelled["submit"] = True
    submitted = call("attempt_labelled_submit", "PUT", path, tokens["labelling_client"], labelled, "labelling_client")
    power.job_states[submitted.json()["submission"]["job_id"]] = "COMPLETED"
    call("attempt_get_labelled_completed", "GET", path, tokens["labelling_client"], None, "labelling_client")
    return out


def _render(document) -> str:
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _files(recorded: dict, commit: str = REFERENCE_COMMIT) -> dict:
    files = {name: text for name, text in recorded["structures"].items()}
    for name, case in recorded["cases"].items():
        files[f"{name}.json"] = _render(case)
    for name, text in files.items():
        for token in recorded["tokens"].values():
            secret = token.rsplit(".", 1)[-1]
            if token in text or secret in text:
                raise SystemExit(f"refusing to write {name}: it contains token material")
    manifest = {
        "schema": "bmd_run.compute_api_fixtures",
        "schema_version": 1,
        "compute_commit": commit,
        "files": {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in sorted(files.items())},
    }
    files["MANIFEST.json"] = _render(manifest)
    return files


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=("record", "compare", "record-phonons", "compare-phonons",
                                         "record-automatic-resources", "compare-automatic-resources",
                                         "record-relaxed-energy", "compare-relaxed-energy",
                                         "record-main-f428ed0", "compare-main-f428ed0"))
    parser.add_argument("--compute-checkout", required=True, type=Path)
    args = parser.parse_args(argv)
    compute = args.compute_checkout.resolve()
    phonons = args.mode.endswith("-phonons")
    automatic = args.mode.endswith("-automatic-resources")
    relaxed = args.mode.endswith("-relaxed-energy")
    main_f428ed0 = args.mode.endswith("-main-f428ed0")
    reference = (PHONON_REFERENCE_COMMIT if phonons else AUTOMATIC_RESOURCES_BASE_COMMIT if automatic
                 else RELAXED_ENERGY_COMMIT if relaxed else MAIN_F428ED0_COMMIT if main_f428ed0
                 else REFERENCE_COMMIT)
    fixtures = (PHONON_FIXTURES if phonons else AUTOMATIC_RESOURCES_FIXTURES if automatic
                else RELAXED_ENERGY_FIXTURES if relaxed else MAIN_F428ED0_FIXTURES if main_f428ed0
                else FIXTURES)
    head = subprocess.run(["git", "-C", str(compute), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if head != reference:
        print(f"warning: Compute checkout is at {head or 'unknown'}, reference is {reference}", file=sys.stderr)
    if phonons:
        files = _files(record_phonons(compute), PHONON_REFERENCE_COMMIT)
    elif automatic:
        files = _files(record_automatic_resources(compute), AUTOMATIC_RESOURCES_BASE_COMMIT)
    elif relaxed:
        files = _files(record_relaxed_energy(compute), RELAXED_ENERGY_COMMIT)
    elif main_f428ed0:
        files = _files(record_main_f428ed0(compute), MAIN_F428ED0_COMMIT)
    else:
        files = _files(record_all(compute))
    if args.mode.startswith("record"):
        fixtures.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (fixtures / name).write_text(text, encoding="utf-8")
        print(f"recorded {len(files)} files into {fixtures}")
        return 0
    differences = [name for name, text in files.items()
                   if not (fixtures / name).is_file() or (fixtures / name).read_text(encoding="utf-8") != text]
    extra = sorted(p.name for p in fixtures.iterdir() if p.is_file() and p.name not in files and p.name != "RECORDING.md")
    for name in differences:
        print(f"DIFFERS: {name}")
    for name in extra:
        print(f"UNEXPECTED: {name}")
    print("compare ok" if not differences and not extra else "compare FAILED")
    return 0 if not differences and not extra else 1


if __name__ == "__main__":
    raise SystemExit(main())
