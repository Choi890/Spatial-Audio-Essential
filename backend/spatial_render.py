"""Offline conductor-podium binaural scene renderer.

The real-time Web Audio renderer has to place whole stems with a handful of fixed
filters. This module renders the scene offline, per time-frequency bin, which is
how the upmixing and binaural-reproduction literature extracts and re-places
sources from a two-channel recording:

* Primary-ambient extraction from the smoothed inter-channel covariance
  (Avendano & Jot, JAES 2004; Merimaa, Goodwin & Jot, AES 123rd Conv. 2007;
  He, Tan & Gan, IEEE/ACM TASLP 2014). Each Demucs stem and the separation
  residual is decomposed on its own, so a time-frequency bin shared by two stems
  keeps the direction each stem carries for it.
* Per-bin direction from the stereo tangent panning law, widened from the +/-30
  degree loudspeaker base to a conductor's view of the stage (Faller, JAES 2006).
  The direction comes from the bin's own level cues, so separation leakage lands
  at its true position instead of following the stem it leaked into.
* Primary sound is rendered with a minimum-phase plus pure-delay HRTF model
  (Kulkarni et al. 1999) interpolated from the SADIE II KEMAR set, mirrored so
  the head is exactly symmetric.
* Ambient sound is decorrelated over side, rear and elevated directions.
* Early reflections come from an image-source shoebox hall per stem distance
  (first and second order, floor and ceiling included), with diffusion, wall and
  air absorption.
* The late field is synthesised binaurally from many directions with a
  frequency-dependent decay, so its interaural coherence follows from the HRTFs
  (Menzer & Faller, AES 126th Conv. 2009).
* Afterwards the long-term 1/3-octave spectrum is matched to the original mix,
  loudness is matched with BS.1770, and the true peak is held at -1 dBTP with a
  single gain. No limiter or compressor touches the signal.
"""
from __future__ import annotations

import hashlib
import zlib
import json
import logging
import math
import os
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np
import soundfile as sf
from scipy import fft as sp_fft
from scipy.ndimage import convolve1d
from scipy.signal import lfilter, oaconvolve, resample_poly, welch

from backend.audio_io import estimate_true_peak_8x, integrated_loudness_bs1770, load_audio
from backend.separation import AnalysisCancelledError, prune_demucs_cache, raise_if_cancelled

LOGGER = logging.getLogger("spatial_audio.render")
SPATIAL_RENDER_VERSION = "conductor-pae-v2-drier"
HRTF_PATH = Path(__file__).resolve().parents[1] / "data" / "hrtf" / "sadie-kemar.hrir"

