"""MAVLink link to the Pixhawk on the serial port.

A thread reads the telemetry and keeps the newest message of each type that we use.
The same port is used for sending: our heartbeat once a second, and the GUIDED targets
(a heading for the panorama, forward speed + yaw rate for tracking).
"""

import math
import threading
import time

import serial

from guided import HoverHandover


FRESH_S = 3.0  # a message older than this is treated as missing
GPS_FIX = ("No GPS", "No fix", "2D", "3D", "DGPS", "RTK float", "RTK fixed", "Static", "PPP")


def coordinates(lat, lon):
    """MAVLink degE7 integers to degrees. None if they are out of range."""
    if -900000000 <= lat <= 900000000 and -1800000000 <= lon <= 1800000000:
        return lat / 1e7, lon / 1e7
    return None


def horizontal_distance(a, b):
    # haversine, 12742000 m is the diameter of the earth
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    h = math.sin((lat2 - lat1) / 2) ** 2
    h += math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 12742000 * math.asin(math.sqrt(min(1.0, h)))


class Telemetry:
    def __init__(self, source, baud=57600, system_id=1):
        self.source = str(source)
        self.baud = baud
        self.system_id = system_id  # system id of the aircraft
        if not 1 <= system_id <= 255 or baud <= 0:
            raise ValueError("Use a system ID from 1 to 255 and a positive serial baud.")
        if not self.source.startswith("/dev/"):
            raise ValueError("Select a dedicated /dev/ serial port.")
        self.port = None  # open serial port, None while it is not connected
        self.handover = HoverHandover()
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.error = None
        self.recorder = None
        self.recording_error = None
        self._reset()

    def _reset(self):
        """Forget everything we know about the aircraft (link lost or it restarted)."""
        self.last_sent = None
        self.commanded = None  # (vx, yaw_rate) of the last tracking command
        self.handover.reset()
        self.messages = {}  # message type -> (receive time, message)
        self.home = None
        self.guided_since = None
        self.guided_alt = None
        self.airborne_since = None
        self.rc_failsafe = None
        self.ekf_failsafe = None

    def start(self):
        if self.thread is not None:
            return
        from pymavlink import mavutil
        from pymavlink.dialects.v20 import ardupilotmega

        self.mav = ardupilotmega
        self.encoder = self.mav.MAVLink(None, srcSystem=self.system_id,
                                        srcComponent=self.mav.MAV_COMP_ID_ONBOARD_COMPUTER)
        self.mode_name = mavutil.mode_string_v10
        self.copter_types = {self.mav.MAV_TYPE_HEXAROTOR, self.mav.MAV_TYPE_QUADROTOR,
                             self.mav.MAV_TYPE_TRICOPTER, self.mav.MAV_TYPE_OCTOROTOR,
                             self.mav.MAV_TYPE_HELICOPTER, self.mav.MAV_TYPE_COAXIAL,
                             self.mav.MAV_TYPE_DODECAROTOR, self.mav.MAV_TYPE_DECAROTOR}
        self.stopping.clear()
        ready = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(ready,), name="telemetry", daemon=True)
        self.thread.start()
        ready.wait(2)  # give the port a moment to open, so the first status already has data

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None
        with self.lock:
            self._reset()
            self.error = None

    def _run(self, ready):
        while not self.stopping.is_set():
            try:
                # 8N1 without flow control is the pyserial default.
                # timeout=0.25 so the loop comes around often enough for the heartbeat.
                # exclusive: a second program opening the port the same way gets an error.
                with serial.Serial(self.source, self.baud, timeout=0.25, write_timeout=1, exclusive=True) as port:
                    try:
                        with self.lock:
                            self.port = port
                        self._receive(port, ready)
                    finally:
                        with self.lock:
                            self.port = None
                            self._reset()
            except (OSError, ValueError) as error:
                # cable unplugged etc. Show the error and try again in 2 s
                with self.lock:
                    self.error = str(error)
                    self._reset()
                ready.set()
                self.stopping.wait(2)

    def _receive(self, port, ready):
        parser = self.mav.MAVLink(None)
        parser.robust_parsing = True
        with self.lock:
            self.error = None
        ready.set()
        next_heartbeat = time.monotonic()
        while not self.stopping.is_set():
            now = time.monotonic()
            if now >= next_heartbeat:
                with self.lock:
                    heartbeat = self.encoder.heartbeat_encode(
                        type=self.mav.MAV_TYPE_ONBOARD_CONTROLLER, autopilot=self.mav.MAV_AUTOPILOT_INVALID,
                        base_mode=0, custom_mode=0, system_status=self.mav.MAV_STATE_UNINIT)
                    port.write(self._pack(heartbeat))
                    next_heartbeat = now + 1.0
            # read what is there, or wait (max 0.25 s) for the next byte
            chunk = port.read(port.in_waiting or 1)
            if not chunk:
                continue
            received_at = time.monotonic()
            try:
                messages = parser.parse_buffer(chunk) or []
            except self.mav.MAVError:
                # garbage on the line, start with a clean parser
                parser = self.mav.MAVLink(None)
                parser.robust_parsing = True
                continue
            with self.lock:
                for message in messages:
                    now = time.monotonic()
                    self._accept(message, now, received_at)
                    self.handover.update(self._snapshot(now), now)

    # ---- sending (call these with self.lock held) ----

    def send_panorama(self, now, reference, heading):
        """Hold the handover position and altitude and turn to `heading` (degrees)."""
        if reference is None or reference != self.handover.reference:
            raise OSError("Pilot handover expired")
        lat, lon, altitude = reference
        m = self.mav
        # use position and yaw, ignore velocity, acceleration and yaw rate
        mask = (m.POSITION_TARGET_TYPEMASK_VX_IGNORE | m.POSITION_TARGET_TYPEMASK_VY_IGNORE
                | m.POSITION_TARGET_TYPEMASK_VZ_IGNORE | m.POSITION_TARGET_TYPEMASK_AX_IGNORE
                | m.POSITION_TARGET_TYPEMASK_AY_IGNORE | m.POSITION_TARGET_TYPEMASK_AZ_IGNORE
                | m.POSITION_TARGET_TYPEMASK_YAW_RATE_IGNORE)
        message = self.encoder.set_position_target_global_int_encode(
            int(now*1000) % 2**32, self.system_id, 1, m.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, mask,
            round(lat*1e7), round(lon*1e7), altitude, 0, 0, 0, 0, 0, 0, math.radians(heading), 0)
        self._write(message, now, "Panorama serial write did not complete")

    def send_guidance(self, now, vx, yaw_rate):
        """Forward speed (m/s) and yaw rate (rad/s) in the body frame, the same message as Luca's send_velocity.

        ArduCopter only takes velocity + yaw rate in SET_POSITION_TARGET_LOCAL_NED (84).
        With the GLOBAL_INT message (86) this type mask is rejected.
        """
        m = self.mav
        # use velocity and yaw rate, ignore position, acceleration and yaw
        mask = (m.POSITION_TARGET_TYPEMASK_X_IGNORE | m.POSITION_TARGET_TYPEMASK_Y_IGNORE
                | m.POSITION_TARGET_TYPEMASK_Z_IGNORE | m.POSITION_TARGET_TYPEMASK_AX_IGNORE
                | m.POSITION_TARGET_TYPEMASK_AY_IGNORE | m.POSITION_TARGET_TYPEMASK_AZ_IGNORE
                | m.POSITION_TARGET_TYPEMASK_YAW_IGNORE)
        message = self.encoder.set_position_target_local_ned_encode(
            int(now*1000) % 2**32, self.system_id, 1, m.MAV_FRAME_BODY_NED, mask,
            0, 0, 0, vx, 0, 0, 0, 0, 0, 0, yaw_rate)
        self._write(message, now, "Guidance serial write did not complete")
        self.commanded = (vx, yaw_rate)

    def _pack(self, message):
        # the encoder only counts the sequence number in its own send(), so do it here
        packet = message.pack(self.encoder)
        self.encoder.seq = (self.encoder.seq + 1) % 256
        return packet

    def _write(self, message, now, failure):
        packet = self._pack(message)
        if self.port is None:
            raise OSError(failure)
        self.port.write(packet)  # a failed write raises SerialException, which is an OSError
        self.last_sent = now

    # ---- receiving ----

    def _record(self, msg, received_at, accepted_heartbeat, previous):
        if msg.get_msgId() not in self.mav.mavlink_map:
            return  # BAD_DATA or unknown message
        try:
            payload = msg.to_dict()
            del payload["mavpackettype"]  # has its own column in the csv
            self.recorder.telemetry(received_at, msg.get_srcSystem(), msg.get_srcComponent(),
                                    msg.get_seq(), msg.get_type(), payload)
            if accepted_heartbeat:
                old_mode = None
                if previous is not None:
                    old_mode = self.mode_name(previous[1])
                mode = self.mode_name(msg)
                if old_mode != mode:
                    self.recorder.event("flight_mode_changed", at=received_at, previous_mode=old_mode, mode=mode)
        except Exception as error:
            # recording must never break the telemetry
            self.recording_error = str(error)

    def _accept(self, msg, now, received_at):
        # only the autopilot itself, not the gimbal or the ground station
        if msg.get_srcSystem() != self.system_id or msg.get_srcComponent() != self.mav.MAV_COMP_ID_AUTOPILOT1:
            return
        kind = msg.get_type()
        heartbeat = self.messages.get("HEARTBEAT")
        link_alive = heartbeat is not None and now - heartbeat[0] < FRESH_S
        accepted_heartbeat = (kind == "HEARTBEAT" and msg.autopilot == self.mav.MAV_AUTOPILOT_ARDUPILOTMEGA
                              and msg.type in self.copter_types)
        if self.recorder is not None:
            self._record(msg, received_at, accepted_heartbeat, heartbeat if link_alive else None)

        if kind == "HEARTBEAT":
            if not accepted_heartbeat:
                return
            if not link_alive:
                self._reset()  # first heartbeat (again), old data may be from before a reboot
            elif self.mode_name(msg) != self.mode_name(heartbeat[1]):
                # mode changed. Remember when GUIDED started to pick up the altitude at that moment
                self.guided_since = now if self.mode_name(msg) == "GUIDED" else None
                self.guided_alt = None
        elif not link_alive:
            return  # nothing is used before the first heartbeat
        elif kind == "HOME_POSITION":
            self.home = coordinates(msg.latitude, msg.longitude)
            return
        elif kind == "GLOBAL_POSITION_INT":
            if self.guided_since is not None and now - self.guided_since <= 1:
                self.guided_alt = msg.relative_alt / 1000
                self.guided_since = None
        elif kind == "EXTENDED_SYS_STATE":
            # landed_state: 0 undefined, 1 on ground, 2 in air, 3 takeoff, 4 landing
            prior = self.messages.get(kind)
            if prior is None or now - prior[0] >= FRESH_S or msg.landed_state in (0, 1):
                self.airborne_since = None
            elif prior[1].landed_state == 1 and msg.landed_state in (2, 3):
                self.airborne_since = now
        elif kind == "STATUSTEXT":
            # the failsafes are only announced as text
            if msg.text == "Radio Failsafe Cleared":
                self.rc_failsafe = False
            elif msg.text == "Radio Failsafe" or msg.text.startswith("Radio Failsafe - "):
                self.rc_failsafe = True
            elif msg.text == "EKF Failsafe Cleared":
                self.ekf_failsafe = False
            elif msg.text.startswith("EKF Failsafe:"):
                self.ekf_failsafe = True
            return
        elif kind == "BATTERY_STATUS":
            if msg.id != 0:
                return  # only the main battery
        elif kind not in ("ATTITUDE", "GPS_RAW_INT", "SYS_STATUS"):
            return
        self.messages[kind] = (now, msg)

    def heading_at(self, received_at):
        """Heading for a camera frame received at this time: (degrees, time of the sample) or (None, None)."""
        with self.lock:
            heartbeat = self.messages.get("HEARTBEAT")
            position = self.messages.get("GLOBAL_POSITION_INT")
            for sample in (heartbeat, position):
                if sample is None or not 0 <= received_at - sample[0] < FRESH_S:
                    return None, None
            stamp, message = position
            if message.hdg >= 36000:  # centidegrees, 65535 = unknown
                return None, None
            return message.hdg / 100, stamp

    def snapshot(self):
        with self.lock:
            return self._snapshot(time.monotonic())

    def _fresh(self, kind, now):
        entry = self.messages.get(kind)
        if entry is not None and now - entry[0] < FRESH_S:
            return entry[1]
        return None

    def _snapshot(self, now):
        """All telemetry values for the dashboard and the handover check, as a dict."""
        heartbeat = self.messages.get("HEARTBEAT")
        age = now - heartbeat[0] if heartbeat else None
        commanded = None
        if self.last_sent is not None and now-self.last_sent < 1:
            commanded = self.commanded
        values = dict(heartbeat_age_s=age, sending=commanded is not None,
                      vx_m_s=None if commanded is None else commanded[0],
                      yaw_rate_deg_s=None if commanded is None else math.degrees(commanded[1]),
                      error=self.error)
        if self.recording_error is not None:
            values["recording_error"] = self.recording_error
        if age is None:
            return values

        values.update(rc_failsafe=self.rc_failsafe, position_unhealthy=self.ekf_failsafe)
        # The low battery warning should stay visible after the link is lost, if it was
        # the last thing we heard.
        battery_report = self.messages.get("BATTERY_STATUS")
        if battery_report:
            received, battery = battery_report
            fresh_battery = now - received < FRESH_S
            last_at_link_loss = age >= FRESH_S and abs(heartbeat[0] - received) < FRESH_S
            # charge_state: 1 ok, 2 low, 3 critical, 4 emergency, 7 charging
            if fresh_battery and age < FRESH_S and battery.charge_state in (1, 7):
                values["battery_low"] = False
            elif battery.charge_state in (2, 3, 4) and (fresh_battery or last_at_link_loss):
                values["battery_low"] = True
        if age >= FRESH_S:
            return values

        hb = heartbeat[1]
        # system_status 5..8 = critical, emergency, poweroff, flight termination
        values.update(mode=self.mode_name(hb), armed=bool(hb.base_mode & self.mav.MAV_MODE_FLAG_SAFETY_ARMED),
                      critical=hb.system_status in (5, 6, 7, 8),
                      guided_alt_m=self.guided_alt)

        position = self._fresh("GLOBAL_POSITION_INT", now)
        if position:
            values["position_received_at"] = self.messages["GLOBAL_POSITION_INT"][0]
            values["position_deg"] = coordinates(position.lat, position.lon)
            values.update(alt_home_m=position.relative_alt / 1000, climb_m_s=-position.vz / 100,
                          ground_speed_m_s=math.hypot(position.vx, position.vy) / 100,
                          heading_deg=position.hdg / 100 if position.hdg < 36000 else None)

        gps = self._fresh("GPS_RAW_INT", now)
        if gps:
            has_fix_name = gps.fix_type < len(GPS_FIX)
            values["gps_fix"] = GPS_FIX[gps.fix_type] if has_fix_name else None
            values["satellites"] = gps.satellites_visible if gps.satellites_visible != 255 else None
            point = None
            if has_fix_name and gps.fix_type >= 2:  # 2D fix or better
                point = coordinates(gps.lat, gps.lon)
            if point:
                values.update(lat_deg=point[0], lon_deg=point[1], gps_age_s=now - self.messages["GPS_RAW_INT"][0])
                if self.home:
                    values["distance_home_m"] = horizontal_distance(point, self.home)

        attitude = self._fresh("ATTITUDE", now)
        if attitude:
            if math.isfinite(attitude.roll):
                values["roll_deg"] = math.degrees(attitude.roll)
            if math.isfinite(attitude.pitch):
                values["pitch_deg"] = math.degrees(attitude.pitch)

        status = self._fresh("SYS_STATUS", now)
        if status:
            rc_bit = self.mav.MAV_SYS_STATUS_SENSOR_RC_RECEIVER
            if status.onboard_control_sensors_present & status.onboard_control_sensors_enabled & rc_bit:
                healthy = status.onboard_control_sensors_health & rc_bit
                values["rc_link"] = "Healthy" if healthy else "Unhealthy"
            # 65535 and -1 mean "not measured"
            if status.voltage_battery != 65535:
                values["voltage_v"] = status.voltage_battery / 1000
            if status.current_battery != -1:
                values["current_a"] = status.current_battery / 100
            if 0 <= status.battery_remaining <= 100:
                values["charge_pct"] = status.battery_remaining

        # BATTERY_STATUS comes after SYS_STATUS, so its values win if both are there
        battery = self._fresh("BATTERY_STATUS", now)
        if battery:
            # voltages[] has one entry per cell (some packs report the whole pack in the first one), 65535 = unused
            cells = [v for v in battery.voltages if v != 65535]
            if cells:
                if len(cells) == 10:
                    cells.extend(v for v in battery.voltages_ext if v not in (0, 65535))
                values["voltage_v"] = sum(cells) / 1000
            if battery.current_battery != -1:
                values["current_a"] = battery.current_battery / 100
            if 0 <= battery.battery_remaining <= 100:
                values["charge_pct"] = battery.battery_remaining

        landed = self._fresh("EXTENDED_SYS_STATE", now)
        if landed:
            if landed.landed_state in (2, 3, 4) and self.airborne_since is not None:
                values["airborne_s"] = now - self.airborne_since
            elif landed.landed_state == 1:
                values["airborne_s"] = 0
        return values
