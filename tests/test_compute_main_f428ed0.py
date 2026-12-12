"""Compatibility with BMD Compute main at f428ed0 (machine API v1).

Every fixture in ``tests/fixtures/compute_api_v1_main_f428ed0`` is Compute's own
response, recorded in-process from bmd-compute f428ed0 (see its RECORDING.md).
Two things changed for Runner since the e3fbb3b pin:

* with automatic SOC (heavy elements, e.g. Bi2Se3) Compute sends the
  non-collinear ``MAGMOM`` as one 3-vector per site, which Runner used to refuse;
* ``selection_state`` can be ``unsupported_for_workflow``.

Nothing contacts a live VM or POWER.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import unittest

from _api_support import _custom_canonical, canonical
from _support import ROOT, TOKEN_RE, schema_errors
from test_run_command import RunBase

from bmd_run import machine, machine_output
from bmd_run.errors import UnexpectedResponse

FIXTURES = ROOT / "tests" / "fixtures" / "compute_api_v1_main_f428ed0"
COMPUTE_COMMIT = "f428ed065a42cd2037de94f46f590de4495debcb"
SCHEMAS = ROOT / "src" / "bmd_run" / "schemas"
MACHINE_SCHEMA = json.loads((SCHEMAS / "machine-output-v1.schema.json").read_text(encoding="utf-8"))
RUN_SCHEMA = json.loads((SCHEMAS / "run-output-v1.schema.json").read_text(encoding="utf-8"))


def case(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


PLANS = sorted(p.stem for p in FIXTURES.glob("plan_*.json"))
ATTEMPTS = sorted(p.stem for p in FIXTURES.glob("attempt_*.json"))
BI_ENERGY = case("plan_bi2se3_poscar_energy_only")


def project(recorded, body=None):
    return machine.project_plan(body if body is not None else recorded["response"]["body"],
                                recorded["request"]["body"])


def magmom(recorded, stage=0):
    return recorded["response"]["body"]["scientific_inputs"]["stages"][stage]["incar"]["settings"]["MAGMOM"]


def projected_magmom(plan, stage=0):
    tags = plan["scientific_inputs"]["stages"][stage]["incar"]["tags"]
    return [t["value"] for t in tags if t["tag"] == "MAGMOM"]


def documents(plan, request_body, file_name):
    machine_document = machine_output.envelope(command="plan", api_url=None, request=None, result=plan, error=None)
    request = {**machine.request_summary(request_body),
               "structure_source": {"file_name": file_name, "sha256": "0" * 64, "format": "poscar"}}
    run_document = machine_output.run_envelope(
        api_url=None, request=request, progress={"stage": "plan", "plan": plan, "attempt_id": None}, error=None)
    return machine_document, run_document


class Provenance(unittest.TestCase):
    def test_manifest_matches_the_committed_fixtures(self):
        manifest = json.loads((FIXTURES / "MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["compute_commit"], COMPUTE_COMMIT)
        on_disk = {p.name for p in FIXTURES.iterdir()} - {"MANIFEST.json", "RECORDING.md"}
        self.assertEqual(set(manifest["files"]), on_disk)
        for name, digest in manifest["files"].items():
            data = (FIXTURES / name).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest, name)
            self.assertIsNone(TOKEN_RE.search(data.decode("utf-8")), name)

    def test_the_required_cases_are_present(self):
        for name in ("plan_si_poscar_relaxed_energy", "plan_nio_poscar_relaxed_energy",
                     "plan_bi2se3_poscar_energy_only", "plan_si_poscar_electronic_band_structure",
                     "plan_si_relaxed_energy_manual"):
            self.assertIn(name, PLANS)
        for name in PLANS + ATTEMPTS:
            self.assertEqual(case(name)["response"]["status"], 200, name)


class Plans(unittest.TestCase):
    def test_every_recorded_plan_is_projected_and_its_outputs_match_the_schemas(self):
        for name in PLANS:
            with self.subTest(name):
                recorded = case(name)
                plan = project(recorded)
                body = recorded["response"]["body"]
                self.assertEqual((plan["plan_digest"], plan["plan_digest_version"]), (body["plan_digest"], 2))
                machine_output.render_plan(plan)
                machine_output.render_run_plan(plan, "X.POSCAR")
                machine_document, run_document = documents(plan, recorded["request"]["body"], "X.POSCAR")
                self.assertEqual(schema_errors(machine_document, MACHINE_SCHEMA), [])
                self.assertEqual(schema_errors(run_document, RUN_SCHEMA), [])
                json.loads(machine_output.to_json(machine_document))

    def test_automatic_soc_non_collinear_magmom_is_carried_unchanged(self):
        for name in ("plan_bi2se3_poscar_energy_only", "plan_bi2se3_poscar_relaxed_energy"):
            with self.subTest(name):
                recorded = case(name)
                plan = project(recorded)
                soc_stages = [i for i, s in enumerate(plan["workflow"]["stages"]) if "soc" in s["modifiers"]]
                self.assertNotEqual(soc_stages, [])
                for index in soc_stages:
                    sent = magmom(recorded, index)
                    self.assertTrue(all(isinstance(v, list) and len(v) == 3 for v in sent))
                    self.assertEqual(projected_magmom(plan, index), [sent])

    def test_human_output_writes_magmom_components_in_incar_order(self):
        plan = project(BI_ENERGY)
        sent = magmom(BI_ENERGY)
        flat = " ".join(repr(float(x)) for vector in sent for x in vector)
        self.assertIn(f"MAGMOM = {flat}", machine_output.render_plan(plan))
        self.assertEqual(machine.render_incar_value([[1, 0.5, -2.0]]), "1 0.5 -2.0")
        self.assertEqual(machine.render_incar_value([0.6, 5]), "0.6 5")  # flat lists are unchanged

    def test_collinear_magmom_stays_a_flat_list(self):
        recorded = case("plan_nio_poscar_relaxed_energy")
        plan = project(recorded)
        self.assertEqual(projected_magmom(plan), [magmom(recorded)])
        self.assertTrue(all(not isinstance(v, list) for v in magmom(recorded)))

    def test_malformed_vectors_are_refused(self):
        bad_values = (
            [[0.0, 0.0]],                       # not three components
            [[0.0, 0.0, 0.0, 0.0]],
            [[0.0, 0.0, 0.0], 0.0],             # mixed vectors and scalars
            [[0.0, 0.0, "up"]],
            [[0.0, 0.0, True]],
            [[0.0, 0.0, [0.0]]],
            [[0.0, 0.0, 1e300]],
            [[0.0, 0.0, 0.0]] * 4097,           # unbounded
        )
        for value in bad_values:
            with self.subTest(value=str(value)[:40]):
                body = copy.deepcopy(BI_ENERGY["response"]["body"])
                body["scientific_inputs"]["stages"][0]["incar"]["settings"]["MAGMOM"] = value
                with self.assertRaises(UnexpectedResponse):
                    project(BI_ENERGY, body)

    def test_vectors_are_accepted_for_magmom_only(self):
        body = copy.deepcopy(BI_ENERGY["response"]["body"])
        settings = body["scientific_inputs"]["stages"][0]["incar"]["settings"]
        settings["LDAUU"] = [[0.0, 0.0, 0.0]]
        with self.assertRaises(UnexpectedResponse):
            project(BI_ENERGY, body)

    def test_unsupported_for_workflow_selection_state_is_reported(self):
        recorded = case("plan_bi2se3_poscar_electronic_dos")
        sent = [c for c in recorded["response"]["body"]["method_considerations"]["considerations"]
                if c["id"] == "soc.heavy_elements"]
        self.assertEqual([c["selection_state"] for c in sent], ["unsupported_for_workflow"])
        plan = project(recorded)
        soc = [c for c in plan["method_considerations"]["considerations"] if c["id"] == "soc.heavy_elements"]
        self.assertEqual([c["selection_state"] for c in soc], ["unsupported_for_workflow"])
        document, _ = documents(plan, recorded["request"]["body"], "Bi2Se3.POSCAR")
        self.assertEqual(schema_errors(document, MACHINE_SCHEMA), [])

    def test_schema_refuses_malformed_vectors_and_unknown_selection_states(self):
        plan = project(BI_ENERGY)
        document, _ = documents(plan, BI_ENERGY["request"]["body"], "Bi2Se3.POSCAR")
        tag = [t for t in document["result"]["scientific_inputs"]["stages"][0]["incar"]["tags"]
               if t["tag"] == "MAGMOM"][0]
        for value in ([[0.0, 0.0]], [[0.0, 0.0, 0.0, 0.0]], [[0.0, 0.0, "x"]]):
            tag["value"] = value
            self.assertNotEqual(schema_errors(document, MACHINE_SCHEMA), [], value)
        tag["value"] = []
        self.assertEqual(schema_errors(document, MACHINE_SCHEMA), [])
        document["result"]["method_considerations"]["considerations"][0]["selection_state"] = "invalid_workflow"
        self.assertNotEqual(schema_errors(document, MACHINE_SCHEMA), [])

    def test_a_plan_for_another_request_is_refused(self):
        with self.assertRaises(UnexpectedResponse):
            machine.project_plan(BI_ENERGY["response"]["body"], case("plan_si_poscar_relaxed_energy")["request"]["body"])


class Attempts(unittest.TestCase):
    def test_every_recorded_attempt_is_projected(self):
        for name in ATTEMPTS:
            with self.subTest(name):
                recorded = case(name)
                attempt_id = recorded["request"]["path"].rsplit("/", 1)[1]
                body = recorded["response"]["body"]
                expected = (recorded["request"]["body"] or {}).get("expected_plan_digest")
                attempt = machine.project_attempt(body, attempt_id=attempt_id, expected_plan_digest=expected)
                self.assertEqual((attempt["state"], attempt["plan_digest"]), (body["state"], body["plan_digest"]))
                machine_output.render_attempt(attempt)
                document = machine_output.envelope(command="status", api_url=None, request=None,
                                                   result={"attempt": attempt}, error=None)
                json.loads(machine_output.to_json(document))

    def test_attempts_keep_the_plan_digest_and_scheduler_state(self):
        plan = case("plan_bi2se3_poscar_energy_only")["response"]["body"]
        submitted = case("attempt_submit_bi2se3_energy_only")
        attempt = machine.project_attempt(submitted["response"]["body"], attempt_id=submitted["request"]["path"]
                                          .rsplit("/", 1)[1], expected_plan_digest=plan["plan_digest"])
        self.assertEqual((attempt["state"], attempt["plan_digest"]), ("submitted", plan["plan_digest"]))
        completed = case("attempt_get_completed_si_relaxed_energy")
        attempt = machine.project_attempt(completed["response"]["body"], attempt_id=completed["request"]["path"]
                                          .rsplit("/", 1)[1], expected_plan_digest=None)
        self.assertEqual((attempt["scheduler"]["state"], attempt["scheduler"]["summary"]), ("COMPLETED", "SUCCESS"))


class RunBi2Se3(RunBase):
    """``bmd-run Bi2Se3.POSCAR`` end to end against the fake Compute serving the f428ed0 plan."""

    def setUp(self):
        super().setUp()
        self.bi2se3 = self.ws.root / "Bi2Se3.POSCAR"
        shutil.copy2(FIXTURES / "Bi2Se3.POSCAR", self.bi2se3)
        with self.compute.lock:
            self.compute.plans[canonical(_custom_canonical(BI_ENERGY["request"]["body"]))] = BI_ENERGY["response"]

    def test_plan_prepare_submit_with_automatic_soc(self):
        code, out, err = self.run_cli(str(self.bi2se3), "--json")  # run_cli validates against run-output v1
        self.assertEqual(code, 0, err)
        document = json.loads(out)
        plan = document["result"]["plan"]
        self.assertEqual(plan["plan_digest"], BI_ENERGY["response"]["body"]["plan_digest"])
        self.assertEqual(projected_magmom(plan), [magmom(BI_ENERGY)])
        self.assertEqual(self.puts()[0]["expected_plan_digest"], plan["plan_digest"])
        code, out, err = self.run_cli(str(self.bi2se3))
        self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main()
