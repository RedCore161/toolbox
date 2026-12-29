import numpy as np

from voiceagent import audio
from voiceagent.audio import Buffer, Device, default_input, default_monitor
from voiceagent.pipeline import limit


def tone(n, level=0.5):
    return np.full(n, level, dtype=np.float32)


def test_buffer_starts_with_its_reserve_and_keeps_order():
    buffer = Buffer(margin=100, slack=50)
    buffer.write(np.arange(1, 201, dtype=np.float32))
    assert np.array_equal(buffer.read(300), np.concatenate([np.zeros(100), np.arange(1, 201)]))
    assert buffer.underruns == 0


def test_buffer_counts_an_underrun_once_and_recovers():
    buffer = Buffer(margin=100, slack=50)
    assert not buffer.read(10).any() and buffer.underruns == 0  # nothing written yet: not an underrun
    buffer.write(tone(100))
    buffer.read(250)
    buffer.read(250)
    assert buffer.underruns == 1
    buffer.write(tone(100))
    assert len(buffer.data) == 200


def test_shortage_in_a_pause_is_not_an_underrun_and_adds_no_delay():
    buffer = Buffer(margin=100, slack=50)
    buffer.write(tone(100, 0.0))
    buffer.read(250)
    assert buffer.underruns == 0
    buffer.write(tone(100))
    assert len(buffer.data) == 100


def test_changing_the_voice_is_not_an_underrun():
    buffer = Buffer(margin=100, slack=50)
    buffer.write(tone(100))
    buffer.read(150)
    buffer.restart(margin=60)
    assert buffer.read(80)[:50].all() and buffer.underruns == 0  # the rest still plays
    buffer.write(tone(100))
    assert len(buffer.data) == 160


def test_buffer_drops_surplus_only_in_pauses():
    buffer = Buffer(margin=100, slack=50)
    for _ in range(5):
        buffer.write(tone(200))
    assert len(buffer.data) == 1100
    buffer.write(tone(200, 0.0))
    assert len(buffer.data) == 350  # margin + slack + the new block


def test_buffer_never_grows_without_limit():
    buffer = Buffer(margin=100, slack=50)
    for _ in range(100):
        buffer.write(tone(8000))
    assert len(buffer.data) <= audio.RATE // 2 + 100 + 50 + 8000


def test_default_input_prefers_usb_and_never_the_cable():
    cable, headset, usb = Device(0, "CABLE Output", True), Device(1, "Headset", False), Device(2, "USB Mic", False)
    assert default_input([cable, headset, usb]) is usb
    assert default_input([cable, headset]) is headset
    assert default_input([cable]) is None


def test_listening_along_never_uses_the_cable():
    cable, speakers, headphones = Device(0, "CABLE Input", True), Device(1, "Speakers", False), Device(2, "Phones", True)
    assert default_monitor([cable, speakers]) is speakers
    assert default_monitor([speakers, headphones]) is headphones
    assert default_monitor([cable]) is None


def test_limit_keeps_quiet_audio_and_never_clips():
    quiet = np.linspace(-0.8, 0.8, 100, dtype=np.float32)
    assert np.array_equal(limit(quiet), quiet)
    assert np.abs(limit(tone(10, 5.0))).max() < 1.0
