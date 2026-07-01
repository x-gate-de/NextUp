# scoring.py — pure ranking math: priority weights, base score, deterministic time decay, override
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Flow:
# - base_score = urgency * weight(group_prio) * weight(feed_prio)
# - final_score = max(base_score, override_floor)            (with a valid override)
#                 base_score * decay_factor(...)             (otherwise)
# Operations note:
# - No side effects, no I/O -> testable in isolation (see __main__ self-test).
# - Parameters come from config.yaml (scoring section) and are starting values.

import math
from dataclasses import dataclass


# Tunable scoring parameters; defaults match SPEC.md (concretized settings).
@dataclass
class ScoringParams:
    override_threshold: int = 90       # override may apply from this urgency upward
    override_floor: float = 1000.0     # minimum final_score when override is active
    boost_max: float = 1.5             # max. extra weight near a due date
    lead_window: float = 72 * 3600.0   # lead time at which the due-date boost starts (s)
    overdue_window: float = 24 * 3600.0  # window over which the boost fades after the due date (s)
    half_life: float = 48 * 3600.0     # half-life of the age decay (s)
    decay_floor: float = 0.5           # lower bound of the age decay


def clamp(value, low, high):
    return low if value < low else high if value > high else value


# Weight of a priority level 1..5: weight(3) = 1.0 (neutral).
def weight(priority):
    return clamp(int(priority), 1, 5) / 3.0


# Base score before decay/override.
def base_score(urgency, group_prio, feed_prio):
    u = clamp(float(urgency), 0.0, 100.0)
    return u * weight(group_prio) * weight(feed_prio)


# Deterministic time factor:
# - with ts_due (appointment/deadline): boost rises as it approaches, fades after the due date.
# - without ts_due (mail/chat/news): gentle age decay down to decay_floor.
def decay_factor(now, ts_source, ts_due, params):
    if ts_due is not None:
        remaining = ts_due - now
        if remaining <= 0:
            overdue = -remaining
            return 1.0 + params.boost_max * clamp(1.0 - overdue / params.overdue_window, 0.0, 1.0)
        proximity = clamp(1.0 - remaining / params.lead_window, 0.0, 1.0)
        return 1.0 + params.boost_max * proximity
    if ts_source is None:
        return 1.0
    age = max(0.0, now - ts_source)
    return params.decay_floor + (1.0 - params.decay_floor) * math.pow(2.0, -age / params.half_life)


# Final sort score. Override lifts genuine emergencies above all regular items
# (additive bonus) while preserving their relative order -> no plateau where many
# escalations share the same value.
def final_score(base, urgency, override, now, ts_source, ts_due, params):
    score = base * decay_factor(now, ts_source, ts_due, params)
    if override and urgency >= params.override_threshold:
        score += params.override_floor
    return score


# Convenient full path: compute both scores from urgency + priorities + timing.
def compute_scores(urgency, override, group_prio, feed_prio, now, ts_source, ts_due, params):
    base = base_score(urgency, group_prio, feed_prio)
    final = final_score(base, urgency, override, now, ts_source, ts_due, params)
    return base, final


if __name__ == "__main__":
    # Small self-test of the math (no external dependencies).
    p = ScoringParams()
    assert weight(3) == 1.0
    assert weight(1) < weight(5)
    # Neutral priorities: base equals urgency.
    assert abs(base_score(80, 3, 3) - 80.0) < 1e-9
    # Override lifts a low-priority but critical item all the way to the top.
    _, f_over = compute_scores(95, True, 1, 1, now=1000.0, ts_source=1000.0, ts_due=None, params=p)
    assert f_over >= p.override_floor
    # Override does not apply below the threshold.
    _, f_low = compute_scores(85, True, 3, 3, now=1000.0, ts_source=1000.0, ts_due=None, params=p)
    assert f_low < p.override_floor
    # Two override items do NOT share a plateau but order themselves by urgency.
    _, f_o95 = compute_scores(95, True, 3, 3, now=1000.0, ts_source=1000.0, ts_due=None, params=p)
    _, f_o99 = compute_scores(99, True, 3, 3, now=1000.0, ts_source=1000.0, ts_due=None, params=p)
    assert f_o99 > f_o95 > p.override_floor
    # Due-date boost: a due appointment > a distant appointment (same prio/urgency).
    _, f_due_now = compute_scores(50, False, 3, 3, now=1000.0, ts_source=0.0, ts_due=1000.0, params=p)
    _, f_due_far = compute_scores(50, False, 3, 3, now=1000.0, ts_source=0.0, ts_due=1000.0 + p.lead_window, params=p)
    assert f_due_now > f_due_far
    # Age decay: older message < fresher message.
    _, f_fresh = compute_scores(50, False, 3, 3, now=1000.0, ts_source=1000.0, ts_due=None, params=p)
    _, f_old = compute_scores(50, False, 3, 3, now=1000.0 + 10 * p.half_life, ts_source=1000.0, ts_due=None, params=p)
    assert f_old < f_fresh
    print("scoring self-test OK")
