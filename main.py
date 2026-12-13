from __future__ import annotations

import asyncio
import json
import logging
import signal
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

import mne
import numpy as np
from pydantic import BaseModel, Field, field_validator
from scipy.signal import welch
from skyfield.api import Loader, load_constellation_map, position_of_radec, wgs84

LOG_FILE = Path("telemetry.log")
MCCOS_FILE = Path("telemetry.mccos")
DB_FILE = Path("telemetry.db")

logger = logging.getLogger("telemetry_pipeline")


def configure_logging(log_path: Path = LOG_FILE) -> None:
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)


# ---------------------------------------------------------------------------
# 1. Validated Data Contracts (Pydantic)
# ---------------------------------------------------------------------------

class BandPowerReading(BaseModel):
    timestamp_utc: datetime
    channel: str
    alpha_hz_8_12: float = Field(ge=0.0)
    beta_hz_13_30: float = Field(ge=0.0)
    dominant_band: str


class SatellitePassState(BaseModel):
    timestamp_utc: datetime
    satellite_name: str
    altitude_deg: float
    azimuth_deg: float
    distance_km: float = Field(gt=0.0)
    constellation_code: str

    @field_validator("azimuth_deg")
    @classmethod
    def normalize_azimuth(cls, value: float) -> float:
        return value % 360.0


class PipelineFrame(BaseModel):
    sequence_id: int = Field(ge=0)
    eeg_features: List[BandPowerReading]
    orbital_states: List[SatellitePassState]


# ---------------------------------------------------------------------------
# 2. Persistence Sink (.mccos + .db)
# ---------------------------------------------------------------------------

