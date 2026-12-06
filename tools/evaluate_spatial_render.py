"""Objective checks for the offline conductor-podium binaural renderer.

Usage:
    python tools/evaluate_spatial_render.py [--mix original.wav --render render.flac]

Without arguments it measures the renderer itself with synthetic signals:

* localisation: ITD/ILD of panned noise must grow monotonically with pan;
* late field: interaural cross-correlation (IACC) of the synthetic late tail;
* clarity: C80 of the full system response for a centred source per stem;
* reconstruction: the STFT engine with an identity scene returns its input.

With --mix/--render it also reports the 1/3-octave spectral deviation, loudness,
true peak and peak-to-loudness ratio of a finished render against its source.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
from scipy.signal import butter, sosfiltfilt

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import spatial_render as sr  # noqa: E402
from backend.audio_io import estimate_true_peak_8x, integrated_loudness_bs1770, load_audio  # noqa: E402

RATE = 48000


def pink_noise(length: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    spectrum = np.fft.rfft(rng.standard_normal(length))
    freqs = np.fft.rfftfreq(length, 1 / RATE)
    spectrum[1:] /= np.sqrt(freqs[1:])
    spectrum[0] = 0
    noise = np.fft.irfft(spectrum, n=length)
    return (noise / np.std(noise) * 0.1).astype(np.float32)


def interaural_lag_ms(left: np.ndarray, right: np.ndarray, rate: int) -> float:
    sos = butter(4, 1200, "lowpass", fs=rate, output="sos")
    a = sosfiltfilt(sos, left)
    b = sosfiltfilt(sos, right)
    max_lag = int(0.0012 * rate)
    n = 1 << int(math.ceil(math.log2(len(a) * 2)))
    corr = np.fft.irfft(np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n)), n)
    corr = np.concatenate([corr[-max_lag:], corr[: max_lag + 1]])
    lag = int(np.argmax(corr)) - max_lag
    # Positive: the right ear leads, i.e. the source is to the right.
    return lag / rate * 1000


def level_difference_db(left: np.ndarray, right: np.ndarray, rate: int) -> float:
    sos = butter(4, [1500, 8000], "bandpass", fs=rate, output="sos")
    a = sosfiltfilt(sos, left)
    b = sosfiltfilt(sos, right)
    return 10 * math.log10((np.mean(b**2) + 1e-20) / (np.mean(a**2) + 1e-20))


def localisation() -> list[dict[str, float]]:
    model = sr.get_hrtf_model()
    direct = sr.build_direct_table(model, RATE)
    ambient = sr.build_ambient_filters(model, RATE)
    results = []
    for pan in (-1.0, -0.6, -0.3, 0.0, 0.3, 0.6, 1.0):
        theta = (pan + 1) * math.pi / 4
        mono = pink_noise(RATE * 2, 11)
        stereo = np.stack([mono * math.cos(theta), mono * math.sin(theta)])
        binaural, _ = sr.render_source_stft(stereo, RATE, direct, ambient, 1)
        core = slice(RATE // 4, RATE * 2 - RATE // 4)
        results.append({
            "pan": pan,
            "itdMs": round(interaural_lag_ms(binaural[0, core], binaural[1, core], RATE), 3),
            "ildDb": round(level_difference_db(binaural[0, core], binaural[1, core], RATE), 2),
        })
    return results


def late_iacc() -> dict[str, float]:
    model = sr.get_hrtf_model()
    late = sr.build_late_brirs(model, RATE)[0]
    tail = late[:, int(0.08 * RATE):]
    result = {}
    for centre in (250, 500, 1000, 2000, 4000, 8000):
        sos = butter(4, [centre / math.sqrt(2), centre * math.sqrt(2)], "bandpass", fs=RATE, output="sos")
        a = sosfiltfilt(sos, tail[0])
        b = sosfiltfilt(sos, tail[1])
        lag = int(0.001 * RATE)
        n = 1 << int(math.ceil(math.log2(len(a) * 2)))
        corr = np.fft.irfft(np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n)), n)
        corr = np.concatenate([corr[-lag:], corr[: lag + 1]])
        result[str(centre)] = round(float(np.max(np.abs(corr)) / math.sqrt(np.sum(a**2) * np.sum(b**2))), 3)
    return result


def system_response(stem_id: str) -> np.ndarray:
    """Binaural response of the whole renderer to a centred impulse (L = R)."""
    model = sr.get_hrtf_model()
    direct = sr.build_direct_table(model, RATE)
    scene = sr.STEM_SCENES[stem_id]
    length = int(2.8 * RATE)
    response = np.zeros((2, length))
    head = np.fft.irfft(np.stack([direct.left[90], direct.right[90]]) * direct.gain[90], n=sr.NFFT, axis=1)
    response[:, : sr.NFFT] += head
    early = sr.build_early_brir(model, RATE, scene, 0.0, seed=1)
    response[:, : early.shape[1]] += early[:, : length]
    late = sr.build_late_brirs(model, RATE)
    send = sr.LATE_REFERENCE_GAIN * scene.late * scene.distance / sr.LATE_REFERENCE_DISTANCE
    tail = (late[0] + late[1]) * send
    response[:, : tail.shape[1]] += tail[:, :length]
    return response


def mid_band_energy(response: np.ndarray) -> np.ndarray:
    """Energy envelope in the 500 Hz-2 kHz range used for ISO 3382 single-number C80."""
    sos = butter(4, [354, 2828], "bandpass", fs=RATE, output="sos")
    return np.sum(sosfiltfilt(sos, response, axis=1) ** 2, axis=0)


def clarity_c80(response: np.ndarray) -> float:
    energy = mid_band_energy(response)
    onset = int(np.argmax(energy > np.max(energy) * 1e-3))
    split = onset + int(0.08 * RATE)
    return 10 * math.log10(np.sum(energy[:split]) / max(np.sum(energy[split:]), 1e-20))


def direct_to_reverberant(response: np.ndarray) -> float:
    energy = mid_band_energy(response)
    onset = int(np.argmax(energy > np.max(energy) * 1e-3))
    split = onset + int(0.004 * RATE)
    return 10 * math.log10(np.sum(energy[:split]) / max(np.sum(energy[split:]), 1e-20))


def reconstruction_error_db() -> float:
    """Identity scene: unit left/right tables and no ambience must return the input."""
    freqs = np.fft.rfftfreq(sr.NFFT, 1 / RATE)
    ones = np.ones((181, freqs.size), dtype=np.complex64)
    identity = sr.DirectTable(ones, ones, np.ones(181, dtype=np.float32))
    ambient = np.zeros((2, 2, freqs.size), dtype=np.complex64)
    mono = pink_noise(RATE, 3)
    stereo = np.stack([mono, mono])
    binaural, _ = sr.render_source_stft(stereo, RATE, identity, ambient, 1)
    error = binaural[0] - mono
    return 20 * math.log10(np.sqrt(np.mean(error**2)) / np.sqrt(np.mean(mono**2)) + 1e-20)


def compare_files(mix_path: Path, render_path: Path) -> dict[str, object]:
    mix, rate = load_audio(mix_path)
    render, render_rate = load_audio(render_path)
    if rate != render_rate:
        raise SystemExit("Sample rates differ")
    centres, mix_db = sr.third_octave_levels(mix.T, rate)
    _, render_db = sr.third_octave_levels(render.T, rate)
    deviation = render_db - mix_db
    band = (centres >= 40) & (centres <= 16000)
    deviation = deviation - float(np.mean(deviation[band]))
    mix_lufs = integrated_loudness_bs1770(mix, rate)
    render_lufs = integrated_loudness_bs1770(render, rate)
    mix_peak = 20 * math.log10(estimate_true_peak_8x(mix))
    render_peak = 20 * math.log10(estimate_true_peak_8x(render))
    return {
        "spectralDeviationDb": {f"{c:.0f}": round(float(v), 2) for c, v in zip(centres[band], deviation[band])},
        "maxAbsDeviationDb": round(float(np.max(np.abs(deviation[band]))), 2),
        "mixLufs": round(mix_lufs, 2),
        "renderLufs": round(render_lufs, 2),
        "mixTruePeakDb": round(mix_peak, 2),
        "renderTruePeakDb": round(render_peak, 2),
        "mixPlrDb": round(mix_peak - mix_lufs, 2),
        "renderPlrDb": round(render_peak - render_lufs, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mix", type=Path)
    parser.add_argument("--render", type=Path)
    args = parser.parse_args()
    report: dict[str, object] = {
        "reconstructionErrorDb": round(reconstruction_error_db(), 1),
        "localisation": localisation(),
        "lateIacc": late_iacc(),
        "clarity": {
            stem: {
                "c80Db": round(clarity_c80(system_response(stem)), 2),
                "drrDb": round(direct_to_reverberant(system_response(stem)), 2),
            }
            for stem in ("vocals", "piano", "other", "drums", "bass")
        },
    }
    if args.mix and args.render:
        report["files"] = compare_files(args.mix, args.render)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
