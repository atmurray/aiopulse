# Battery Interpretation — Design

Date: 2026-12-21

## Problem

`response_rollerhealth` converts the reported pack voltage to percent with a
linear map over 9.45–12.375 V. Li-ion discharge curves are flat through the
mid-range, so the linear map misstates state-of-charge where it matters:
12.0 V reads ~87% when a 3-cell pack there is really ~60–70%. The raw
measurement is also not exposed — consumers cannot apply their own model.

The wire field itself is well understood: two bytes decode to a float in
volts (live samples 12.625 and 11.39 V — textbook 3-cell Li-ion), with
1/256 V resolution.

## Design

### 1. Open-circuit curve

A pure function in `aiopulse/utils.py`:

```python
LIPO_CELLS = 3
LIPO_OCV: tuple[tuple[float, int], ...] = (
    (4.20, 100), (4.15, 95), (4.11, 90), (4.08, 85), (4.02, 80),
    (3.98, 75), (3.95, 70), (3.91, 65), (3.87, 60), (3.85, 55),
    (3.84, 50), (3.82, 45), (3.80, 40), (3.78, 35), (3.76, 30),
    (3.74, 25), (3.72, 20), (3.70, 15), (3.68, 10), (3.60, 5),
    (3.30, 0),
)

def battery_from_voltage(voltage: float) -> int:
    """State-of-charge percent for a pack voltage (open-circuit model)."""
```

The table is a standard 3-cell Li-ion resting discharge curve (volts per
cell, percent). `battery_from_voltage` divides the pack voltage by
`LIPO_CELLS`, clamps at/below the floor knot to 0 and at/above the ceiling
knot to 100, and linearly interpolates between the two bracketing knots,
rounded to an int. Health checks run while blinds are idle, so a resting
model fits the measurement.

### 2. Consumer surface

`response_rollerhealth` keeps decoding `charge = charge_int +
charge_fraction / 256.0` (volts) and sets two fields:

- `Roller.battery_voltage: float | None` — new, the raw pack voltage
  (`None` until the first health response).
- `Roller.battery = utils.battery_from_voltage(charge)`.

The old inline constants (9.45 / 12.375) disappear.

## Error handling

No new failure modes: the conversion is total (clamped), voltage decode is
unchanged, and `None` covers "no measurement yet".

## Testing

1. Table knots map exactly: `12.60 → 100`, `11.52 → 50` (3.84/cell),
   `9.90 → 0`.
2. Mid-segment interpolation pinned: `12.30 → 88` (between 12.24→85 and
   12.33→90).
3. Clamps: `13.5 → 100`, `9.0 → 0`.
4. Integration: the 10.0 V fixture sample now yields `battery == 1` (was 19
   under the linear map) and `battery_voltage == 10.0` — assertions updated
   in `tests/test_hub.py` and `tests/test_roller.py`.
5. Full suite + `ruff` + `mypy` green.

## Artifact hygiene

All artifacts state the physics plainly (3-cell Li-ion open-circuit model);
no provenance references.

## Delivery

Branch `fix/battery-interpretation` off `develop`; CHANGELOG `[Unreleased]`
entries (Added: `battery_voltage`; Changed: percent modelled on an
open-circuit discharge curve).
