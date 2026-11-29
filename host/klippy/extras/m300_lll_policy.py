# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure, bounded LLL PLUS policy. No printer or hardware access."""
import math

AUTO_MODES = frozenset(("PRINT", "LOAD", "UNLOAD"))
MANUAL_MODES = frozenset(("IDLE", "INSERT"))
MODES = AUTO_MODES | MANUAL_MODES | {"OFF"}
BIT_PINS = ("PB2", "PB3", "PB4", "PB7", "PB12", "PB13", "PA4", "PB10")

def bit(mask, pin):
    if mask is None:
        return None
    return bool(mask & (1 << BIT_PINS.index(pin)))

def demand(mask, feed, center, retract, previous=0):
    """Stop at center; retain the last demand across the inter-Hall gap."""
    if mask is None:
        return 0
    f, c, r = (bit(mask, pin) for pin in (feed, center, retract))
    if f and r:
        raise ValueError("Contradictory Hall limits")
    if c:
        return 0
    if f:
        return 1
    if r:
        return -1
    return previous

def bounded_step(remaining, chunk):
    if not math.isfinite(remaining) or not math.isfinite(chunk) or chunk <= 0:
        raise ValueError("Invalid bounded travel")
    return math.copysign(min(abs(remaining), chunk), remaining) if remaining else 0.

def manual_allowed(mode, distance, limit):
    return mode in MANUAL_MODES and math.isfinite(distance) and 0 < abs(distance) <= limit

class MotionWindow:
    """Net forward executed E since the last observed encoder transition."""
    def __init__(self):
        self.reference = self.edges = None

    def clear(self):
        self.reference = self.edges = None

    def observe(self, active, pos, edges, detection_length):
        if not active:
            self.clear()
            return False
        if not math.isfinite(pos) or not math.isfinite(detection_length) or detection_length <= 0:
            raise ValueError("Invalid motion reference")
        if self.reference is None or self.edges != edges:
            self.reference, self.edges = pos, edges
        return pos - self.reference >= detection_length
