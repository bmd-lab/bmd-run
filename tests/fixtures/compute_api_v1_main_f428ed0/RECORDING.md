# BMD Compute machine API v1: bmd-compute main f428ed0 fixtures

Source: bmd-compute `f428ed065a42cd2037de94f46f590de4495debcb` (main; commit
dated 8 Dec 2026), recorded 12 Dec 2026, to check that bmd-run parses current
Compute: automatic SOC sends a non-collinear `MAGMOM` (one 3-vector per site), and a method
consideration can carry `selection_state: "unsupported_for_workflow"`. Kept
apart from the other sets, which stay pinned to their own commits.

Structures are Compute's own test structures, read from that checkout (not
imported) by the recorder: `Si.POSCAR` and `NiO.POSCAR` are `SI_POSCAR` and
`NIO_POSCAR` from `tests/test_input_reference_contract.py`; `Bi2Se3.POSCAR` is
`BI2SE3_POSCAR` from `tests/test_automatic_soc.py`.

| File | Request |
|---|---|
| `plan_si_poscar_relaxed_energy.json` | Si, `relaxed_energy`, automatic resources |
| `plan_nio_poscar_relaxed_energy.json` | NiO, `relaxed_energy` (automatic DFT+U and spin, collinear `MAGMOM`) |
| `plan_bi2se3_poscar_energy_only.json` | Bi2Se3, `energy_only` (automatic SOC + dispersion, non-collinear `MAGMOM`) |
| `plan_bi2se3_poscar_relaxed_energy.json` | Bi2Se3, `relaxed_energy` (SOC on the final static stage) |
| `plan_bi2se3_poscar_electronic_dos.json` | Bi2Se3, `electronic_dos` (`soc.heavy_elements` is `unsupported_for_workflow`) |
| `plan_si_poscar_electronic_band_structure.json` | Si, `electronic_band_structure` (line-mode k-points) |
| `plan_si_relaxed_energy_manual.json` | Si, `relaxed_energy`, 48 CPUs, 64 GB, 12:00:00 |
| `plan_si_custom_pbe_relax_hse06_static.json` | Si, Custom PBE relax -> HSE06 static |
| `attempt_{prepare,get_prepared,submit,get_submitted}_si_relaxed_energy.json`, `attempt_get_completed_si_relaxed_energy.json` | one Si Relaxed Energy attempt, exactly as bmd-run sends it; the fake POWER then reports the job `COMPLETED` |
| `attempt_{prepare,get_prepared,submit,get_submitted}_bi2se3_energy_only.json` | one Bi2Se3 (automatic SOC) attempt |

Recorded in-process (Starlette `TestClient` on a loopback client address)
against Compute's FastAPI application, with Compute's own in-memory fake POWER
(`FakePower` from `tests/test_machine_api_execution.py`): no network, no SSH,
no scheduler. Tokens are generated for the run, stored only in a temporary
token file and never recorded (the recorder refuses to write any file that
contains token material). Normalisations M1/M2 (timestamps) are those of
`tests/fixtures/compute_api_v1/RECORDING.md`; everything else is Compute's JSON.

Environment (separate from bmd-run, which stays standard-library only):

    git clone https://github.com/bmd-lab/bmd-compute /tmp/bmd-compute
    git -C /tmp/bmd-compute checkout f428ed065a42cd2037de94f46f590de4495debcb
    uv venv --seed --python 3.12 /opt/bmd/compute-venv
    uv pip install --python /opt/bmd/compute-venv/bin/python fastapi uvicorn jinja2 \
        python-multipart paramiko httpx pytest \
        "bmd-agent @ git+https://github.com/bmd-lab/bmd-check@5e3a202eabd481dfb3622a9c6a84f47cd8ed4f4d" \
        -r /tmp/bmd-compute/constraints/scientific-runtime.txt

Command, from the bmd-run checkout:

    BMD_SUBMISSION_IDENTITY_SECRET=fixture-only /opt/bmd/compute-venv/bin/python \
        tools/record_machine_api_fixtures.py record-main-f428ed0 --compute-checkout /tmp/bmd-compute

`compare-main-f428ed0` re-records and compares byte for byte; it reported
`compare ok`. `MANIFEST.json` lists each file's SHA-256.
