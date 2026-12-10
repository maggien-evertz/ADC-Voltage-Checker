"""ISO ADC 7 (AMC131M03) hardware setup: GPIO reset, SPI register writes, rate probe.

The reset/configuration sequence is the same one the original script used.
Sample rate = modulator clock / OSR. The board's clock frequency isn't known,
so probe_and_choose_osr() measures the rate at a known OSR and picks the OSR
that gives the closest rate to the target.

How talking to the AMC131M03 works, in short: every SPI transfer is one
"frame" of 5 words, 3 bytes (24 bits) each. The Pi sends a command in the
first word while the ADC sends back, at the same time, a response word
(the STATUS register when the previous command was the null command), the
latest result of each of the 3 channels, then a CRC word. So repeatedly
sending the null command (all zeros) reads STATUS + one sample per frame.
Writing a register uses the WREG command word followed by the 16-bit value.
"""

import math
import time

from .config import (RST_BCM, SPI_BUS, SPI_DEVICE, SPI_HZ_SETUP, SPI_MODE, XEN_BCM)

# ==============================================================================
# AMC131M03 frame layout, registers and STATUS bits
# ==============================================================================

FRAME_BYTES = 15                    # STATUS + CH0 + CH1 + CH2 + CRC, 3 bytes each
REG_CLOCK = 0x03                    # CLOCK register: channel enables, OSR, power mode
REG_DCDC_CTRL = 0x31                # DC/DC converter control (the AMC131M03's isolated supply)
DCDC_FREQ_4P096_MHZ_AND_ENABLE = 0x0001
STATUS_SEC_FAIL = 1 << 6            # STATUS bit 6: isolated side not working (set until it powers up)
STATUS_READY_CH0_CH1 = 0b011        # STATUS bits 0 and 1: new data on CH0 and on CH1 (CH2 is ignored)

# OSR (oversampling ratio): the ADC averages this many modulator clocks per
# sample. Higher OSR = fewer samples per second but less noise.
OSR_VALUES = [128, 256, 512, 1024, 2048, 4096, 8192, 16384]   # CLOCK OSR[2:0] codes 0..7
PROBE_OSR_CODE = 5                                            # 4096: the original script's setting


# ==============================================================================
# frame building and decoding helpers
# ==============================================================================

def clock_register(osr_code):
    """All three channels on, chosen OSR, high-resolution power mode.

    Bits 10-8 = 0b111 enable CH0..CH2, bits 4-2 = OSR code, bits 1-0 = 0b10
    for high-resolution power mode.
    """
    return 0x0700 | ((osr_code & 0b111) << 2) | 0b10


def word24(word16):
    """16-bit value -> one 24-bit frame word (3 bytes, MSB first).

    In 24-bit word mode the ADC takes the 16 bits of a command or register
    value in the top two bytes; the third byte is padding.
    """
    return [(word16 >> 8) & 0xFF, word16 & 0xFF, 0]


def command_frame(command):
    """A full 15-byte frame carrying one command word, padded with zeros."""
    return word24(command) + [0] * (FRAME_BYTES - 3)


def wreg_frame(address, value):
    """A 15-byte frame that writes one 16-bit register.

    The WREG command word is 011a aaaa annn nnnn: 0x6000 is the opcode,
    the 6-bit register address goes in bits 12-7, and the count field
    (bits 6-0) is 0, meaning "write 1 register". The value follows in word 2.
    """
    command = 0x6000 | ((address & 0x3F) << 7)
    return word24(command) + word24(value) + [0] * (FRAME_BYTES - 6)


def signed24(data):
    """3 bytes (MSB first, two's complement) -> Python int in -2^23 .. 2^23-1.

    If the top bit (0x800000) is set the number is negative, so subtract 2^24.
    """
    value = (data[0] << 16) | (data[1] << 8) | data[2]
    return value - (1 << 24) if value & 0x800000 else value


def status_valid(status):
    """Bits 8-9 of STATUS read 01 when SPI framing is right.

    Those bits report the word length, and 01 means 24-bit words, which is
    what the code expects. Bad wiring or a wrong SPI mode usually returns
    0x0000 or 0xFFFF, which fail this check.
    """
    return ((status >> 8) & 0b11) == 0b01


# ==============================================================================
# the ADC board: GPIO reset/enable, register setup, rate probe
# ==============================================================================

