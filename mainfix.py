from __future__ import annotations

import argparse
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

DEFAULT_LOG_FILE = Path("telemetry.log")
DEFAULT_MCCOS_FILE = Path("telemetry.mccos")
DEFAULT_DB_FILE = Path("telemetry.db")

CONSTELLATION_NAMES: Dict[str, str] = {
    "And": "Andromeda", "Ant": "Antlia", "Aps": "Apus", "Aqr": "Aquarius",
    "Aql": "Aquila", "Ara": "Ara", "Ari": "Aries", "Aur": "Auriga",
    "Boo": "Bootes", "Cae": "Caelum", "Cam": "Camelopardalis", "Cnc": "Cancer",
    "CVn": "Canes Venatici", "CMa": "Canis Major", "CMi": "Canis Minor",
    "Cap": "Capricornus", "Car": "Carina", "Cas": "Cassiopeia", "Cen": "Centaurus",
    "Cep": "Cepheus", "Cet": "Cetus", "Cha": "Chamaeleon", "Cir": "Circinus",
    "Col": "Columba", "Com": "Coma Berenices", "CrA": "Corona Australis",
    "CrB": "Corona Borealis", "Crv": "Corvus", "Crt": "Crater", "Cru": "Crux",
    "Cyg": "Cygnus", "Del": "Delphinus", "Dor": "Dorado", "Dra": "Draco",
    "Equ": "Equuleus", "Eri": "Eridanus", "For": "Fornax", "Gem": "Gemini",
    "Gru": "Grus", "Her": "Hercules", "Hor": "Horologium", "Hya": "Hydra",
    "Hyi": "Hydrus", "Ind": "Indus", "Lac": "Lacerta", "Leo": "Leo",
    "LMi": "Leo Minor", "Lep": "Lepus", "Lib": "Libra", "Lup": "Lupus",
    "Lyn": "Lynx", "Lyr": "Lyra", "Men": "Mensa", "Mic": "Microscopium",
    "Mon": "Monoceros", "Mus": "Musca", "Nor": "Norma", "Oct": "Octans",
    "Oph": "Ophiuchus", "Ori": "Orion", "Pav": "Pavo", "Peg": "Pegasus",
    "Per": "Perseus", "Phe": "Phoenix", "Pic": "Pictor", "Psc": "Pisces",
    "PsA": "Piscis Austrinus", "Pup": "Puppis", "Pyx": "Pyxis", "Ret": "Reticulum",
    "Sge": "Sagitta", "Sgr": "Sagittarius", "Sco": "Scorpius", "Scl": "Sculptor",
    "Sct": "Scutum", "Ser": "Serpens", "Sex": "Sextans", "Tau": "Taurus",
    "Tel": "Telescopium", "Tri": "Triangulum", "Tuc": "Tucana", "UMa": "Ursa Major",
    "UMi": "Ursa Minor", "Vel": "Vela", "Vir": "Virgo", "Vol": "Volans",
    "Vul": "Vulpecula",
}

logger = logging.getLogger("telemetry_pipeline")


def configure_logging(log_path: Path) -> None:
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
    alpha_beta_ratio: float = Field(ge=0.0)
    dominant_band: str


class SatellitePassState(BaseModel):
    timestamp_utc: datetime
    satellite_name: str
    altitude_deg: float
    azimuth_deg: float
    distance_km: float = Field(gt=0.0)
    constellation_code: str
    constellation_name: str
    above_horizon: bool

    @field_validator("azimuth_deg")
    @classmethod
    def normalize_azimuth(cls, value: float) -> float:
        return value % 360.0


class PipelineFrame(BaseModel):
    sequence_id: int = Field(ge=0)
    eeg_features: List[BandPowerReading]
    orbital_states: List[SatellitePassState]


# ---------------------------------------------------------------------------
# 2. Persistence Sink (.mccos + .db) with Schema Migration
# ---------------------------------------------------------------------------

