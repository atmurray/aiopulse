# Battery Interpretation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the linear battery mapping with a 3-cell Li-ion open-circuit curve and expose the raw pack voltage.

**Architecture:** `utils.battery_from_voltage()` is a pure clamped interpolator over a 21-point per-cell resting discharge table; `response_rollerhealth` calls it and sets `Roller.battery_voltage` alongside `Roller.battery`. Spec: `docs/superpowers/specs/2026-12-21-battery-interpretation-design.md`.

**Tech Stack:** Python 3.12+, asyncio, pytest + pytest-asyncio (asyncio_mode=auto), mypy, ruff (line-length 88), black.

## Global Constraints

- Python `>=3.12`; no new dependencies beyond existing `psutil`.
- Formatting: black, `line-length = 88`; ruff rules `E,F,I,N,W,UP` (N818 ignored).
- Logs use the existing `f"{self.hub.host}:{self.name}: ..."` convention.
- `CancelledError` must never be swallowed; it propagates.
- TDD: failing test first, minimal implementation, full suite + `ruff` + `mypy` green at each task end.
- Artifact hygiene: artifacts state the physics plainly; no provenance references.

---

## File Structure

| File | Responsibility |
|---|---|
| `aiopulse/utils.py` (modify) | `LIPO_CELLS`, `LIPO_OCV`, `battery_from_voltage()` |
| `aiopulse/hub.py` (modify) | `response_rollerhealth` uses the curve, stores `battery_voltage` |
| `aiopulse/roller.py` (modify) | `Roller.battery_voltage: float | None` |
| `tests/test_utils.py` (modify) | Curve unit tests |
| `tests/test_hub.py`, `tests/test_roller.py` (modify) | Updated integration assertions |
| `CHANGELOG.md` (modify) | `[Unreleased]` entries |

---

### Task 1: Open-circuit battery curve

**Files:**
- Modify: `aiopulse/utils.py` (after `frame_length`, end of file)
- Modify: `aiopulse/hub.py` (`response_rollerhealth` ~line 575-585)
- Modify: `aiopulse/roller.py` (`__init__` ~line 46)
- Test: `tests/test_utils.py`, `tests/test_hub.py`, `tests/test_roller.py`
- Modify: `CHANGELOG.md`

**Interfaces:**
- Consumes: `utils.unpack_int` (unchanged); existing `Roller.battery: int | None`.
- Produces: `utils.LIPO_CELLS: int = 3`; `utils.LIPO_OCV: tuple[tuple[float, int], ...]` (descending, volts-per-cell → percent); `utils.battery_from_voltage(voltage: float) -> int`; `Roller.battery_voltage: float | None`.

- [ ] **Step 1: Create the work branch**

```bash
git checkout -b fix/battery-interpretation
```

- [ ] **Step 2: Write the failing curve tests**

Add to `tests/test_utils.py` (imports already include the needed names — add `battery_from_voltage` to the `from aiopulse.utils import (...)` list):

```python
class TestBatteryFromVoltage:
    def test_knots_map_exactly(self):
        assert battery_from_voltage(12.60) == 100
        assert battery_from_voltage(11.52) == 50
        assert battery_from_voltage(9.90) == 0

    def test_midpoint_interpolation(self):
        assert battery_from_voltage(12.30) == 88

    def test_clamps(self):
        assert battery_from_voltage(13.5) == 100
        assert battery_from_voltage(9.0) == 0
```

(12.60 = 4.20/cell ceiling; 11.52 = 3.84/cell knot → 50; 9.90 = 3.30/cell floor; 12.30 = 4.10/cell between (4.11, 90) and (4.08, 85) → 85 + 0.02·5/0.03 = 88.33 → 88.)

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python -m pytest tests/test_utils.py -v`
Expected: FAIL — `ImportError: cannot import name 'battery_from_voltage'` (or `AttributeError`).

- [ ] **Step 4: Implement the curve**

At the end of `aiopulse/utils.py`, add:

```python
LIPO_CELLS = 3
LIPO_OCV: tuple[tuple[float, int], ...] = (
    (4.20, 100),
    (4.15, 95),
    (4.11, 90),
    (4.08, 85),
    (4.02, 80),
    (3.98, 75),
    (3.95, 70),
    (3.91, 65),
    (3.87, 60),
    (3.85, 55),
    (3.84, 50),
    (3.82, 45),
    (3.80, 40),
    (3.78, 35),
    (3.76, 30),
    (3.74, 25),
    (3.72, 20),
    (3.70, 15),
    (3.68, 10),
    (3.60, 5),
    (3.30, 0),
)


