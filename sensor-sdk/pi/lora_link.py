"""LoRa telemetry sideband for SX127x HATs (RFM95 / Dragino / Adafruit / Waveshare).

READ THIS BEFORE WIRING LoRa INTO A DESIGN
------------------------------------------
LoRa CANNOT carry this pipeline's audio. The numbers:

    one burst  = 5 s @ 16 kHz mono S16 = 160,000 B PCM  ->  ~80 kB FLAC
    LoRa SF7/BW125 PHY rate            = ~5.5 kbit/s    ->  ~2-3 kbit/s usable
    time to send ONE burst             = ~2 minutes
    bursts produced                    = one every 5 seconds

That is ~24x too slow before regulation, and regulation makes it far worse: under
EU868's 1% duty cycle a node gets ~36 s of airtime per hour, about 24 kB — under a
third of a single burst. US915 has no duty cycle but a 400 ms dwell limit per hop,
which caps payloads near 240 B and forces hopping.

So audio goes over IP (Wi-Fi/Ethernet/cellular). This module is a SIDEBAND for
what genuinely fits in tens of bytes:

  * a compact SoH beacon  (~40 B) — the sensor is alive, here, and healthy
  * a detection beacon    (~24 B) — something was heard, at this time, this loud

Use it when the IP uplink is down or absent. A LoRa-only sensor is a *presence and
alert* device, not an audio sensor.

This implements raw point-to-point LoRa (SX127x registers over SPI), NOT LoRaWAN.
Point-to-point is what you can test today with two HATs. LoRaWAN would additionally
need a gateway plus a network server (TTN/ChirpStack) and a join procedure; the
frame codec below would still apply as the LoRaWAN payload.

Pairs with `lora_gateway.py`, which receives these frames on a Pi that DOES have
IP and forwards them into the pipeline's signed HTTPS API.
"""

from __future__ import annotations

import struct
import time

# --- SX127x registers --------------------------------------------------------
R_FIFO, R_OP_MODE = 0x00, 0x01
R_FRF_MSB, R_FRF_MID, R_FRF_LSB = 0x06, 0x07, 0x08
R_PA_CONFIG, R_OCP = 0x09, 0x0B
R_FIFO_ADDR_PTR, R_FIFO_TX_BASE, R_FIFO_RX_BASE, R_FIFO_RX_CURR = 0x0D, 0x0E, 0x0F, 0x10
R_IRQ_FLAGS, R_RX_NB_BYTES = 0x12, 0x13
R_PKT_SNR, R_PKT_RSSI = 0x19, 0x1A
R_MODEM_CFG1, R_MODEM_CFG2, R_SYMB_TIMEOUT = 0x1D, 0x1E, 0x1F
R_PREAMBLE_MSB, R_PREAMBLE_LSB, R_PAYLOAD_LEN = 0x20, 0x21, 0x22
R_MODEM_CFG3, R_DETECT_OPT, R_SYNC_WORD, R_DETECT_THRESH = 0x26, 0x31, 0x39, 0x37
R_DIO_MAPPING1, R_VERSION, R_PA_DAC = 0x40, 0x42, 0x4D

M_SLEEP, M_STDBY, M_TX, M_RX_CONT = 0x00, 0x01, 0x03, 0x05
LONG_RANGE = 0x80
IRQ_TX_DONE, IRQ_RX_DONE, IRQ_CRC_ERR = 0x08, 0x40, 0x20
FSTEP = 32_000_000.0 / (1 << 19)     # 61.03515625 Hz

# US915 and EU868 defaults. Pick the one your region licenses — transmitting on
# the wrong band is a regulatory violation, not a config preference.
BAND_US915 = 903_900_000
BAND_EU868 = 868_100_000


class LoraError(RuntimeError):
    pass