WINDOW = 2048
HOP = 512
NFFT = 4096
SPEED_OF_SOUND = 343.0
STAGE_SPREAD = 2.3
STAGE_LIMIT_DEG = 72.0
PAE_TIME_CONSTANT_S = 0.06
# Onsets (a bin's power jumping > 3 dB above its running estimate) update the
# covariance with this much shorter time constant, so an attack is classified
# and placed from its own statistics instead of the preceding decay.
PAE_ONSET_ATTACK_S = float(os.environ.get("SPATIAL_PAE_ONSET_ATTACK_S", "0.012"))
# Mean squared coherence that the smoothed estimator reports for independent
# channels at these settings (measured 0.085); removed so ambience is not
# mistaken for a source.
PAE_COHERENCE_BIAS = 0.12
PAE_LOW_CUTOFF_HZ = (110.0, 170.0)
TRUE_PEAK_CEILING_DB = -1.0
ONSET_POOL_KERNEL = np.ones(9, dtype=np.float32) / 9.0
PHASE_CROSSOVER_HZ = (1200.0, 2000.0)
SPECTRAL_MATCH_LIMIT_DB = 6.0
CHUNK_FRAMES = 384
FFT_WORKERS = 2
# Each worker holds about 5 float32 copies of its source; 4 keeps a 10-minute
# 48 kHz track under ~2 GB while using most of the speed-up.
RENDER_WORKERS = max(1, min(4, (os.cpu_count() or 2) // 2))

# Conductor-podium room: listener at the origin, +x toward the stage, +y to the
# right, +z up. The stage wall is 14 m ahead and the rear wall 24 m behind.
ROOM_BOUNDS = ((-24.0, 14.0), (-12.5, 12.5), (-1.75, 13.0))
# Amplitude reflection factors (low wall, high wall) per axis.
ROOM_REFLECTION = ((0.55, 0.88), (0.84, 0.84), (0.42, 0.82))
# Listening feedback (2026-12-06): v1 sounded washed out; the room was lowered
# by about 3 dB (early) and 6 dB (late) with a shorter decay.
EARLY_REFLECTION_GAIN = 0.5
LATE_REFERENCE_DISTANCE = 6.0
LATE_REFERENCE_GAIN = 0.13
LATE_DURATION_S = 2.0
LATE_ONSET_S = (0.028, 0.11)
LATE_BANDS_HZ = (31.5, 63.0, 125.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 16000.0)
LATE_T60_S = (0.95, 1.1, 1.2, 1.28, 1.28, 1.2, 1.06, 0.88, 0.64, 0.42)
# Short enough not to smear attacks that land in the ambient part.
AMBIENT_DECORRELATION_S = 0.0015
ZONE_CENTERS_DEG = (-48.0, 0.0, 48.0)


@dataclass(frozen=True)
class StemScene:
    distance: float
    height: float
    early: float
    late: float
    zones: int


STEM_SCENES: dict[str, StemScene] = {
    "vocals": StemScene(3.2, 0.05, 0.9, 0.85, 3),
    "piano": StemScene(4.6, -0.25, 1.0, 1.0, 3),
    "guitar": StemScene(5.0, -0.2, 1.0, 1.0, 3),
    "other": StemScene(6.2, -0.15, 1.0, 1.0, 3),
    "bass": StemScene(6.6, -0.35, 0.55, 0.55, 1),
    "drums": StemScene(8.5, 0.35, 0.9, 0.82, 3),
    "residual": StemScene(6.0, 0.0, 1.0, 1.0, 3),
    "mix": StemScene(5.5, 0.0, 1.0, 1.0, 3),
}

ProgressCallback = Callable[[str], None]


def offline_render_enabled() -> bool:
    return os.environ.get("SPATIAL_OFFLINE_RENDER", "1").strip().lower() not in {"0", "false", "off", "no"}


# ---------------------------------------------------------------------------
# HRTF model
# ---------------------------------------------------------------------------


class HrtfModel:
    """Minimum-phase plus delay model of the SADIE II KEMAR left ear.

    The right ear is the left ear mirrored (H_R(az, el) = H_L(-az, el)), which
    keeps a centred source exactly centred.
    """

    def __init__(self, path: Path = HRTF_PATH) -> None:
        raw = path.read_bytes()
        magic, count, channels, taps, sample_rate = struct.unpack_from("<8sIIII", raw, 0)
        if magic != b"SAHRTF1\0" or channels != 2:
            raise ValueError(f"Unsupported HRTF asset: {path.name}")
        offset = struct.calcsize("<8sIIII")
        positions = np.frombuffer(raw, dtype="<f4", count=count * 3, offset=offset).reshape(count, 3)
        offset += count * 3 * 4
        impulses = np.frombuffer(raw, dtype="<f4", count=count * 2 * taps, offset=offset).reshape(count, 2, taps)
        left = impulses[:, 0, :].astype(np.float64)
        self.source_rate = int(sample_rate)
        azimuth = np.radians(positions[:, 0].astype(np.float64))
        elevation = np.radians(positions[:, 1].astype(np.float64))
        self.units = np.stack(
            [np.cos(elevation) * np.cos(azimuth), np.cos(elevation) * np.sin(azimuth), np.sin(elevation)],
            axis=1,
        )
        analysis_size = 1024
        spectrum = np.fft.rfft(left, n=analysis_size, axis=1)
        self.freqs = np.fft.rfftfreq(analysis_size, d=1.0 / self.source_rate)
        self.log_magnitude = np.log(np.maximum(np.abs(spectrum), 1e-5))
        upsampled = np.abs(resample_poly(left, 8, 1, axis=1))
        threshold = np.max(upsampled, axis=1, keepdims=True) * 10 ** (-15 / 20)
        onset = np.argmax(upsampled >= threshold, axis=1) / 8.0
        self.delay_seconds = onset / self.source_rate
        self.base_delay = float(np.min(self.delay_seconds))
        self._cache: dict[tuple[float, float, int, int], np.ndarray] = {}

    def _interpolate(self, azimuth_deg: float, elevation_deg: float) -> tuple[np.ndarray, float]:
        az = math.radians(azimuth_deg)
        el = math.radians(elevation_deg)
        target = np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)])
        angles = np.arccos(np.clip(self.units @ target, -1.0, 1.0))
        nearest = np.argsort(angles)[:3]
        if angles[nearest[0]] < 1e-4:
            return self.log_magnitude[nearest[0]], float(self.delay_seconds[nearest[0]])
        weights = 1.0 / np.square(angles[nearest])
        weights /= np.sum(weights)
        log_magnitude = np.tensordot(weights, self.log_magnitude[nearest], axes=1)
        delay = float(np.dot(weights, self.delay_seconds[nearest]))
        return log_magnitude, delay

    def ear_spectrum(self, azimuth_deg: float, elevation_deg: float, n_fft: int, sample_rate: int) -> np.ndarray:
        """Return (2, n_fft//2+1) complex left/right responses with the model base delay removed."""
        key = (round(float(azimuth_deg), 3), round(float(elevation_deg), 3), int(n_fft), int(sample_rate))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
        result = np.empty((2, freqs.size), dtype=np.complex128)
        for ear, az in enumerate((azimuth_deg, -azimuth_deg)):
            log_magnitude, delay = self._interpolate(az, elevation_deg)
            log_target = np.interp(freqs, self.freqs, log_magnitude)
            result[ear] = minimum_phase_spectrum(log_target, n_fft) * np.exp(
                -2j * np.pi * freqs * (delay - self.base_delay)
            )
        if len(self._cache) < 4096:
            self._cache[key] = result
        return result

    def centre_delay_samples(self, sample_rate: int) -> float:
        _, delay = self._interpolate(0.0, 0.0)
        return (delay - self.base_delay) * sample_rate