class AdcHardware:
    """Owns the reset/enable GPIOs and (during setup) the SPI device.

    Used only on the Pi. After setup the SPI device is either handed to the
    Python reader (which keeps calling read_frame) or released so the C reader
    can open it. The GPIOs stay held until close().
    """

    def __init__(self):
        """Claim the RST and XEN pins. RST starts high (ADC not in reset), XEN starts low."""
        import spidev                                     # only needed on the Pi
        from gpiozero import DigitalOutputDevice
        self._spidev = spidev
        self.reset = DigitalOutputDevice(RST_BCM, initial_value=True)
        self.xen = DigitalOutputDevice(XEN_BCM, initial_value=False)
        self.spi = None

    def configure(self, osr_code, spi_hz=SPI_HZ_SETUP):
        """Reset the ADC, write the clock/DC-DC registers and wait until it's ready.

        Called twice at start-up: once at the probe OSR, then again with the
        chosen OSR. Each call fully resets the ADC, so nothing carries over.
        Raises RuntimeError / TimeoutError if the ADC doesn't answer properly.
        """
        # (Re)open the SPI device with the slow, reliable setup clock.
        self.release_spi()
        spi = self._spidev.SpiDev()
        spi.open(SPI_BUS, SPI_DEVICE)
        spi.mode = SPI_MODE
        spi.max_speed_hz = spi_hz
        spi.bits_per_word = 8
        self.spi = spi

        # Pin sequence and delays are the original script's, known to work on
        # this board. off() drives a pin low, on() drives it high. RST is active
        # low, so reset.off()/reset.on() is a 1 ms reset pulse. The registers
        # are written while XEN is low, then XEN goes high again.
        self.xen.off()
        time.sleep(0.05)
        self.xen.on()
        time.sleep(0.01)
        self.reset.off()
        time.sleep(0.001)
        self.reset.on()
        time.sleep(0.01)
        self.xen.off()
        time.sleep(0.005)
        spi.xfer2(wreg_frame(REG_CLOCK, clock_register(osr_code)))     # sets the sample rate
        # DC/DC: write 0 (off) first, then enable it - the original script's order.
        spi.xfer2(wreg_frame(REG_DCDC_CTRL, 0x0000))
        spi.xfer2(wreg_frame(REG_DCDC_CTRL, DCDC_FREQ_4P096_MHZ_AND_ENABLE))
        self.xen.on()
        time.sleep(0.01)
        self._wait_ready()

    def _wait_ready(self, timeout=5.0):
        """Wait until STATUS shows SEC_FAIL clear (the isolated side is up).

        Raises RuntimeError at once if STATUS looks wrong (a wiring/SPI fault,
        no point waiting), or TimeoutError if SEC_FAIL is still set after
        `timeout` seconds.
        """
        self.read_frame()          # first frames after reset may be stale
        self.read_frame()
        deadline = time.monotonic() + timeout
        status = 0
        while time.monotonic() < deadline:
            status = self.read_frame()[0]
            if not status_valid(status):
                raise RuntimeError(f"Unexpected ADC STATUS 0x{status:04X}; check SPI wiring.")
            if not status & STATUS_SEC_FAIL:
                return
            time.sleep(0.001)
        raise TimeoutError(f"ADC SEC_FAIL stayed active (STATUS=0x{status:04X}).")

    def read_frame(self):
        """One null-command frame -> (status, ch0, ch1, ch2) raw codes.

        Byte positions in the 15-byte reply: 0-1 STATUS (byte 2 is padding),
        3-5 CH0, 6-8 CH1, 9-11 CH2, 12-14 CRC (not checked). The channel
        values are the latest ones, whether or not they are new - check the
        STATUS ready bits to know.
        """
        rx = self.spi.xfer2(command_frame(0x0000))
        return ((rx[0] << 8) | rx[1], signed24(rx[3:6]), signed24(rx[6:9]), signed24(rx[9:12]))

    def measure_rate(self, seconds=1.0):
        """Count new-data flags for a while (Python is fast enough at the probe OSR).

        Reading a frame clears the ready flags, so each set flag is one new
        sample. This only works while frames are read faster than samples
        arrive; that's why the probe runs at the slow OSR 4096.
        """
        count = 0
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            status = self.read_frame()[0]
            if (status & STATUS_READY_CH0_CH1) == STATUS_READY_CH0_CH1:
                count += 1
        return count / (time.monotonic() - start)

    def probe_and_choose_osr(self, target_hz):
        """Return (osr_code, expected_rate_hz, measured_probe_rate_hz) closest to target_hz.

        Sample rate = modulator clock / OSR. We measure the rate at OSR 4096,
        work back to the modulator clock, then pick the OSR whose rate is
        closest to target_hz. Example: 1000 samples/s measured -> 4.096 MHz
        modulator -> OSR 512 gives 8000 samples/s.
        """
        self.configure(PROBE_OSR_CODE)
        measured = self.measure_rate(1.0)
        # Outside this range the reading is almost certainly a fault (no flags,
        # or garbage), not a real clock.
        if not 100 <= measured <= 5000:
            raise RuntimeError(f"ADC sample-rate probe gave {measured:.0f} samples/s; check wiring.")
        modulator_hz = measured * OSR_VALUES[PROBE_OSR_CODE]
        # "Closest" is measured as a ratio (log2), so 2x too fast counts the same
        # as 2x too slow. range(7) means codes 0-6; OSR 16384 is never chosen.
        code = min(range(7), key=lambda c: abs(math.log2(modulator_hz / OSR_VALUES[c] / target_hz)))
        return code, modulator_hz / OSR_VALUES[code], measured

    def release_spi(self):
        """Close the SPI device if open. Safe to call more than once."""
        if self.spi is not None:
            try:
                self.spi.close()
            except Exception:
                pass
            self.spi = None

    def close(self):
        """Release SPI, pulse reset, drive XEN low and free both GPIO pins.

        Each step is tried on its own and errors are ignored, so a failure in
        one step (e.g. during a crash) never stops the rest of the cleanup.
        """
        self.release_spi()
        for action in (self.reset.off, lambda: time.sleep(0.001), self.reset.on, self.xen.off,
                       self.reset.close, self.xen.close):
            try:
                action()
            except Exception:
                pass