def battery_from_voltage(voltage: float) -> int:
    """State-of-charge percent for a pack voltage (open-circuit model).

    Interpolates linearly over a standard 3-cell Li-ion resting
    discharge curve; values outside the table clamp to 0/100.

    Args:
        voltage: Pack voltage in volts.

    Returns:
        Charge percentage 0-100.
    """
    cell = voltage / LIPO_CELLS
    if cell >= LIPO_OCV[0][0]:
        return 100
    if cell <= LIPO_OCV[-1][0]:
        return 0
    for (high_v, high_p), (low_v, low_p) in zip(LIPO_OCV, LIPO_OCV[1:]):
        if cell >= low_v:
            percent = low_p + (cell - low_v) * (high_p - low_p) / (high_v - low_v)
            return round(percent)
    return 0
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python -m pytest tests/test_utils.py -v`
Expected: PASS (3 new tests green).

- [ ] **Step 6: Write the failing integration assertions**

In `tests/test_hub.py::test_response_rollerhealth`, replace `assert roller_mock.battery == 19` with:

```python
        assert roller_mock.battery == 1
        assert roller_mock.battery_voltage == 10.0
```

In `tests/test_roller.py::test_get_health_two_cycles_full_protocol`, replace `assert roller.battery == 19` with:

```python
        assert roller.battery == 1
        assert roller.battery_voltage == 10.0
```

(The fixture charge bytes are `0x0a 0x00` = 10.0 V = 3.333 V/cell → 0 + (3.333−3.30)·5/(3.60−3.30) = 0.56 → round → 1.)

- [ ] **Step 7: Run the tests to verify they fail**

Run: `python -m pytest tests/test_hub.py::TestHubResponseHandlers::test_response_rollerhealth tests/test_roller.py::TestRollerHealthIntegration::test_get_health_two_cycles_full_protocol -q --tb=line`
Expected: FAIL — `battery == 19` computed by the old linear map (assert wants 1) and no `battery_voltage` attribute set.

- [ ] **Step 8: Implement the wiring**

In `aiopulse/roller.py` `__init__`, immediately after `self.battery: int | None = None` add:

```python
        self.battery_voltage: float | None = None
```

In `aiopulse/hub.py` `response_rollerhealth`, replace:

```python
        charge: float = charge_int + charge_fraction / 256.0
        roller_battery = round(
            min(100, max(0, 100.0 * (charge - 9.45) / (12.375 - 9.45)))
        )
```

with:

```python
        charge: float = charge_int + charge_fraction / 256.0
        roller_battery = utils.battery_from_voltage(charge)
```

and inside the `if roller_id in self.rollers:` block, before `self.rollers[roller_id].battery = roller_battery`, add:

```python
            self.rollers[roller_id].battery_voltage = charge
```

- [ ] **Step 9: Run the tests to verify they pass**

Run: `python -m pytest tests/ -q`
Expected: PASS (full suite green).

- [ ] **Step 10: Lint and typecheck**

Run: `python -m ruff check aiopulse tests && python -m mypy aiopulse`
Expected: no errors.

- [ ] **Step 11: Add the CHANGELOG entries**

In `CHANGELOG.md`'s `[Unreleased]` section:

```markdown
### Added
- `Roller.battery_voltage` exposes the measured pack voltage alongside the percent
- Health responses are matched to their request by the echoed sequence number; a late answer to a previous request no longer satisfies the next check

### Changed
- Battery percent is modelled on a 3-cell Li-ion open-circuit discharge curve (previously a linear 9.45-12.375 V mapping)
```

(merge with the existing `[Unreleased]` Added bullet — keep both; only the `battery_voltage` bullet and the Changed bullet are new.)

- [ ] **Step 12: Commit**

```bash
git add aiopulse/utils.py aiopulse/hub.py aiopulse/roller.py tests/test_utils.py tests/test_hub.py tests/test_roller.py CHANGELOG.md
git commit -m "fix: model battery percent on a li-ion discharge curve"
```

---

## Self-Review Notes

- Spec coverage: §1 curve → Steps 2-5; §2 surface → Steps 6-8; testing 1-5 → Steps 2/6/9/10; hygiene → constraints; delivery → Steps 1/11/12.
- Type consistency: `battery_from_voltage(voltage: float) -> int` identical in Steps 2/4/8; `battery_voltage: float | None` identical in Step 8 and the assertions in Step 6; `LIPO_OCV` naming consistent.
- Value checks (independently recomputed): 12.30 → 88.33 → 88 ✓; 11.52 → knot 50 ✓; 10.0 V → 0.56 → 1 ✓; 12.60 → 100 ✓; 9.90 → 0 ✓.
