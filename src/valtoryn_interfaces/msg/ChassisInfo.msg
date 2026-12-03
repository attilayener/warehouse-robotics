# Static chassis descriptor published once at bring-up (HA-2).
# Carries the kinematics identity and hard limits that the chassis contract
# (HARDWARE_ABSTRACTION.md section 3) declares above ros2_control.
# Status: proposed interface — Phase 5.

string kinematics_type      # open/extensible enum: DIFFERENTIAL, OMNIDIRECTIONAL,
                            # ACKERMANN, TRICYCLE, SWERVE, ...
float64 wheel_radius        # metres, SI per REP-103
float64 wheel_separation    # metres, SI; 0 for non-differential kinematics
float64 max_linear_velocity # m/s hard limit enforced by controllers
float64 max_angular_velocity# rad/s hard limit enforced by controllers
string calibration_version  # parameter-registry calibration set in force
string robot_uid            # unique robot identity for this chassis instance
