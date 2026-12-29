import numpy as np

from voiceagent.robot import Robot

SR = 22_050


def spoken(seconds=1.0):
    """A vowel-like buzz whose pitch glides from 120 to 240 Hz."""
    t = np.arange(int(SR * seconds)) / SR
    phase = np.cumsum(np.linspace(120, 240, len(t))) / SR
    return (0.2 * sum(np.sin(2 * np.pi * k * phase) / k for k in range(1, 12))).astype(np.float32)


def run(robot, x, block):
    return np.concatenate([robot.process(x[i: i + block]) for i in range(0, len(x) // block * block, block)])


def test_pitch_is_constant():
    out = run(Robot(SR, pitch_hz=95.0), spoken(), 3528)
    for part in np.split(out[SR // 4: SR // 4 + 4 * 2646], 4):
        r = np.correlate(part, part, "full")[len(part) - 1:]
        lags = np.arange(SR // 300, SR // 70)
        assert abs(SR / lags[np.argmax(r[lags])] - 95.0) < 3


def test_block_size_does_not_change_the_result():
    x = spoken()
    a, b = run(Robot(SR), x, 441), run(Robot(SR), x, 3528)
    n = min(len(a), len(b))
    assert np.allclose(a[:n], b[:n], atol=1e-5)


def test_silence_stays_silent_and_level_is_kept():
    robot = Robot(SR)
    assert not run(robot, np.zeros(SR, dtype=np.float32), 3528).any()
    x = spoken()
    out = run(Robot(SR), x, 3528)[SR // 4:]
    assert 0.5 < np.sqrt(np.mean(out**2)) / np.sqrt(np.mean(x**2)) < 1.5