class TelemetryStorage:
    """Persists main-loop frames to a .mccos JSONL stream and a SQLite .db file."""

    def __init__(self, mccos_path: Path = MCCOS_FILE, db_path: Path = DB_FILE) -> None:
        self.mccos_path = mccos_path
        self.db_path = db_path
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._init_db()

    def _init_db(self) -> None:
        with self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_frames (
                    sequence_id INTEGER PRIMARY KEY,
                    recorded_at_utc TEXT NOT NULL,
                    eeg_count INTEGER NOT NULL,
                    orbital_count INTEGER NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS eeg_band_power (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sequence_id INTEGER NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    alpha_hz_8_12 REAL NOT NULL,
                    beta_hz_13_30 REAL NOT NULL,
                    dominant_band TEXT NOT NULL,
                    FOREIGN KEY (sequence_id) REFERENCES telemetry_frames(sequence_id)
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS satellite_pass_states (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sequence_id INTEGER NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    satellite_name TEXT NOT NULL,
                    altitude_deg REAL NOT NULL,
                    azimuth_deg REAL NOT NULL,
                    distance_km REAL NOT NULL,
                    constellation_code TEXT NOT NULL,
                    FOREIGN KEY (sequence_id) REFERENCES telemetry_frames(sequence_id)
                )
                """
            )

    def write_frame(self, frame: PipelineFrame) -> None:
        # 1. Append serialized frame to .mccos (one JSON record per line)
        record = json.loads(frame.model_dump_json())
        with self.mccos_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")

        # 2. Insert frame and child readings into .db
        frame_ts = datetime.now(timezone.utc).isoformat()
        eeg_rows = [
            (
                frame.sequence_id,
                r.timestamp_utc.isoformat(),
                r.channel,
                r.alpha_hz_8_12,
                r.beta_hz_13_30,
                r.dominant_band,
            )
            for r in frame.eeg_features
        ]
        sat_rows = [
            (
                frame.sequence_id,
                s.timestamp_utc.isoformat(),
                s.satellite_name,
                s.altitude_deg,
                s.azimuth_deg,
                s.distance_km,
                s.constellation_code,
            )
            for s in frame.orbital_states
        ]

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO telemetry_frames (sequence_id, recorded_at_utc, eeg_count, orbital_count)
                VALUES (?, ?, ?, ?)
                """,
                (frame.sequence_id, frame_ts, len(eeg_rows), len(sat_rows)),
            )
            if eeg_rows:
                self.conn.executemany(
                    """
                    INSERT INTO eeg_band_power (
                        sequence_id, timestamp_utc, channel, alpha_hz_8_12, beta_hz_13_30, dominant_band
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    eeg_rows,
                )
            if sat_rows:
                self.conn.executemany(
                    """
                    INSERT INTO satellite_pass_states (
                        sequence_id, timestamp_utc, satellite_name, altitude_deg, azimuth_deg, distance_km, constellation_code
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    sat_rows,
                )

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# 3. EEG Signal Processing Module (MNE + SciPy)
# ---------------------------------------------------------------------------

class EEGFeatureExtractor:
    """Extracts canonical frequency-band power from MNE Raw objects."""

    def __init__(self, sfreq: float = 250.0, ch_names: List[str] | None = None) -> None:
        self.sfreq = sfreq
        self.ch_names = ch_names or ["Fp1", "Fp2", "C3", "C4", "Oz"]
        self.info = mne.create_info(ch_names=self.ch_names, sfreq=self.sfreq, ch_types="eeg")

    def build_synthetic_raw(self, duration_sec: float = 4.0, seed: int = 42) -> mne.io.RawArray:
        """Creates a synthetic multi-channel EEG recording with an alpha-band component."""
        rng = np.random.default_rng(seed)
        n_samples = int(self.sfreq * duration_sec)
        times = np.arange(n_samples) / self.sfreq

        alpha_wave = 15e-6 * np.sin(2.0 * np.pi * 10.0 * times)
        noise = rng.normal(loc=0.0, scale=5e-6, size=(len(self.ch_names), n_samples))
        data = noise + alpha_wave[None, :]

        raw = mne.io.RawArray(data, self.info, verbose="ERROR")
        raw.filter(l_freq=1.0, h_freq=45.0, verbose="ERROR")
        return raw

    @staticmethod
    def _band_mean_power(freqs: np.ndarray, psd: np.ndarray, low: float, high: float) -> float:
        mask = (freqs >= low) & (freqs <= high)
        if not np.any(mask):
            return 0.0
        return float(np.mean(psd[mask]))

    def extract_band_powers(self, raw: mne.io.RawArray) -> List[BandPowerReading]:
        data = raw.get_data()
        now = datetime.now(timezone.utc)
        readings: List[BandPowerReading] = []

        nperseg = min(int(self.sfreq * 2), data.shape[1])
        for idx, ch_name in enumerate(raw.ch_names):
            freqs, psd = welch(data[idx], fs=self.sfreq, nperseg=nperseg)
            alpha_pwr = self._band_mean_power(freqs, psd, 8.0, 12.0)
            beta_pwr = self._band_mean_power(freqs, psd, 13.0, 30.0)
            dominant = "alpha (8-12 Hz)" if alpha_pwr >= beta_pwr else "beta (13-30 Hz)"

            readings.append(
                BandPowerReading(
                    timestamp_utc=now,
                    channel=ch_name,
                    alpha_hz_8_12=alpha_pwr,
                    beta_hz_13_30=beta_pwr,
                    dominant_band=dominant,
                )
            )
        return readings


# ---------------------------------------------------------------------------
# 4. Orbital & Constellation Tracking Module (Skyfield)
# ---------------------------------------------------------------------------

class OrbitalTracker:
    """Computes satellite topocentric passes and constellation lookups via Skyfield."""

    def __init__(
        self,
        lat_deg: float = 49.2827,
        lon_deg: float = -123.1207,
        elevation_m: float = 50.0,
        data_dir: str = "./skyfield_data",
    ) -> None:
        self.loader = Loader(data_dir)
        self.ts = self.loader.timescale()
        self.observer = wgs84.latlon(
            latitude_degrees=lat_deg,
            longitude_degrees=lon_deg,
            elevation_m=elevation_m,
        )
        self.constellation_lookup = load_constellation_map()
        self.satellites = self._load_celestrak_stations()

    def _load_celestrak_stations(self) -> List:
        url = "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=tle"
        try:
            sats = self.loader.tle_file(url, filename="stations.tle", reload=False)
            logger.info("Loaded %d TLE satellites from stations catalog.", len(sats))
            return sats[:5]
        except Exception as exc:
            logger.warning("TLE load failed (%s); falling back to empty satellite list.", exc)
            return []

    def poll_orbital_states(self) -> List[SatellitePassState]:
        t_now = self.ts.now()
        dt_utc = datetime.now(timezone.utc)
        states: List[SatellitePassState] = []

        for sat in self.satellites:
            topocentric = (sat - self.observer).at(t_now)
            alt, az, distance = topocentric.altaz()
            ra, dec, _ = topocentric.radec()

            constellation_code = str(
                self.constellation_lookup(position_of_radec(ra_hours=ra.hours, dec_degrees=dec.degrees))
            )

            states.append(
                SatellitePassState(
                    timestamp_utc=dt_utc,
                    satellite_name=sat.name,
                    altitude_deg=float(alt.degrees),
                    azimuth_deg=float(az.degrees),
                    distance_km=float(distance.km),
                    constellation_code=constellation_code,
                )
            )
        return states


# ---------------------------------------------------------------------------
# 5. Terminal Display & Continuous Main Loop
# ---------------------------------------------------------------------------

def display_frame(frame: PipelineFrame) -> None:
    """Displays every EEG reading and satellite pass state for the current frame."""
    logger.info(
        "=== Frame #%d | EEG channels: %d | Satellites: %d ===",
        frame.sequence_id,
        len(frame.eeg_features),
        len(frame.orbital_states),
    )
    for r in frame.eeg_features:
        logger.info(
            "  [EEG] ch=%s | alpha=%.3e | beta=%.3e | dominant=%s | ts=%s",
            r.channel,
            r.alpha_hz_8_12,
            r.beta_hz_13_30,
            r.dominant_band,
            r.timestamp_utc.isoformat(),
        )
    if not frame.orbital_states:
        logger.info("  [SAT] No satellite pass states available.")
    else:
        for s in frame.orbital_states:
            logger.info(
                "  [SAT] %-20s | alt=%7.2f deg | az=%6.2f deg | dist=%9.2f km | const=%s | ts=%s",
                s.satellite_name,
                s.altitude_deg,
                s.azimuth_deg,
                s.distance_km,
                s.constellation_code,
                s.timestamp_utc.isoformat(),
            )


async def run_telemetry_loop(interval_sec: float = 1.0) -> None:
    configure_logging(LOG_FILE)
    eeg_extractor = EEGFeatureExtractor(sfreq=250.0)
    orbital_tracker = OrbitalTracker()
    storage = TelemetryStorage(mccos_path=MCCOS_FILE, db_path=DB_FILE)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    seq_id = 0
    logger.info(
        "Starting continuous telemetry loop (interval=%.2fs) -> .log=%s, .mccos=%s, .db=%s",
        interval_sec,
        LOG_FILE,
        MCCOS_FILE,
        DB_FILE,
    )

    try:
        while not stop_event.is_set():
            raw_eeg = eeg_extractor.build_synthetic_raw(duration_sec=4.0, seed=100 + seq_id)
            eeg_readings = eeg_extractor.extract_band_powers(raw_eeg)
            orbital_states = orbital_tracker.poll_orbital_states()

            frame = PipelineFrame(
                sequence_id=seq_id,
                eeg_features=eeg_readings,
                orbital_states=orbital_states,
            )

            display_frame(frame)
            await asyncio.to_thread(storage.write_frame, frame)

            seq_id += 1
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
            except asyncio.TimeoutError:
                pass
    finally:
        storage.close()
        logger.info("Telemetry loop stopped cleanly after %d frames.", seq_id)


if __name__ == "__main__":
    try:
        asyncio.run(run_telemetry_loop(interval_sec=1.0))
    except KeyboardInterrupt:
        pass
