"""Luca's tracking PD equations from mission_controller.py, moved into one function that the observer calls."""

import math


def tracking_velocity(control, errors, previous_errors, dt):
    """Return body-forward velocity, body-down velocity and yaw rate after Luca's limits."""
    e_x, e_y, e_dist = errors
    if 0 < dt < control.max_derivative_dt:
        dx, dy, dd = ((now - before) / dt for now, before in zip(errors, previous_errors))
    else:
        dx = dy = dd = 0.0

    yaw = control.k_p_yaw * e_x + control.k_d_yaw * dx
    vz = control.k_p_vz * e_y + control.k_d_vz * dy
    vx_request = control.k_p_vx * e_dist + control.k_d_vx * dd
    if abs(e_x) < control.yaw_deadzone:
        yaw = 0.0
    if abs(e_y) < control.vz_deadzone:
        vz = 0.0
    if abs(e_dist) < control.dist_deadzone:
        vx_request = 0.0

    e_mag = min(1.0, math.sqrt(e_x**2 + e_y**2))
    e_scaled = min(1.0, e_mag / control.r_stop)
    vx_limit = 0.0 if e_scaled >= 1.0 else control.max_vx * (1 - e_scaled**2)
    vx = min(vx_request, vx_limit) if vx_request > 0 else max(vx_request, -vx_limit)
    vz = max(min(vz, control.max_vz), -control.max_vz)
    yaw = max(min(yaw, control.max_yaw_rate), -control.max_yaw_rate)
    return vx, vz, yaw