class TelemetryStorage:
    """Persists main-loop frames to a .mccos JSONL stream and a SQLite .db file."""

    def __init__(self, mccos_path: Path, db_path: Path) -> None:
        self.mccos_path = mccos_path
        self.db_path = db_path
        self.mccos_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._init_db()

    def _ensure_columns(self, table: str, column_defs: Dict[str, str]) -> None:
        existing = {
            row[1] for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col_name, col_type in column_defs.items():
            if col_name not in existing:
                self.conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type};"
                )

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
                    orbital_count INTEGER NOT NULL,
                    visible_sat_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            self._ensure_columns(
                "telemetry_frames",
                {"visible_sat_count": "INTEGER NOT NULL DEFAULT 0"},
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
                    alpha_beta_ratio REAL NOT NULL DEFAULT 0.0,
                    dominant_band TEXT NOT NULL,
                    FOREIGN KEY (sequence_id) REFERENCES telemetry_frames(sequence_id)
                )
                """
            )
            self._ensure_columns(
                "eeg_band_power",
                {"alpha_beta_ratio": "REAL NOT NULL DEFAULT 0.0"},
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
                    constellation_name TEXT NOT NULL DEFAULT '',
                    above_horizon INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (sequence_id) REFERENCES telemetry_frames(sequence_id)
                )
                """
            )
            self._ensure_columns(
                "satellite_pass_states",
                {
                    "constellation_name": "TEXT NOT NULL DEFAULT ''",
                    "above_horizon": "INTEGER NOT NULL DEFAULT 0",
                },
            )

    def get_next_sequence_id(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(sequence_id), -1) + 1 FROM telemetry_frames"
        ).fetchone()
        return int(row[0]) if row else 0

    def write_frame(self, frame: PipelineFrame) -> None:
        frame_ts = datetime.now(timezone.utc).isoformat()
        visible_count = sum(1 for s in frame.orbital_states if s.above_horizon)

        eeg_rows = [
            (
                frame.sequence_id,
                r.timestamp_utc.isoformat(),
                r.channel,
                r.alpha_hz_8_12,
                r.beta_hz_13_30,
                r.alpha_beta_ratio,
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
                s.constellation_name,
                1 if s.above_horizon else 0,
            )
            for s in frame.orbital_states
        ]

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO telemetry_frames (
                    sequence_id, recorded_at_utc, eeg_count, orbital_count, visible_sat_count
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    frame.sequence_id,
                    frame_ts,
                    len(eeg_rows),
                    len(sat_rows),
                    visible_count,
                ),
            )
            if eeg_rows:
                self.conn.executemany(
                    """
                    INSERT INTO eeg_band_power (
                        sequence_id, timestamp_utc, channel, alpha_hz_8_12, beta_hz_13_30,
                        alpha_beta_ratio, dominant_band
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    eeg_rows,
                )
            if sat_rows:
                self.conn.executemany(
                    """
                    INSERT INTO satellite_pass_states (
                        sequence_id, timestamp_utc, satellite_name, altitude_deg, azimuth_deg,
                        distance_km, constellation_code, constellation_name, above_horizon
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    sat_rows,
                )

        record = json.loads(frame.model_dump_json())
        with self.mccos_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")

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
        """Creates a synthetic multi-channel EEG recording with dynamic alpha/beta modulation."""
        rng = np.random.default_rng(seed)
        n_samples = int(self.sfreq * duration_sec)
        times = np.arange(n_samples) / self.sfreq

        alpha_amp = 12e-6 + 5e-6 * np.sin(seed * 0.4)
        beta_amp = 4e-6 + 2e-6 * np.cos(seed * 0.3)

        alpha_wave = alpha_amp * np.sin(2.0 * np.pi * 10.0 * times)
        beta_wave = beta_amp * np.sin(2.0 * np.pi * 20.0 * times)
        noise = rng.normal(loc=0.0, scale=4e-6, size=(len(self.ch_names), n_samples))
        data = noise + (alpha_wave + beta_wave)[None, :]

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
            ratio = alpha_pwr / beta_pwr if beta_pwr > 0.0 else 0.0
            dominant = "alpha (8-12 Hz)" if alpha_pwr >= beta_pwr else "beta (13-30 Hz)"

            readings.append(
                BandPowerReading(
                    timestamp_utc=now,
                    channel=ch_name,
                    alpha_hz_8_12=alpha_pwr,
                    beta_hz_13_30=beta_pwr,
                    alpha_beta_ratio=ratio,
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
        sat_limit: int = 5,
        data_dir: str = "./skyfield_data",
    ) -> None:
        self.sat_limit = max(1, sat_limit)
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
            logger.info(
                "Loaded %d TLE satellites from stations catalog (tracking up to %d).",
                len(sats),
                self.sat_limit,
            )
            return sats[: self.sat_limit]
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

            code = str(
                self.constellation_lookup(
                    position_of_radec(ra_hours=ra.hours, dec_degrees=dec.degrees)
                )
            )
            full_name = CONSTELLATION_NAMES.get(code, code)
            alt_deg = float(alt.degrees)

            states.append(
                SatellitePassState(
                    timestamp_utc=dt_utc,
                    satellite_name=sat.name,
                    altitude_deg=alt_deg,
                    azimuth_deg=float(az.degrees),
                    distance_km=float(distance.km),
                    constellation_code=code,
                    constellation_name=full_name,
                    above_horizon=alt_deg > 0.0,
                )
            )
        return states


# ---------------------------------------------------------------------------
# 5. Terminal Display & Continuous Main Loop
# ---------------------------------------------------------------------------

def display_frame(frame: PipelineFrame) -> None:
    """Displays every EEG reading and satellite pass state for the current frame."""
    visible_sats = sum(1 for s in frame.orbital_states if s.above_horizon)
    logger.info(
        "=== Frame #%d | EEG ch: %d | Satellites: %d (above horizon: %d) ===",
        frame.sequence_id,
        len(frame.eeg_features),
        len(frame.orbital_states),
        visible_sats,
    )
    for r in frame.eeg_features:
        logger.info(
            "  [EEG] %-4s | alpha=%.3e | beta=%.3e | a/b=%.2f | dom=%s",
            r.channel,
            r.alpha_hz_8_12,
            r.beta_hz_13_30,
            r.alpha_beta_ratio,
            r.dominant_band,
        )
    if not frame.orbital_states:
        logger.info("  [SAT] No satellite pass states available.")
    else:
        for s in frame.orbital_states:
            vis_tag = "UP" if s.above_horizon else "DOWN"
            logger.info(
                "  [SAT] %-20s | %-4s | alt=%7.2f deg | az=%6.2f deg | dist=%9.2f km | const=%s (%s)",
                s.satellite_name,
                vis_tag,
                s.altitude_deg,
                s.azimuth_deg,
                s.distance_km,
                s.constellation_code,
                s.constellation_name,
            )


async def run_telemetry_loop(
    interval_sec: float = 1.0,
    lat_deg: float = 49.2827,
    lon_deg: float = -123.1207,
    elevation_m: float = 50.0,
    sat_limit: int = 5,
    log_file: Path = DEFAULT_LOG_FILE,
    mccos_file: Path = DEFAULT_MCCOS_FILE,
    db_file: Path = DEFAULT_DB_FILE,
) -> None:
    configure_logging(log_file)
    eeg_extractor = EEGFeatureExtractor(sfreq=250.0)
    orbital_tracker = OrbitalTracker(
        lat_deg=lat_deg,
        lon_deg=lon_deg,
        elevation_m=elevation_m,
        sat_limit=sat_limit,
    )
    storage = TelemetryStorage(mccos_path=mccos_file, db_path=db_file)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, ValueError):
            pass

    seq_id = storage.get_next_sequence_id()
    written_frames = 0

    logger.info(
        "Starting continuous telemetry loop at seq_id=%d (interval=%.2fs) -> .log=%s, .mccos=%s, .db=%s",
        seq_id,
        interval_sec,
        log_file,
        mccos_file,
        db_file,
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

            written_frames += 1
            seq_id += 1

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
            except asyncio.TimeoutError:
                pass
    except asyncio.CancelledError:
        logger.info("Telemetry task cancelled; shutting down cleanly.")
    finally:
        storage.close()
        logger.info(
            "Telemetry loop stopped cleanly (%d new frames written; next seq_id=%d).",
            written_frames,
            seq_id,
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Continuous EEG + Orbital Telemetry Loop")
    parser.add_argument("--interval", type=float, default=1.0, help="Loop sleep interval in seconds")
    parser.add_argument("--lat", type=float, default=49.2827, help="Observer latitude in degrees")
    parser.add_argument("--lon", type=float, default=-123.1207, help="Observer longitude in degrees")
    parser.add_argument("--elev", type=float, default=50.0, help="Observer elevation in meters")
    parser.add_argument("--sat-limit", type=int, default=5, help="Max satellites polled per cycle")
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_FILE)
    parser.add_argument("--mccos-file", type=Path, default=DEFAULT_MCCOS_FILE)
    parser.add_argument("--db-file", type=Path, default=DEFAULT_DB_FILE)
    args, _ = parser.parse_known_args()
    return args


if __name__ == "__main__":
    cfg = parse_args()
    try:
        asyncio.run(
            run_telemetry_loop(
                interval_sec=cfg.interval,
                lat_deg=cfg.lat,
                lon_deg=cfg.lon,
                elevation_m=cfg.elev,
                sat_limit=cfg.sat_limit,
                log_file=cfg.log_file,
                mccos_file=cfg.mccos_file,
                db_file=cfg.db_file,
            )
        )
    except KeyboardInterrupt:
        pass