def minimum_phase_spectrum(log_magnitude: np.ndarray, n_fft: int) -> np.ndarray:
    """Minimum-phase spectrum for a one-sided natural-log magnitude via the real cepstrum."""
    full = np.concatenate([log_magnitude, log_magnitude[-2:0:-1]])
    cepstrum = np.fft.ifft(full).real
    folded = np.zeros(n_fft)
    folded[0] = cepstrum[0]
    folded[1 : n_fft // 2] = 2.0 * cepstrum[1 : n_fft // 2]
    folded[n_fft // 2] = cepstrum[n_fft // 2]
    return np.exp(np.fft.rfft(folded))


_HRTF_LOCK = threading.Lock()
_HRTF_MODEL: HrtfModel | None = None


def get_hrtf_model() -> HrtfModel:
    global _HRTF_MODEL
    with _HRTF_LOCK:
        if _HRTF_MODEL is None:
            _HRTF_MODEL = HrtfModel()
        return _HRTF_MODEL


# ---------------------------------------------------------------------------
# Scene tables (direct, ambient, early, late)
# ---------------------------------------------------------------------------


_RESOURCE_LOCK = threading.Lock()
_RESOURCES: dict[tuple, Any] = {}


def cached_resource(key: tuple, factory: Callable[[], Any]) -> Any:
    """Build deterministic render kernels once per process (they depend only on the key)."""
    with _RESOURCE_LOCK:
        if key in _RESOURCES:
            return _RESOURCES[key]
    value = factory()
    with _RESOURCE_LOCK:
        if len(_RESOURCES) > 256:
            _RESOURCES.clear()
        return _RESOURCES.setdefault(key, value)


def band_mean(values: np.ndarray, freqs: np.ndarray, low: float = 500.0, high: float = 4000.0) -> np.ndarray:
    mask = (freqs >= low) & (freqs <= high)
    return np.mean(values[..., mask], axis=-1)


@dataclass
class DirectTable:
    left: np.ndarray  # (181, bins) complex64 for azimuth -90..90
    right: np.ndarray
    gain: np.ndarray  # (181,) power normalisation, sum over ears = 2 in 0.5-4 kHz


def build_direct_table(model: HrtfModel, sample_rate: int) -> DirectTable:
    freqs = np.fft.rfftfreq(NFFT, d=1.0 / sample_rate)
    left = np.empty((181, freqs.size), dtype=np.complex64)
    right = np.empty_like(left)
    for index, azimuth in enumerate(range(-90, 91)):
        response = model.ear_spectrum(float(azimuth), 0.0, NFFT, sample_rate)
        left[index], right[index] = response
    # Duplex theory: fine-structure ITD is a cue only below ~1.5 kHz, above it
    # level differences and spectral shape carry direction (Macpherson &
    # Middlebrooks 2002). Above the crossover every direction shares the frontal
    # phase, so per-bin direction changes do not scatter transient phase, which
    # otherwise raises the peak level of limited masters by about 1 dB.
    crossover = np.clip((freqs - PHASE_CROSSOVER_HZ[0]) / (PHASE_CROSSOVER_HZ[1] - PHASE_CROSSOVER_HZ[0]), 0, 1)
    for table in (left, right):
        centre = table[90].astype(np.complex128)
        relative = np.unwrap(np.angle(table.astype(np.complex128) * np.conj(centre)[None, :]), axis=1)
        phase = np.angle(centre)[None, :] + relative * (1 - crossover)[None, :]
        table[:] = (np.abs(table) * np.exp(1j * phase)).astype(np.complex64)
    power = band_mean(np.abs(left) ** 2 + np.abs(right) ** 2, freqs)
    gain = np.sqrt(2.0 / np.maximum(power, 1e-9)).astype(np.float32)
    return DirectTable(left, right, gain)


def decorrelation_spectrum(rng: np.random.Generator, sample_rate: int, n_fft: int, decay_s: float) -> np.ndarray:
    length = max(8, int(sample_rate * decay_s * 4))
    burst = rng.standard_normal(length) * np.exp(-np.arange(length) / (decay_s * sample_rate))
    burst /= math.sqrt(float(np.sum(burst**2)))
    return np.fft.rfft(burst, n=n_fft)


AMBIENT_DIRECTIONS = ((-35.0, 30.0), (-75.0, 0.0), (-110.0, 10.0), (-145.0, 0.0), (-95.0, 55.0), (-160.0, 35.0))


def build_ambient_filters(model: HrtfModel, sample_rate: int) -> np.ndarray:
    """Return (2 inputs, 2 ears, bins) fixed filters spreading the ambience around the listener."""
    freqs = np.fft.rfftfreq(NFFT, d=1.0 / sample_rate)
    filters = np.zeros((2, 2, freqs.size), dtype=np.complex128)
    for channel, sign in ((0, 1.0), (1, -1.0)):
        rng = np.random.default_rng(9101 + channel)
        for azimuth, elevation in AMBIENT_DIRECTIONS:
            response = model.ear_spectrum(sign * azimuth, elevation, NFFT, sample_rate)
            decorrelator = decorrelation_spectrum(rng, sample_rate, NFFT, AMBIENT_DECORRELATION_S)
            filters[channel] += response * decorrelator[None, :]
        power = band_mean(np.sum(np.abs(filters[channel]) ** 2, axis=0), freqs)
        filters[channel] *= math.sqrt(1.0 / max(float(power), 1e-9))
    return filters.astype(np.complex64)


def image_sources(source: np.ndarray) -> Iterable[tuple[np.ndarray, float, int]]:
    """Yield (position, reflection amplitude, order) for shoebox images up to second order."""
    axis_images: list[list[tuple[float, float, int]]] = []
    for axis, ((low, high), (beta_low, beta_high)) in enumerate(zip(ROOM_BOUNDS, ROOM_REFLECTION)):
        s = float(source[axis])
        axis_images.append([
            (s, 1.0, 0),
            (2 * high - s, beta_high, 1),
            (2 * low - s, beta_low, 1),
            (2 * high - 2 * low + s, beta_low * beta_high, 2),
            (2 * low - 2 * high + s, beta_low * beta_high, 2),
        ])
    for x, bx, ox in axis_images[0]:
        for y, by, oy in axis_images[1]:
            for z, bz, oz in axis_images[2]:
                order = ox + oy + oz
                if 0 < order <= 2:
                    yield np.array([x, y, z]), bx * by * bz, order


def stage_position(distance: float, azimuth_deg: float, height: float) -> np.ndarray:
    az = math.radians(azimuth_deg)
    horizontal = math.sqrt(max(distance**2 - height**2, 0.01))
    return np.array([horizontal * math.cos(az), horizontal * math.sin(az), height])


def build_early_brir(model: HrtfModel, sample_rate: int, scene: StemScene, azimuth_deg: float,
                     seed: int) -> np.ndarray:
    """Binaural early-reflection response (2, taps) relative to the direct arrival."""
    source = stage_position(scene.distance, azimuth_deg, scene.height)
    direct_distance = float(np.linalg.norm(source))
    images = list(image_sources(source))
    longest = max(float(np.linalg.norm(position)) for position, _, _ in images)
    max_delay = (longest - direct_distance) / SPEED_OF_SOUND
    n_fft = 1 << int(math.ceil(math.log2(max_delay * sample_rate + 2048)))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
    rng = np.random.default_rng(seed)
    response = np.zeros((2, freqs.size), dtype=np.complex128)
    khz = freqs / 8000.0
    for position, beta, order in images:
        distance = float(np.linalg.norm(position))
        delay = (distance - direct_distance) / SPEED_OF_SOUND
        azimuth = math.degrees(math.atan2(position[1], position[0]))
        elevation = math.degrees(math.atan2(position[2], math.hypot(position[0], position[1])))
        elevation = float(np.clip(elevation, -60.0, 85.0))
        gain = EARLY_REFLECTION_GAIN * scene.early * beta * direct_distance / distance
        absorption_db = 0.1 * np.power(khz, 1.6) * distance + 1.5 * order * np.power(khz, 1.2)
        diffusion = decorrelation_spectrum(rng, sample_rate, n_fft, 0.0012 * order)
        hrtf = model.ear_spectrum(azimuth, elevation, n_fft, sample_rate)
        response += (
            hrtf
            * (gain * 10 ** (-absorption_db / 20) * diffusion * np.exp(-2j * np.pi * freqs * delay))[None, :]
        )
    impulse = np.fft.irfft(response, n=n_fft, axis=1)
    taps = min(n_fft, int(max_delay * sample_rate) + 1536)
    return impulse[:, :taps].astype(np.float32)


def fibonacci_directions(count: int, lowest_elevation: float = -40.0) -> list[tuple[float, float]]:
    directions = []
    golden = math.pi * (3 - math.sqrt(5))
    low = math.sin(math.radians(lowest_elevation))
    for index in range(count):
        z = 1 - (index + 0.5) / count * (1 - low)
        azimuth = math.degrees((index * golden) % (2 * math.pi)) - 180.0
        directions.append((azimuth, math.degrees(math.asin(z))))
    return directions


def octave_band_masks(freqs: np.ndarray) -> np.ndarray:
    """Power-complementary raised-cosine bands centred on LATE_BANDS_HZ."""
    centres = np.log2(np.asarray(LATE_BANDS_HZ))
    position = np.log2(np.maximum(freqs, 1.0))
    masks = np.zeros((len(centres), freqs.size))
    for index, centre in enumerate(centres):
        distance = (position - centre)
        weight = np.where(np.abs(distance) < 1.0, np.cos(distance * np.pi / 2) ** 2, 0.0)
        if index == 0:
            weight = np.where(position <= centre, 1.0, weight)
        if index == len(centres) - 1:
            weight = np.where(position >= centre, 1.0, weight)
        masks[index] = weight
    masks /= np.maximum(np.sum(masks, axis=0, keepdims=True), 1e-12)
    return np.sqrt(masks)


def build_late_brirs(model: HrtfModel, sample_rate: int, seed: int = 4242) -> np.ndarray:
    """Return (2 inputs, 2 ears, taps) diffuse binaural late responses, unit energy per ear per input pair."""
    taps = int(LATE_DURATION_S * sample_rate)
    n_fft = 1 << int(math.ceil(math.log2(taps)))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
    directions = fibonacci_directions(40)
    responses = np.stack([model.ear_spectrum(az, el, n_fft, sample_rate) for az, el in directions])
    masks = octave_band_masks(freqs)
    t = np.arange(taps) / sample_rate
    onset_start, onset_end = LATE_ONSET_S
    ramp = np.clip((t - onset_start) / (onset_end - onset_start), 0.0, 1.0)
    ramp = np.sin(ramp * np.pi / 2) ** 2
    rng = np.random.default_rng(seed)
    late = np.zeros((2, 2, taps), dtype=np.float64)
    for channel in range(2):
        noise = (rng.standard_normal((len(directions), freqs.size))
                 + 1j * rng.standard_normal((len(directions), freqs.size))) / math.sqrt(2 * len(directions))
        ears = np.einsum("df,def->ef", noise, responses)
        for band, t60 in enumerate(LATE_T60_S):
            envelope = np.exp(-6.907755 * t / t60) * ramp
            late[channel] += np.fft.irfft(ears * masks[band][None, :], n=n_fft, axis=1)[:, :taps] * envelope[None, :]
    # Each input contributes half of the late energy so a centred source (equal
    # L/R input) gets the same late energy as a hard-panned one at its ear sum.
    for channel in range(2):
        energy = float(np.mean(np.sum(late[channel] ** 2, axis=1)))
        late[channel] *= math.sqrt(0.5 / max(energy, 1e-12))
    return late.astype(np.float32)


# ---------------------------------------------------------------------------
# STFT primary-ambient renderer
# ---------------------------------------------------------------------------


def _hann() -> np.ndarray:
    return (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(WINDOW) / WINDOW)).astype(np.float32)


def _low_frequency_primary_weight(freqs: np.ndarray) -> np.ndarray:
    low, high = PAE_LOW_CUTOFF_HZ
    return np.clip((high - freqs) / (high - low), 0.0, 1.0).astype(np.float32)


def onset_coefficients(
    total_power: np.ndarray,
    state: dict[str, np.ndarray],
    alpha: float,
    onset_alpha: float,
) -> np.ndarray:
    """Per-frame, per-bin smoothing coefficients: fast on onsets, slow otherwise.

    An onset is a frame whose power, pooled over neighbouring bins, exceeds three
    times (about 4.8 dB) the pooled slow running average up to the previous
    frame. Pooling keeps random single-bin noise jumps from counting; a real
    attack is broadband. The decision depends only on the input, so the GPU path
    can evaluate it in parallel and both paths agree.
    """
    reference, state["ref"] = lfilter([1 - alpha], [1, -alpha], total_power, axis=0, zi=state["ref"])
    previous = np.concatenate([state.get("ref_last", np.zeros_like(state["ref"])), reference[:-1]], axis=0)
    state["ref_last"] = reference[-1:].astype(np.float32)
    pooled = convolve1d(total_power, ONSET_POOL_KERNEL, axis=1, mode="nearest")
    pooled_reference = convolve1d(previous.astype(np.float32), ONSET_POOL_KERNEL, axis=1, mode="nearest")
    return np.where(pooled > 3.0 * pooled_reference, np.float32(onset_alpha), np.float32(alpha)).astype(np.float32)


def smooth_covariance_with_onsets(
    power_left: np.ndarray,
    power_right: np.ndarray,
    cross: np.ndarray,
    state: dict[str, np.ndarray],
    alpha: float,
    onset_alpha: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """One-pole covariance smoothing whose coefficient drops on onsets."""
    coefficients = onset_coefficients(power_left + power_right, state, alpha, onset_alpha)
    s_ll = state["ll"][0]
    s_rr = state["rr"][0]
    s_lr = state["lr"][0]
    r_ll = np.empty_like(power_left)
    r_rr = np.empty_like(power_right)
    r_lr = np.empty_like(cross)
    for index in range(power_left.shape[0]):
        coefficient = coefficients[index]
        keep = 1 - coefficient
        s_ll = coefficient * s_ll + keep * power_left[index]
        s_rr = coefficient * s_rr + keep * power_right[index]
        s_lr = coefficient * s_lr + keep * cross[index]
        r_ll[index] = s_ll
        r_rr[index] = s_rr
        r_lr[index] = s_lr
    state["ll"] = s_ll[None, :]
    state["rr"] = s_rr[None, :]
    state["lr"] = s_lr[None, :]
    return r_ll, r_rr, r_lr


def stage_azimuth(primary_left: np.ndarray, primary_right: np.ndarray) -> np.ndarray:
    """Tangent-law source angle widened to the conductor's stage, in degrees (+ right)."""
    gain_left = np.sqrt(primary_left)
    gain_right = np.sqrt(primary_right)
    pan = (gain_right - gain_left) / (gain_right + gain_left + np.float32(1e-12))
    angle = np.arctan(pan * np.float32(math.tan(math.radians(30.0))))
    angle *= np.float32(math.degrees(1.0) * STAGE_SPREAD)
    return np.clip(angle, -STAGE_LIMIT_DEG, STAGE_LIMIT_DEG, out=angle)


def zone_weights(azimuth: np.ndarray, zones: int) -> np.ndarray:
    """Power-complementary weights (zones, ...) over the stage."""
    if zones == 1:
        return np.ones((1,) + azimuth.shape, dtype=np.float32)
    centres = np.asarray(ZONE_CENTERS_DEG, dtype=np.float32)
    spacing = float(centres[1] - centres[0])
    clipped = np.clip(azimuth, centres[0], centres[-1])
    linear = np.clip(1.0 - np.abs(clipped[None, ...] - centres.reshape(-1, *([1] * azimuth.ndim))) / spacing, 0, 1)
    return np.sqrt(linear).astype(np.float32)


def render_source_stft(
    stereo: np.ndarray,
    sample_rate: int,
    direct: DirectTable,
    ambient: np.ndarray,
    zones: int,
    cancel: Callable[[], None] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Render one stereo source.

    Returns (binaural (2, n), zone primaries (zones, n)) time-domain float32. The
    zone primaries are the un-spatialised mono primary split over the stage,
    used to excite each zone's early reflections.
    """
    n = stereo.shape[1]
    padded = np.pad(stereo.astype(np.float32, copy=False), ((0, 0), (WINDOW, WINDOW + NFFT)))
    frame_total = (n + WINDOW) // HOP + 1
    window = _hann()
    freqs = np.fft.rfftfreq(NFFT, d=1.0 / sample_rate).astype(np.float32)
    low_primary = _low_frequency_primary_weight(freqs)
    alpha = math.exp(-HOP / (PAE_TIME_CONSTANT_S * sample_rate))
    onset_alpha = math.exp(-HOP / (max(PAE_ONSET_ATTACK_S, 1e-4) * sample_rate))
    b, a = [1 - alpha], [1, -alpha]
    smoothing_kernel = np.array([1, 2, 3, 4, 3, 2, 1], dtype=np.float32) / 16.0
    state = {key: np.zeros((1, freqs.size), dtype=np.complex64 if key == "lr" else np.float32)
             for key in ("ll", "rr", "lr", "ref")}
    b = np.asarray(b, dtype=np.float32)
    a = np.asarray(a, dtype=np.float32)
    channels = 2 + zones
    out_blocks = np.zeros((channels, (padded.shape[1] + NFFT) // HOP + 8, HOP), dtype=np.float32)
    bins = np.arange(freqs.size)
    frame_offsets = np.arange(WINDOW)

    for first in range(0, frame_total, CHUNK_FRAMES):
        if cancel is not None:
            cancel()
        last = min(frame_total, first + CHUNK_FRAMES)
        count = last - first
        index = (np.arange(first, last)[:, None] * HOP) + frame_offsets[None, :]
        frames = padded[:, index]
        frames *= window
        spectrum = sp_fft.rfft(frames, n=NFFT, axis=-1, workers=FFT_WORKERS)
        left, right = spectrum[0], spectrum[1]

        power_left = np.square(left.real) + np.square(left.imag)
        power_right = np.square(right.real) + np.square(right.imag)
        cross = left * np.conj(right)
        if PAE_ONSET_ATTACK_S > 0:
            r_ll, r_rr, r_lr = smooth_covariance_with_onsets(
                power_left, power_right, cross, state, alpha, onset_alpha)
        else:
            r_ll, state["ll"] = lfilter(b, a, power_left, axis=0, zi=state["ll"])
            r_rr, state["rr"] = lfilter(b, a, power_right, axis=0, zi=state["rr"])
            r_lr, state["lr"] = lfilter(b, a, cross, axis=0, zi=state["lr"])
        r_ll = convolve1d(r_ll.astype(np.float32), smoothing_kernel, axis=1, mode="nearest")
        r_rr = convolve1d(r_rr.astype(np.float32), smoothing_kernel, axis=1, mode="nearest")
        cross_real = convolve1d(r_lr.real.astype(np.float32), smoothing_kernel, axis=1, mode="nearest")
        cross_imag = convolve1d(r_lr.imag.astype(np.float32), smoothing_kernel, axis=1, mode="nearest")
        cross_power = np.square(cross_real) + np.square(cross_imag)
        auto_product = r_ll * r_rr
        cross_power = np.maximum(cross_power - PAE_COHERENCE_BIAS * auto_product, 0.0) / (1 - PAE_COHERENCE_BIAS)

        total = r_ll + r_rr
        difference = r_ll - r_rr
        ambient_power = 0.5 * (total - np.sqrt(np.square(difference) + 4 * cross_power))
        np.maximum(ambient_power, 0.0, out=ambient_power)
        primary_left_power = np.maximum(r_ll - ambient_power, 0.0)
        primary_right_power = np.maximum(r_rr - ambient_power, 0.0)
        mask_left = np.minimum(primary_left_power / (r_ll + 1e-12), 1.0)
        mask_right = np.minimum(primary_right_power / (r_rr + 1e-12), 1.0)
        mask_left += (1 - mask_left) * low_primary
        mask_right += (1 - mask_right) * low_primary

        azimuth = stage_azimuth(primary_left_power, primary_right_power)
        table_index = np.rint(azimuth).astype(np.int16) + 90

        primary_left = np.sqrt(mask_left) * left
        primary_right = np.sqrt(mask_right) * right
        summed = primary_left + primary_right
        summed_magnitude = np.abs(summed)
        magnitude = np.sqrt(0.5 * (np.square(np.abs(primary_left)) + np.square(np.abs(primary_right))))
        # Primary phase follows the L+R sum; where the sum vanishes the left phase is used.
        safe = summed_magnitude > 1e-9
        primary = np.where(safe, summed * (magnitude / np.maximum(summed_magnitude, 1e-20)), primary_left)

        ambient_left = np.sqrt(1 - mask_left) * left
        ambient_right = np.sqrt(1 - mask_right) * right

        spatial = primary * direct.gain[table_index]
        output = np.empty((channels, count, freqs.size), dtype=np.complex64)
        output[0] = spatial * direct.left[table_index, bins]
        output[0] += ambient_left * ambient[0, 0]
        output[0] += ambient_right * ambient[1, 0]
        output[1] = spatial * direct.right[table_index, bins]
        output[1] += ambient_left * ambient[0, 1]
        output[1] += ambient_right * ambient[1, 1]
        if zones == 1:
            output[2] = primary
        else:
            output[2:] = primary[None, ...] * zone_weights(azimuth, zones)

        time_frames = sp_fft.irfft(output, n=NFFT, axis=-1, workers=FFT_WORKERS)
        time_frames = time_frames.reshape(channels, count, NFFT // HOP, HOP)
        for block in range(NFFT // HOP):
            out_blocks[:, first + block : first + block + count] += time_frames[:, :, block]

    flat = out_blocks.reshape(channels, -1) * 0.5  # periodic Hann at 75% overlap sums to 2
    rendered = flat[:, WINDOW : WINDOW + n]
    return np.ascontiguousarray(rendered[:2]), np.ascontiguousarray(rendered[2:])


# ---------------------------------------------------------------------------
# Mastering helpers
# ---------------------------------------------------------------------------


def third_octave_centres() -> np.ndarray:
    return 1000.0 * 2.0 ** (np.arange(-16, 14) / 3.0)  # 25 Hz .. 20 kHz


def third_octave_levels(signal: np.ndarray, sample_rate: int) -> tuple[np.ndarray, np.ndarray]:
    """Mean-over-channels power per 1/3-octave band, in dB."""
    freqs, power = welch(signal, fs=sample_rate, nperseg=8192, axis=-1)
    power = np.mean(np.atleast_2d(power), axis=0)
    centres = third_octave_centres()
    centres = centres[centres < sample_rate * 0.45]
    levels = []
    for centre in centres:
        mask = (freqs >= centre / 2 ** (1 / 6)) & (freqs < centre * 2 ** (1 / 6))
        levels.append(10 * math.log10(float(np.sum(power[mask])) + 1e-30))
    return centres, np.asarray(levels)


def spectral_match_filter(reference: np.ndarray, rendered: np.ndarray, sample_rate: int,
                          taps: int = 4095) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Linear-phase FIR matching the rendered long-term 1/3-octave spectrum to the reference."""
    centres, reference_db = third_octave_levels(reference, sample_rate)
    _, rendered_db = third_octave_levels(rendered, sample_rate)
    impulse, correction = spectral_match_from_levels(centres, reference_db, rendered_db, sample_rate, taps)
    return impulse, centres, correction


def spectral_match_from_levels(centres: np.ndarray, reference_db: np.ndarray, rendered_db: np.ndarray,
                               sample_rate: int, taps: int = 8191) -> tuple[np.ndarray, np.ndarray]:
    correction = np.clip(reference_db - rendered_db, -SPECTRAL_MATCH_LIMIT_DB, SPECTRAL_MATCH_LIMIT_DB)
    # Bands far below the programme's level carry noise, not tone: leave them alone.
    audible = reference_db > (np.max(reference_db) - 70.0)
    correction = np.where(audible, correction, 0.0)
    n_fft = 1 << int(math.ceil(math.log2(taps * 2)))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
    curve_db = np.interp(np.log2(np.maximum(freqs, 1.0)), np.log2(centres), correction)
    impulse = np.fft.irfft(10 ** (curve_db / 20), n=n_fft)
    impulse = np.roll(impulse, taps // 2)[:taps] * np.hanning(taps)
    return impulse.astype(np.float32), correction


def apply_linear_phase(signal: np.ndarray, impulse: np.ndarray) -> np.ndarray:
    delay = (len(impulse) - 1) // 2
    filtered = oaconvolve(signal, impulse[None, :], mode="full", axes=-1)
    return filtered[:, delay : delay + signal.shape[1]].astype(np.float32)


def db(value: float) -> float:
    return 20 * math.log10(max(float(value), 1e-12))


# ---------------------------------------------------------------------------
# Scene assembly
# ---------------------------------------------------------------------------


def _to_stereo(data: np.ndarray) -> np.ndarray:
    data = np.asarray(data, dtype=np.float32)
    if data.ndim == 1:
        data = data[:, None]
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    return np.ascontiguousarray(data[:, :2].T)


def _fit_length(data: np.ndarray, length: int) -> np.ndarray:
    if data.shape[1] >= length:
        return data[:, :length]
    return np.pad(data, ((0, 0), (0, length - data.shape[1])))


def _resample(data: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate == target_rate:
        return data
    divisor = math.gcd(int(source_rate), int(target_rate))
    return resample_poly(data, target_rate // divisor, source_rate // divisor, axis=1).astype(np.float32)


def estimate_lag(reference: np.ndarray, candidate: np.ndarray, sample_rate: int, max_lag: int = 4096) -> int:
    """Samples to delay `candidate` so it lines up with `reference` (0 when unsure)."""
    span = min(reference.shape[1], int(60 * sample_rate))
    a = reference[:, :span].mean(axis=0).astype(np.float64)
    b = candidate[:, :span].mean(axis=0).astype(np.float64)
    if span < 4 * max_lag or not np.any(a) or not np.any(b):
        return 0
    size = 1 << int(math.ceil(math.log2(span * 2)))
    corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    window = np.concatenate([corr[-max_lag:], corr[: max_lag + 1]])
    best = int(np.argmax(window))
    peak = window[best]
    zero = window[max_lag]
    if peak <= 0 or zero >= 0.98 * peak:
        return 0
    return best - max_lag


def shift_samples(data: np.ndarray, lag: int) -> np.ndarray:
    if lag > 0:
        return np.pad(data[:, : data.shape[1] - lag], ((0, 0), (lag, 0)))
    if lag < 0:
        return np.pad(data[:, -lag:], ((0, 0), (0, -lag)))
    return data


def load_scene_sources(mix: np.ndarray, sample_rate: int, stem_paths: list[Path]) -> list[tuple[str, np.ndarray]]:
    """Stems at the mix rate plus the residual that makes their sum equal the mix."""
    length = mix.shape[1]
    stems: list[tuple[str, np.ndarray]] = []
    for path in stem_paths:
        data, stem_rate = sf.read(str(path), always_2d=True, dtype="float32")
        stem = _fit_length(_resample(_to_stereo(np.nan_to_num(data)), int(stem_rate), sample_rate), length)
        stems.append((path.stem.lower(), stem))
    if not stems:
        return [("mix", mix)]
    total = np.sum([stem for _, stem in stems], axis=0)
    lag = estimate_lag(mix, total, sample_rate)
    if lag:
        stems = [(stem_id, shift_samples(stem, lag)) for stem_id, stem in stems]
        total = shift_samples(total, lag)
    denominator = float(np.sum(total.astype(np.float64) ** 2))
    scale = float(np.sum(mix.astype(np.float64) * total) / denominator) if denominator > 0 else 1.0
    scale = float(np.clip(scale, 0.5, 2.0))
    scaled = [(stem_id, stem * scale) for stem_id, stem in stems]
    residual = mix - total * scale
    return scaled + [("residual", residual.astype(np.float32))]


def select_render_device():
    """CUDA when available unless SPATIAL_RENDER_DEVICE=cpu."""
    if os.environ.get("SPATIAL_RENDER_DEVICE", "auto").strip().lower() == "cpu":
        return None
    return spatial_render_gpu.cuda_device()


def _release_gpu_memory() -> None:
    torch = spatial_render_gpu.torch
    if torch is not None:
        try:
            torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass


def _early_brirs(model: HrtfModel, sample_rate: int, sources: list[tuple[str, np.ndarray]]) -> list[list[np.ndarray]]:
    return [stem_early_brirs(model, sample_rate, source_id) for source_id, _ in sources]


def stem_early_brirs(model: HrtfModel, sample_rate: int, source_id: str) -> list[np.ndarray]:
    scene = STEM_SCENES.get(source_id, STEM_SCENES["other"])
    centres = (0.0,) if scene.zones == 1 else ZONE_CENTERS_DEG
    seed = zlib.crc32(source_id.encode("utf-8"))
    return cached_resource(
        ("early", SPATIAL_RENDER_VERSION, sample_rate, source_id),
        lambda: [build_early_brir(model, sample_rate, scene, azimuth, seed=seed + zone)
                 for zone, azimuth in enumerate(centres)],
    )


def scene_kernels(sample_rate: int) -> tuple[HrtfModel, DirectTable, np.ndarray, np.ndarray]:
    model = get_hrtf_model()
    direct = cached_resource(("direct", SPATIAL_RENDER_VERSION, sample_rate),
                             lambda: build_direct_table(model, sample_rate))
    ambient = cached_resource(("ambient", SPATIAL_RENDER_VERSION, sample_rate),
                              lambda: build_ambient_filters(model, sample_rate))
    late = cached_resource(("late", SPATIAL_RENDER_VERSION, sample_rate),
                           lambda: build_late_brirs(model, sample_rate))
    return model, direct, ambient, late


def prepare_render_resources(sample_rate: int) -> None:
    """Warm every kernel (and CUDA) for a sample rate, e.g. while Demucs separates."""
    model, _, _, _ = scene_kernels(int(sample_rate))
    for source_id in STEM_SCENES:
        stem_early_brirs(model, int(sample_rate), source_id)
    device = select_render_device()
    if device is not None:
        spatial_render_gpu.warm_up(device)


def _render_sources_gpu(sources, sample_rate, model, direct, ambient, device, cancel) -> np.ndarray:
    active = [(source_id, stereo) for source_id, stereo in sources if float(np.max(np.abs(stereo))) >= 1e-7]
    if not active:
        return np.zeros((2, sources[0][1].shape[1]), dtype=np.float32)
    early = _early_brirs(model, sample_rate, active)
    try:
        return spatial_render_gpu.render_direct_and_early(active, sample_rate, direct, ambient, early, device, cancel)
    finally:
        _release_gpu_memory()


def _render_sources_cpu(sources, sample_rate, model, direct, ambient, timings, cancel, progress) -> np.ndarray:
    length = sources[0][1].shape[1]
    early = _early_brirs(model, sample_rate, sources)

    def render_one(index: int, source_id: str, stereo: np.ndarray) -> np.ndarray | None:
        source_started = time.perf_counter()
        scene = STEM_SCENES.get(source_id, STEM_SCENES["other"])
        if float(np.max(np.abs(stereo))) < 1e-7:
            return None
        binaural, zone_signals = render_source_stft(stereo, sample_rate, direct, ambient, scene.zones, cancel)
        for zone, brir in enumerate(early[index]):
            binaural += oaconvolve(zone_signals[zone : zone + 1], brir, mode="full", axes=-1)[:, :length]
        timings[source_id] = round(time.perf_counter() - source_started, 3)
        if progress is not None:
            progress(source_id)
        return binaural

    output = np.zeros((2, length), dtype=np.float32)
    workers = max(1, min(len(sources), RENDER_WORKERS))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="spatial-render") as executor:
        futures = [executor.submit(render_one, index, source_id, stereo)
                   for index, (source_id, stereo) in enumerate(sources)]
        try:
            for future in futures:
                rendered = future.result()
                if rendered is not None:
                    output += rendered
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    return output


def render_conductor_scene(
    mix_input: np.ndarray,
    sample_rate: int,
    stem_paths: list[Path] | None = None,
    *,
    cancel: Callable[[], None] | None = None,
    progress: ProgressCallback | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Render the binaural conductor-podium scene. Returns ((2, n) float32, report)."""
    started = time.perf_counter()
    mix = _to_stereo(mix_input)
    length = mix.shape[1]
    model, direct, ambient, late_brirs = scene_kernels(sample_rate)
    # The original's loudness and spectrum are measured on the CPU while the
    # scene renders (on the GPU when there is one).
    reference_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spatial-reference")
    reference_future = reference_pool.submit(
        lambda: (integrated_loudness_bs1770(mix.T, sample_rate), third_octave_levels(mix, sample_rate)))
    reference_pool.shutdown(wait=False)
    sources = load_scene_sources(mix, sample_rate, stem_paths or [])
    late_input = np.zeros((2, length), dtype=np.float32)
    timings: dict[str, float] = {}

    for source_id, stereo in sources:
        scene = STEM_SCENES.get(source_id, STEM_SCENES["other"])
        late_input += stereo * (LATE_REFERENCE_GAIN * scene.late * scene.distance / LATE_REFERENCE_DISTANCE)

    device = select_render_device()
    output = None
    if device is not None:
        try:
            output = _render_sources_gpu(sources, sample_rate, model, direct, ambient, device, cancel)
            spatial_render_gpu.convolve_add(output, late_input, late_brirs, device)
            timings["device"] = "cuda"
        except Exception as exc:  # noqa: BLE001 - CUDA OOM or driver trouble: use the CPU path
            if isinstance(exc, AnalysisCancelledError):
                raise
            LOGGER.warning("CUDA spatial render failed (%s); falling back to the CPU renderer", exc)
            device = None
            output = None
            _release_gpu_memory()
    if output is None:
        output = _render_sources_cpu(sources, sample_rate, model, direct, ambient, timings, cancel, progress)
        if cancel is not None:
            cancel()
        for channel in range(2):
            output += oaconvolve(late_input[channel : channel + 1], late_brirs[channel], mode="full",
                                 axes=-1)[:, :length]
        timings["device"] = "cpu"
    source_ids = [source_id for source_id, _ in sources]
    del sources

    # Remove the HRTF model's frontal propagation delay so the render stays
    # sample-aligned with the original mix and its stems.
    shift = int(round(model.centre_delay_samples(sample_rate)))
    if shift > 0:
        output = np.pad(output[:, shift:], ((0, 0), (0, shift)))

    # Two passes: the second removes what the first FIR's finite resolution left.
    reference_lufs, (centres, reference_db) = reference_future.result()
    correction = None
    for _ in range(2):
        if device is not None:
            _, rendered_db = spatial_render_gpu.third_octave_levels(output, sample_rate, device)
        else:
            _, rendered_db = third_octave_levels(output, sample_rate)
        impulse, step = spectral_match_from_levels(centres, reference_db, rendered_db, sample_rate)
        output = (spatial_render_gpu.apply_linear_phase(output, impulse, device) if device is not None
                  else apply_linear_phase(output, impulse))
        correction = step if correction is None else correction + step

    rendered_lufs = integrated_loudness_bs1770(output.T, sample_rate)
    loudness_gain_db = float(np.clip(reference_lufs - rendered_lufs, -24.0, 24.0)) if reference_lufs > -70 else 0.0
    output *= 10 ** (loudness_gain_db / 20)
    true_peak_db = db(spatial_render_gpu.true_peak_8x(output, device) if device is not None
                      else estimate_true_peak_8x(output.T))
    headroom_db = min(0.0, TRUE_PEAK_CEILING_DB - true_peak_db)
    if headroom_db < 0:
        output *= 10 ** (headroom_db / 20)
    # Pure gains: the loudness moves by exactly the applied dB.
    final_lufs = rendered_lufs + loudness_gain_db + headroom_db
    report = {
        "version": SPATIAL_RENDER_VERSION,
        "sampleRate": int(sample_rate),
        "sources": source_ids,
        "referenceLufs": round(reference_lufs, 2),
        "renderLufs": round(final_lufs, 2),
        "truePeakDb": round(true_peak_db + headroom_db, 2),
        "peakHeadroomGainDb": round(headroom_db, 2),
        # Original playback is lowered by the same amount so A/B stays level-matched.
        "originalMatchGainDb": round(headroom_db, 2) if reference_lufs > -70 else 0.0,
        "spectralCorrectionDb": {
            f"{centre:.0f}": round(float(value), 2) for centre, value in zip(centres, correction)
        },
        "renderSeconds": round(time.perf_counter() - started, 3),
        "device": timings.pop("device", "cpu"),
        "sourceSeconds": timings,
        "durationSeconds": round(length / sample_rate, 3),
    }
    return output.astype(np.float32), report


# ---------------------------------------------------------------------------
# Pipeline entry
# ---------------------------------------------------------------------------


def spatial_render_cache_dir(output_dir: Path, cache_key: str) -> Path:
    safe = "".join(character for character in cache_key if character.isalnum())[:40] or "render"
    return output_dir / "_cache" / "spatial" / safe


def render_spatial_scene_for_analysis(
    input_path: Path,
    output_dir: Path,
    *,
    cache_key: str,
    stem_relative_paths: list[str],
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Render (or reuse) the offline binaural scene and describe it for the frontend."""
    stem_digest = hashlib.sha256("|".join(sorted(stem_relative_paths)).encode("utf-8")).hexdigest()[:12]
    entry = spatial_render_cache_dir(output_dir, f"{cache_key[:28]}{stem_digest}")
    audio_path = entry / f"{SPATIAL_RENDER_VERSION}.flac"
    report_path = entry / f"{SPATIAL_RENDER_VERSION}.json"
    relative = str(audio_path.relative_to(output_dir)).replace("\\", "/")
    if audio_path.exists() and report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            entry.touch(exist_ok=True)
            return {"status": "completed", "cached": True, "path": relative, **report}
        except (OSError, ValueError):
            pass

    def cancel() -> None:
        raise_if_cancelled(cancel_event)

    data, sample_rate = load_audio(input_path)
    stem_paths = [output_dir / path for path in stem_relative_paths]
    stem_paths = [path for path in stem_paths if path.exists()]
    rendered, report = render_conductor_scene(data, sample_rate, stem_paths, cancel=cancel)
    cancel()
    entry.mkdir(parents=True, exist_ok=True)
    prune_demucs_cache(entry.parent, keep=entry)
    temporary = entry / f".{SPATIAL_RENDER_VERSION}.{time.time_ns()}.flac"
    try:
        sf.write(str(temporary), rendered.T, sample_rate, subtype="PCM_24", format="FLAC")
        temporary.replace(audio_path)
        report_path.write_text(json.dumps(report), encoding="utf-8")
    finally:
        temporary.unlink(missing_ok=True)
    return {"status": "completed", "cached": False, "path": relative, **report}


# Imported last: the CUDA module reads this module's constants and helpers.
from backend import spatial_render_gpu  # noqa: E402