class Sx127x:
    """Minimal SX127x LoRa driver over spidev. Blocking, polled (no DIO IRQ wiring
    needed), which is fine for a beacon that transmits a few times a minute."""

    def __init__(self, *, frequency_hz: int = BAND_US915, spi_bus: int = 0,
                 spi_cs: int = 0, reset_gpio: int | None = 25,
                 spreading_factor: int = 9, bandwidth_khz: int = 125,
                 coding_rate: int = 5, tx_power_dbm: int = 17,
                 sync_word: int = 0x12) -> None:
        self.frequency_hz = frequency_hz
        self.sf = max(6, min(12, spreading_factor))
        self.bw_khz = bandwidth_khz
        self.cr = max(5, min(8, coding_rate))
        self.tx_power_dbm = max(2, min(20, tx_power_dbm))
        self.sync_word = sync_word
        self.tx_count = 0
        self.rx_count = 0
        self.last_rssi_dbm: int | None = None
        self.last_snr_db: float | None = None
        self.last_tx_ms: int | None = None
        self._spi = None
        self._reset_gpio = reset_gpio

    # -- transport ---------------------------------------------------------

    def open(self) -> None:
        try:
            import spidev
        except ImportError as exc:
            raise LoraError("spidev not installed — pip install spidev, "
                            "and enable SPI via raspi-config") from exc
        self._hw_reset()
        self._spi = spidev.SpiDev()
        self._spi.open(0, 0)
        self._spi.max_speed_hz = 5_000_000
        self._spi.mode = 0

        version = self._read(R_VERSION)
        if version not in (0x12, 0x22):
            raise LoraError(f"no SX127x on SPI (REG_VERSION=0x{version:02X}); "
                            "check the HAT seating, SPI enabled, and CS pin")
        self._configure()

    def _hw_reset(self) -> None:
        if self._reset_gpio is None:
            return
        try:
            from gpiozero import OutputDevice
            pin = OutputDevice(self._reset_gpio)
            pin.off(); time.sleep(0.01)
            pin.on();  time.sleep(0.01)
            pin.close()
        except Exception:
            pass          # reset is best-effort; most HATs come up without it

    def close(self) -> None:
        if self._spi is not None:
            try:
                self._mode(M_SLEEP)
                self._spi.close()
            except Exception:
                pass
            self._spi = None

    def _read(self, reg: int) -> int:
        return self._spi.xfer2([reg & 0x7F, 0x00])[1]

    def _write(self, reg: int, val: int) -> None:
        self._spi.xfer2([reg | 0x80, val & 0xFF])

    def _mode(self, mode: int) -> None:
        self._write(R_OP_MODE, LONG_RANGE | mode)

    # -- configuration -----------------------------------------------------

    def _configure(self) -> None:
        self._mode(M_SLEEP)                     # mode change to LoRa requires sleep
        time.sleep(0.01)
        frf = int(self.frequency_hz / FSTEP)
        self._write(R_FRF_MSB, (frf >> 16) & 0xFF)
        self._write(R_FRF_MID, (frf >> 8) & 0xFF)
        self._write(R_FRF_LSB, frf & 0xFF)
        self._write(R_FIFO_TX_BASE, 0x00)
        self._write(R_FIFO_RX_BASE, 0x00)

        bw_code = {7.8: 0, 10.4: 1, 15.6: 2, 20.8: 3, 31.25: 4,
                   41.7: 5, 62.5: 6, 125: 7, 250: 8, 500: 9}.get(self.bw_khz, 7)
        self._write(R_MODEM_CFG1, (bw_code << 4) | ((self.cr - 4) << 1))
        # CRC on (bit 2) so a corrupted beacon is dropped, not misparsed.
        self._write(R_MODEM_CFG2, (self.sf << 4) | 0x04)
        # LowDataRateOptimize is REQUIRED when symbol time > 16 ms, which happens
        # at SF11/SF12 on 125 kHz. Without it those rates silently fail to decode.
        symbol_ms = (1 << self.sf) / float(self.bw_khz)
        self._write(R_MODEM_CFG3, 0x08 if symbol_ms > 16 else 0x00)
        self._write(R_PREAMBLE_MSB, 0x00)
        self._write(R_PREAMBLE_LSB, 0x08)
        self._write(R_SYNC_WORD, self.sync_word)

        # PA_BOOST path: every Pi HAT wires the antenna to PA_BOOST, not RFO.
        if self.tx_power_dbm > 17:
            self._write(R_PA_DAC, 0x87)          # +20 dBm
            self._write(R_PA_CONFIG, 0x80 | 0x0F)
        else:
            self._write(R_PA_DAC, 0x84)
            self._write(R_PA_CONFIG, 0x80 | ((self.tx_power_dbm - 2) & 0x0F))
        self._write(R_OCP, 0x2B)                 # 100 mA current limit
        self._mode(M_STDBY)

    # -- data --------------------------------------------------------------

    def send(self, payload: bytes, *, timeout_s: float = 8.0) -> bool:
        if self._spi is None:
            raise LoraError("radio not open")
        if len(payload) > 255:
            raise LoraError(f"LoRa payload limited to 255 B, got {len(payload)}")
        self._mode(M_STDBY)
        self._write(R_FIFO_ADDR_PTR, 0x00)
        for byte in payload:
            self._write(R_FIFO, byte)
        self._write(R_PAYLOAD_LEN, len(payload))
        self._write(R_IRQ_FLAGS, 0xFF)
        self._mode(M_TX)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._read(R_IRQ_FLAGS) & IRQ_TX_DONE:
                self._write(R_IRQ_FLAGS, IRQ_TX_DONE)
                self._mode(M_STDBY)
                self.tx_count += 1
                self.last_tx_ms = int(time.time() * 1000)
                return True
            time.sleep(0.01)
        self._mode(M_STDBY)
        return False

    def receive(self, *, timeout_s: float = 30.0) -> bytes | None:
        """Block for one packet. Returns None on timeout or CRC failure."""
        if self._spi is None:
            raise LoraError("radio not open")
        self._write(R_IRQ_FLAGS, 0xFF)
        self._mode(M_RX_CONT)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            flags = self._read(R_IRQ_FLAGS)
            if flags & IRQ_RX_DONE:
                self._write(R_IRQ_FLAGS, 0xFF)
                if flags & IRQ_CRC_ERR:
                    continue
                n = self._read(R_RX_NB_BYTES)
                self._write(R_FIFO_ADDR_PTR, self._read(R_FIFO_RX_CURR))
                data = bytes(self._read(R_FIFO) for _ in range(n))
                raw_snr = self._read(R_PKT_SNR)
                self.last_snr_db = (raw_snr - 256 if raw_snr > 127 else raw_snr) / 4.0
                rssi = self._read(R_PKT_RSSI)
                # -157 for HF (>=779 MHz) per the datasheet's RSSI formula.
                self.last_rssi_dbm = rssi - 157
                self.rx_count += 1
                return data
            time.sleep(0.01)
        self._mode(M_STDBY)
        return None

    def airtime_ms(self, payload_len: int) -> float:
        """Time-on-air, for duty-cycle budgeting. Semtech's formula."""
        bw = self.bw_khz * 1000.0
        t_sym = (1 << self.sf) / bw
        de = 1 if (t_sym * 1000) > 16 else 0
        payload_symb = 8 + max(
            0,
            -((-(8 * payload_len - 4 * self.sf + 28 + 16 - 0)) // (4 * (self.sf - 2 * de)))
            * self.cr,
        )
        return ((8 + 4.25 + payload_symb) * t_sym) * 1000.0

    def soh(self) -> dict:
        return {
            "loraPresent": self._spi is not None,
            "loraFrequencyHz": self.frequency_hz,
            "loraSpreadingFactor": self.sf,
            "loraBandwidthKhz": self.bw_khz,
            "loraTxPowerDbm": self.tx_power_dbm,
            "loraTxCount": self.tx_count,
            "loraRxCount": self.rx_count,
            "loraLastTxMs": self.last_tx_ms,
            "loraRssiDbm": self.last_rssi_dbm,
            "loraSnrDb": self.last_snr_db,
        }


# --- compact frame codec -----------------------------------------------------
# Fixed-width binary, not JSON — JSON's braces and field names would double the
# airtime for no benefit. Byte budget is the whole point at 250 bps.

MAGIC = 0xD8          # 'drone' sideband marker
FRAME_SOH, FRAME_DETECT = 0x01, 0x02


def pack_soh(*, node_id: int, uptime_s: int, lat: float, lon: float,
             cpu_temp_c: float, batt_pct: int, flags: int) -> bytes:
    """~26-byte SoH beacon.

    Coordinates are sent as signed 32-bit micro-degrees (1e-6 deg ~= 0.11 m) —
    ample for siting a sensor and 4 bytes instead of the 8 a double would cost.
    """
    return struct.pack(
        "<BBHIiihBB",
        MAGIC, FRAME_SOH,
        node_id & 0xFFFF,
        uptime_s & 0xFFFFFFFF,
        int(lat * 1e6), int(lon * 1e6),
        int(cpu_temp_c * 10),
        max(0, min(255, batt_pct)),
        flags & 0xFF,
    )


def pack_detection(*, node_id: int, captured_ms: int, confidence: float,
                   peak_db: float, label: int = 0) -> bytes:
    """~16-byte detection beacon. Time is sent as whole seconds since the epoch;
    millisecond precision is not worth 2 extra bytes on a link this slow."""
    return struct.pack(
        "<BBHIBhB",
        MAGIC, FRAME_DETECT,
        node_id & 0xFFFF,
        int(captured_ms // 1000) & 0xFFFFFFFF,
        max(0, min(255, int(confidence * 255))),
        int(peak_db * 10),
        label & 0xFF,
    )


def unpack(frame: bytes) -> dict | None:
    """Decode a beacon. Returns None for anything that isn't ours."""
    if len(frame) < 2 or frame[0] != MAGIC:
        return None
    kind = frame[1]
    try:
        if kind == FRAME_SOH:
            _, _, node, up, lat, lon, temp, batt, flags = struct.unpack("<BBHIiihBB", frame[:20])
            return {
                "type": "soh", "nodeId": node, "bootUptimeMs": up * 1000,
                "latitude": lat / 1e6, "longitude": lon / 1e6,
                "cpuTempC": temp / 10.0, "batteryPercent": batt,
                "throttledFlags": f"0x{flags:X}",
                "powerHealthy": not (flags & 0x0F),
                "transport": "lora",
            }
        if kind == FRAME_DETECT:
            _, _, node, secs, conf, peak, label = struct.unpack("<BBHIBhB", frame[:13])
            return {
                "type": "detection", "nodeId": node,
                "captured_ms": secs * 1000, "confidence": conf / 255.0,
                "peakDb": peak / 10.0, "label": label, "transport": "lora",
            }
    except struct.error:
        return None
    return None


if __name__ == "__main__":  # python3 lora_link.py — codec + airtime sanity check
    import json
    beacon = pack_soh(node_id=7, uptime_s=3600, lat=28.5729, lon=-80.6490,
                      cpu_temp_c=54.3, batt_pct=93, flags=0x00)
    print(f"soh beacon: {len(beacon)} B -> {json.dumps(unpack(beacon), sort_keys=True)}")
    det = pack_detection(node_id=7, captured_ms=int(time.time() * 1000),
                         confidence=0.82, peak_db=-31.5)
    print(f"detect beacon: {len(det)} B -> {json.dumps(unpack(det), sort_keys=True)}")
    for sf in (7, 9, 12):
        radio = Sx127x(spreading_factor=sf)
        air = radio.airtime_ms(len(beacon))
        print(f"  SF{sf}: {air:7.1f} ms on air  "
              f"-> EU868 1% duty allows {int(36000 / air)} beacons/hour")
