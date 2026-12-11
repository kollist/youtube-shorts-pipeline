"""
wara_beds.py - background beds for وراء الباب episodes. Each bed follows a tension curve (0..1 per second of the video).

    score     - dark film score: slow sub pulse, a dissonant bowed-string cluster that swells and never resolves, a thin high tone
                that creeps in as tension rises
    building  - the place itself: stairwell wind, a buzzing bare bulb, slow drips, rare distant creaks, a low rumble

Both return mono float32 at 44100 Hz, peak around 0.3-0.5 (the video mixes them at the gain set in story.json).
"""

import numpy as np

SR = 44100
_rng = np.random.default_rng(1913)


def _t(n):
    return np.arange(n) / SR


def _lp(x, k):
    k = max(int(k), 1)
    return np.convolve(x, np.ones(k) / k, "same")


def _smooth_curve(curve, n):
    """Per-second tension values -> per-sample envelope with soft transitions."""
    xs = np.arange(len(curve))
    env = np.interp(np.arange(n) / SR, xs, curve)
    return _lp(env, int(0.8 * SR)).astype(np.float32)


def _string(freq, n, detune=0.35, bright=6):
    """A bowed-string-like tone: a few detuned saw-ish voices, softened."""
    t = _t(n)
    out = np.zeros(n)
    for d in (-detune, 0.0, detune):
        f = freq * (1 + d / 100) * (1 + 0.0025 * np.sin(2 * np.pi * (4.7 + d) * t))      # slight vibrato
        ph = np.cumsum(f) / SR
        out += sum(np.sin(2 * np.pi * h * ph) / h for h in range(1, bright))
    return _lp(out, 5) / 3


def score(n, curve, high=True):
    t = _t(n)
    ten = _smooth_curve(curve, n)
    # sub pulse: a far heartbeat-like throb, faster as tension rises
    rate = 0.55 + 0.45 * ten
    ph = np.cumsum(rate) / SR
    pulse_env = np.exp(-6 * (ph % 1.0)) + 0.6 * np.exp(-6 * ((ph - 0.22) % 1.0))
    sub = np.sin(2 * np.pi * 38 * t) * pulse_env * (0.5 + 0.5 * ten)
    # dissonant cluster: D2, Eb2, A2 (minor second + tritone), each swelling on its own slow cycle
    cl = np.zeros(n)
    for f, period, phase in ((73.42, 11.0, 0.0), (77.78, 13.0, 1.7), (110.0, 17.0, 3.1), (155.56, 19.0, 0.6)):
        sw = 0.5 + 0.5 * np.sin(2 * np.pi * t / period + phase)
        cl += _string(f, n) * sw ** 1.5
    cl *= 0.35 + 0.65 * ten
    # thin high tone, only when tension is high
    hi = np.sin(2 * np.pi * (1174.7 * (1 + 0.004 * np.sin(2 * np.pi * 0.23 * t))) * t) * np.clip((ten - 0.45) / 0.4, 0, 1) * 0.12
    x = 0.55 * sub + 0.32 * cl + (hi if high else 0.0)          # high=False: no thin whistle (user: sounded like a siren)
    return (x / (np.abs(x).max() + 1e-9) * 0.5).astype(np.float32)


def building(n, curve, wind=None, buzz=None, drip=None):
    """Arrays for wind/buzz/drip recordings can be passed in (looped to n); synthesised stand-ins otherwise."""
    t = _t(n)
    ten = _smooth_curve(curve, n)

    def fit(a, default):
        if a is None or not len(a):
            return default
        return np.tile(a, int(np.ceil(n / len(a))) + 1)[:n]

    noise = _rng.normal(0, 1, n)
    wind_syn = (_lp(noise, 120) - _lp(noise, 900)) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.05 * t + np.sin(0.13 * t))) * 8
    w = fit(wind, wind_syn)
    bz = fit(buzz, np.sign(np.sin(2 * np.pi * 100 * t)) * 0.05)
    flick = 1 - 0.6 * ((_lp(_rng.random(n) < 0.00004, int(0.06 * SR)) > 0) * 1.0)      # the bulb dips now and then
    rumble = _lp(noise, 2000) * 30 * (0.5 + 0.5 * ten)
    x = 0.55 * w * (0.6 + 0.6 * ten) + 0.35 * bz * flick + 0.5 * rumble
    if drip is not None and len(drip):
        x += 0.5 * fit(drip, np.zeros(n))
    # rare distant creaks: a slowly bending low groan
    for c in np.sort(_rng.uniform(4, n / SR - 3, max(int(n / SR / 14), 1))):
        cn = int(1.6 * SR)
        ct = _t(cn)
        f = 180 + 60 * np.sin(2 * np.pi * 0.5 * ct) + 40 * _lp(_rng.normal(0, 1, cn), 400)
        cr = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.sin(np.pi * ct / 1.6) ** 2 * (np.abs(np.sin(2 * np.pi * 23 * ct)) ** 3)
        i = int(c * SR)
        x[i:i + cn] += 0.25 * cr[: max(0, min(cn, n - i))]
    return (x / (np.abs(x).max() + 1e-9) * 0.5).astype(np.float32)
