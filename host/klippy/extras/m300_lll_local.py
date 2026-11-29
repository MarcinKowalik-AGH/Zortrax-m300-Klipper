# SPDX-License-Identifier: GPL-3.0-or-later
"""LLL PLUS auxiliary Klippy instance, never the M300 toolhead planner.

A single bounded movement can be outstanding. A lost host lease stops new
movement. Default: unqualified AUTO, no startup movement, buttons diagnostic.
"""
import json
import logging
import math
from .m300_lll_policy import BIT_PINS, MODES, AUTO_MODES, MANUAL_MODES, bit, demand, bounded_step, manual_allowed

class LLLLocal:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.feed_hall = config.get("feed_hall", "PB4")
        self.center_hall = config.get("center_hall", "PB3")
        self.retract_hall = config.get("retract_hall", "PB2")
        if {self.feed_hall, self.center_hall, self.retract_hall} != {"PB2", "PB3", "PB4"}:
            raise config.error("LLL Hall assignments must be distinct PB2/PB3/PB4")
        self.auto_qualified = config.getboolean("auto_qualified", False)
        self.buttons_enabled = config.getboolean("buttons_enabled", False)
        self.feed_button = config.get("feed_button", "PB12")
        if self.feed_button not in ("PB12", "PB13"):
            raise config.error("LLL feed_button must be PB12 or PB13")
        self.buffer_active_low = config.getboolean("buffer_active_low", True)
        self.mdm_active_low = config.getboolean("mdm_active_low", False)
        self.chunk = config.getfloat("chunk_mm", 1., above=0., maxval=2.)
        self.speed = config.getfloat("speed", 5., above=0., maxval=20.)
        self.accel = config.getfloat("accel", 20., above=0., maxval=100.)
        self.max_manual = config.getfloat("max_manual_mm", 150., above=0., maxval=150.)
        self.max_correction = config.getfloat("max_correction_mm", 20., above=0., maxval=50.)
        self.lease_timeout = config.getfloat("lease_timeout", 1., minval=.5, maxval=2.)
        self.stepper = self.mcu = None
        self.mask = None
        self.edges = 0
        self.mode = "OFF"
        self.auto = self.armed = False
        self.ready = self.motor_on = False
        self.deadline = 0.
        self.end = 0.
        self.remaining = 0.
        self.previous_demand = 0
        self.correction = 0.
        self.fault = ""
        self.last_command = "START"
        self.last_transition = 0.
        buttons = self.printer.load_object(config, "buttons")
        buttons.register_buttons(["^"+p for p in BIT_PINS], self._inputs)
        self.timer = self.reactor.register_timer(self._tick)
        for event, handler in (("klippy:ready", self._ready), ("klippy:shutdown", self._shutdown),
                               ("klippy:disconnect", self._shutdown), ("gcode:request_restart", self._shutdown)):
            self.printer.register_event_handler(event, handler)
        for name, cb in (("LLL_HEARTBEAT", self.cmd_heartbeat), ("LLL_MANUAL", self.cmd_manual),
                         ("LLL_STOP", self.cmd_stop), ("LLL_RESET", self.cmd_reset),
                         ("LLL_STATUS", self.cmd_status)):
            self.gcode.register_command(name, cb)

    def _ready(self):
        self.stepper = self.printer.lookup_object("manual_stepper lll_motor", None)
        self.mcu = self.printer.lookup_object("mcu")
        self.ready = True
        self.reactor.update_timer(self.timer, self.reactor.NOW)

    def _shutdown(self, *args):
        self.ready = self.auto = self.armed = False
        self.remaining = 0.
        self.mode = "OFF"
        self.reactor.update_timer(self.timer, self.reactor.NEVER)

    def _present(self, pin, invert):
        value = bit(self.mask, pin)
        return None if value is None else bool(value) != invert

    def _inputs(self, now, mask):
        old = self.mask
        self.mask = int(mask)
        self.last_transition = now
        if old is not None and bit(old, "PB10") != bit(mask, "PB10"):
            self.edges += 1
        if (old is not None and self.buttons_enabled and self.armed and self.mode in MANUAL_MODES
                and now < self.deadline and not self.remaining and not self.motor_on and not self.fault):
            for pin in ("PB12", "PB13"):
                if bit(old, pin) and not bit(mask, pin):
                    if not bit(mask, "PB12") and not bit(mask, "PB13"):
                        return
                    self.remaining = 2. if pin == self.feed_button else -2.
                    self.last_command = "BUTTON"

    def _latch(self, reason):
        self.fault = str(reason)
        self.auto = self.armed = False
        self.remaining = 0.
        self.previous_demand = 0

    def _stop(self):
        self.auto = self.armed = False
        self.remaining = 0.
        self.previous_demand = 0
        self.correction = 0.

    def cmd_heartbeat(self, gcmd):
        mode = gcmd.get("MODE").upper()
        armed = bool(gcmd.get_int("AUTO", 0, minval=0, maxval=1))
        if mode not in MODES:
            raise gcmd.error("Invalid LLL mode")
        if mode != self.mode:
            self.remaining = 0.
            self.previous_demand = 0
            self.correction = 0.
        self.mode = mode
        self.deadline = self.reactor.monotonic() + self.lease_timeout
        self.armed = bool(armed and self.auto_qualified and not self.fault)
        self.auto = bool(self.armed and mode in AUTO_MODES)
        if mode == "OFF":
            self._stop()

    def cmd_manual(self, gcmd):
        distance = gcmd.get_float("DISTANCE")
        now = self.reactor.monotonic()
        limit = self.max_manual if self.auto_qualified else min(self.max_manual, 20.)
        if (not self.ready or self.stepper is None or self.mask is None or self.fault
                or now >= self.deadline or self.remaining or self.motor_on
                or not manual_allowed(self.mode, distance, limit)):
            raise gcmd.error("LLL manual motion not permitted; check idle, lease, sensors and distance")
        self.remaining = distance
        self.last_command = "MANUAL"

    def cmd_stop(self, gcmd):
        self._stop()
        self.last_command = "STOP"

    def cmd_reset(self, gcmd):
        if self.motor_on or self.remaining or self.mode not in ("OFF", "IDLE", "INSERT"):
            raise gcmd.error("Stop LLL before clearing a fault")
        if self.mask is None:
            raise gcmd.error("LLL input snapshot is not initialized")
        if self.auto_qualified:
            try:
                demand(self.mask, self.feed_hall, self.center_hall, self.retract_hall)
            except ValueError as exc:
                raise gcmd.error(str(exc))
        self._stop()
        self.fault = ""
        self.last_command = "RESET"

    def _tick(self, now):
        if not self.ready or self.printer.is_shutdown():
            return self.reactor.NEVER
        try:
            if now >= self.deadline:
                self.mode = "OFF"
                self._stop()
            if self.stepper is None:
                return now + .1
            actual = self.mcu.estimated_print_time(now)
            if self.motor_on and actual < self.end + .03:
                return now + .05  # never queue a second outstanding move
            amount = 0.
            if self.mask is not None and not self.fault:
                direction = 0
                if self.auto_qualified:
                    try:
                        direction = demand(self.mask, self.feed_hall, self.center_hall,
                                           self.retract_hall, self.previous_demand)
                    except ValueError as exc:
                        self._latch(exc)
                if self.remaining and self.mode in MANUAL_MODES:
                    if self.auto_qualified and ((self.remaining > 0 and bit(self.mask, self.retract_hall))
                                               or (self.remaining < 0 and bit(self.mask, self.feed_hall))):
                        self._latch("Manual travel reached opposing Hall limit")
                    else:
                        amount = bounded_step(self.remaining, self.chunk)
                elif self.auto and not self.fault and self.mode in AUTO_MODES:
                    if self._present("PB7", self.buffer_active_low) is not True:
                        direction = 0  # no blind drive without filament
                    if self.mode == "LOAD" and direction < 0 or self.mode == "UNLOAD" and direction > 0:
                        direction = 0
                    if not direction:
                        self.correction = 0.
                    elif self.previous_demand and self.previous_demand != direction:
                        self._latch("Hall demand reversed without settling")
                    elif self.correction >= self.max_correction:
                        self._latch("Hall correction budget exhausted")
                    else:
                        amount = direction * min(self.chunk, self.max_correction-self.correction)
                    self.previous_demand = direction
            if amount and not self.fault:
                # The isolated Klippy owns this toolhead, so its native
                # manual_stepper may schedule/flush without affecting M300.
                self.stepper.do_move(self.stepper.commanded_pos + amount,
                                     self.speed, self.accel, sync=False)
                self.end = self.stepper.next_cmd_time
                self.motor_on = True
                if self.remaining:
                    self.remaining -= amount
                    if abs(self.remaining) < 1.e-6:
                        self.remaining = 0.
                else:
                    self.correction += abs(amount)
            elif self.motor_on:
                self.stepper.do_enable(False)
                self.motor_on = False
        except Exception as exc:
            logging.exception("LLL isolated motor fault")
            self._latch(exc)
            # If a low-level move could not be accounted for, shut down only
            # this isolated Klippy; the primary receives the offline fault.
            self.printer.invoke_async_shutdown("LLL: " + self.fault)
            return self.reactor.NEVER
        return now + .05

    def get_status(self, now):
        return dict(ready=self.ready and not self.printer.is_shutdown(),
                    drive_present=self.stepper is not None, mode=self.mode,
                    auto=self.auto, armed=self.armed, auto_qualified=self.auto_qualified,
                    mask=self.mask, pins={p: bit(self.mask,p) for p in BIT_PINS},
                    mdm_present=self._present("PA4",self.mdm_active_low),
                    buffer_present=self._present("PB7",self.buffer_active_low),
                    edges=self.edges, busy=bool(self.motor_on or self.remaining),
                    remaining_mm=self.remaining, correction_mm=self.correction,
                    fault=self.fault, last_command=self.last_command,
                    lease_active=now < self.deadline)

    def cmd_status(self, gcmd):
        gcmd.respond_info(json.dumps(self.get_status(self.reactor.monotonic()), sort_keys=True))

def load_config(config):
    return LLLLocal(config)
