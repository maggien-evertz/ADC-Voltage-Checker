"""ISO ADC 7 (AMC131M03) hardware setup: GPIO reset, SPI register writes, rate probe.

The reset/configuration sequence is the same one the original script used.
Sample rate = modulator clock / OSR. The board's clock frequency isn't known,
so probe_and_choose_osr() measures the rate at a known OSR and picks the OSR
that gives the closest rate to the target.
"""

import math
import time

from .config import (RST_BCM, SPI_BUS, SPI_DEVICE, SPI_HZ_SETUP, SPI_MODE, XEN_BCM)

FRAME_BYTES = 15                    # STATUS + CH0 + CH1 + CH2 + CRC, 3 bytes each
REG_CLOCK = 0x03
REG_DCDC_CTRL = 0x31
DCDC_FREQ_4P096_MHZ_AND_ENABLE = 0x0001
STATUS_SEC_FAIL = 1 << 6
STATUS_READY_CH0_CH1 = 0b011

OSR_VALUES = [128, 256, 512, 1024, 2048, 4096, 8192, 16384]   # CLOCK OSR[2:0] codes 0..7
PROBE_OSR_CODE = 5                                            # 4096: the original script's setting


def clock_register(osr_code):
    """All three channels on, chosen OSR, high-resolution power mode."""
    return 0x0700 | ((osr_code & 0b111) << 2) | 0b10


def word24(word16):
    return [(word16 >> 8) & 0xFF, word16 & 0xFF, 0]


def command_frame(command):
    return word24(command) + [0] * (FRAME_BYTES - 3)


def wreg_frame(address, value):
    command = 0x6000 | ((address & 0x3F) << 7)
    return word24(command) + word24(value) + [0] * (FRAME_BYTES - 6)


def signed24(data):
    value = (data[0] << 16) | (data[1] << 8) | data[2]
    return value - (1 << 24) if value & 0x800000 else value


def status_valid(status):
    """Bits 8-9 of STATUS read 01 when SPI framing is right."""
    return ((status >> 8) & 0b11) == 0b01


class AdcHardware:
    """Owns the reset/enable GPIOs and (during setup) the SPI device."""

    def __init__(self):
        import spidev                                     # only needed on the Pi
        from gpiozero import DigitalOutputDevice
        self._spidev = spidev
        self.reset = DigitalOutputDevice(RST_BCM, initial_value=True)
        self.xen = DigitalOutputDevice(XEN_BCM, initial_value=False)
        self.spi = None

    def configure(self, osr_code, spi_hz=SPI_HZ_SETUP):
        """Reset the ADC, write the clock/DC-DC registers and wait until it's ready."""
        self.release_spi()
        spi = self._spidev.SpiDev()
        spi.open(SPI_BUS, SPI_DEVICE)
        spi.mode = SPI_MODE
        spi.max_speed_hz = spi_hz
        spi.bits_per_word = 8
        self.spi = spi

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
        spi.xfer2(wreg_frame(REG_CLOCK, clock_register(osr_code)))
        spi.xfer2(wreg_frame(REG_DCDC_CTRL, 0x0000))
        spi.xfer2(wreg_frame(REG_DCDC_CTRL, DCDC_FREQ_4P096_MHZ_AND_ENABLE))
        self.xen.on()
        time.sleep(0.01)
        self._wait_ready()

    def _wait_ready(self, timeout=5.0):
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
        """One null-command frame -> (status, ch0, ch1, ch2) raw codes."""
        rx = self.spi.xfer2(command_frame(0x0000))
        return ((rx[0] << 8) | rx[1], signed24(rx[3:6]), signed24(rx[6:9]), signed24(rx[9:12]))

    def measure_rate(self, seconds=1.0):
        """Count new-data flags for a while (Python is fast enough at the probe OSR)."""
        count = 0
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            status = self.read_frame()[0]
            if (status & STATUS_READY_CH0_CH1) == STATUS_READY_CH0_CH1:
                count += 1
        return count / (time.monotonic() - start)

    def probe_and_choose_osr(self, target_hz):
        """Return (osr_code, expected_rate_hz) closest to target_hz."""
        self.configure(PROBE_OSR_CODE)
        measured = self.measure_rate(1.0)
        if not 100 <= measured <= 5000:
            raise RuntimeError(f"ADC sample-rate probe gave {measured:.0f} samples/s; check wiring.")
        modulator_hz = measured * OSR_VALUES[PROBE_OSR_CODE]
        code = min(range(7), key=lambda c: abs(math.log2(modulator_hz / OSR_VALUES[c] / target_hz)))
        return code, modulator_hz / OSR_VALUES[code], measured

    def release_spi(self):
        if self.spi is not None:
            try:
                self.spi.close()
            except Exception:
                pass
            self.spi = None

    def close(self):
        self.release_spi()
        for action in (self.reset.off, lambda: time.sleep(0.001), self.reset.on, self.xen.off,
                       self.reset.close, self.xen.close):
            try:
                action()
            except Exception:
                pass
