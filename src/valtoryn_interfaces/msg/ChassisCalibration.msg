# Result of a commissioning calibration routine (HA-2, Phase 5).
# Produced by tools/umbmark.py and tools/allan_variance.py; consumed by the
# parameter registry and by sim/reality parity checks.
# Status: proposed interface — Phase 5.

builtin_interfaces/Time stamp
string method               # e.g. "UMBmark", "AllanVariance", "factory"
string target               # what was calibrated: "odom", "imu", "drive"
string calibration_id       # links to parameter-registry entry
float64 kx                  # UMBmark systematic error: distance scale (1.0 = ideal)
float64 ky                  # UMBmark systematic error: lateral scale
float64 a                   # UMBmark systematic error: angular scale
float64 bias_instability    # Allan variance bias instability (units of target)
float64 random_walk         # Allan variance random-walk coefficient
string notes                # free-text provenance (operator, date, rig)
