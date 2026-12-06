"""CUDA implementation of the conductor-scene renderer.

Same algorithm and constants as the NumPy path in ``spatial_render``; only the
execution differs:

* all stems and the residual are processed together, one STFT chunk at a time;
* the binaural direct/ambient spectra of every source are summed before the
  inverse FFT (the operation is linear), so one inverse transform serves all;
* early reflections are applied per chunk in the frequency domain, summed over
  every source zone before one inverse FFT;
* the late field, the spectral-match FIR and the true-peak meter run as GPU
  FFT/1-D convolutions.

The NumPy path stays the reference and the fallback when CUDA is missing or
runs out of memory.
"""
from __future__ import annotations

import math
from typing import Callable

import numpy as np

from backend import spatial_render as sr

try:  # torch ships with the Demucs extra; the renderer works without it.
    import torch
    import torch.nn.functional as F
except Exception:  # noqa: BLE001
    torch = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

GPU_CHUNK_FRAMES = 512


def cuda_device() -> "torch.device | None":
    if torch is None:
        return None
    try:
        return torch.device("cuda") if torch.cuda.is_available() else None
    except Exception:  # noqa: BLE001
        return None


def _next_pow2(value: int) -> int:
    return 1 << int(math.ceil(math.log2(max(2, value))))


def _smooth_bins(values: "torch.Tensor", kernel: "torch.Tensor") -> "torch.Tensor":
    """Edge-replicating smoothing along the last (frequency) axis."""
    shape = values.shape
    pad = kernel.numel() // 2
    flat = values.reshape(-1, 1, shape[-1])
    flat = F.pad(flat, (pad, pad), mode="replicate")
    return F.conv1d(flat, kernel.view(1, 1, -1)).reshape(shape)


def _scan(values: "torch.Tensor", coefficients: "torch.Tensor", initial: "torch.Tensor",
          block: int = 32) -> tuple["torch.Tensor", "torch.Tensor"]:
    """Solve s_t = a_t * s_{t-1} + (1 - a_t) * x_t along frames in parallel blocks.

    values: (S, F, C, K); coefficients: (S, F, K) in (0, 1); initial: (S, C, K).
    Inside a block, s_t = P_t (s_0 + sum_{k<=t} (1 - a_k) x_k / P_k) with P the
    running product of a: two cumulative sums instead of a frame loop.
    """
    frames = values.shape[1]
    out = torch.empty_like(values)
    state = initial
    for first in range(0, frames, block):
        x = values[:, first : first + block]
        a = coefficients[:, first : first + block]
        log_product = torch.cumsum(torch.log(a), dim=1).unsqueeze(2)  # (S, B, 1, K)
        # a >= 0.38 per frame, so 1/P stays below ~1e14 over 32 frames: safe in float32.
        scaled = torch.cumsum((1 - a).unsqueeze(2) * x * torch.exp(-log_product), dim=1)
        result = torch.exp(log_product) * (state.unsqueeze(1) + scaled)
        out[:, first : first + x.shape[1]] = result
        state = result[:, -1]
    return out, state


def _segment(stereo: np.ndarray, start: int, length: int) -> np.ndarray:
    """Samples [start, start+length) of `stereo`, zero outside the signal."""
    out = np.zeros((2, length), dtype=np.float32)
    begin = max(0, start)
    end = min(stereo.shape[1], start + length)
    if end > begin:
        out[:, begin - start : end - start] = stereo[:, begin:end]
    return out


def render_direct_and_early(
    sources: list[tuple[str, np.ndarray]],
    sample_rate: int,
    direct: sr.DirectTable,
    ambient: np.ndarray,
    early: list[list[np.ndarray]],
    device: "torch.device",
    cancel: Callable[[], None] | None = None,
) -> np.ndarray:
    """Binaural direct + ambient + early reflections of every source, summed: (2, n)."""
    n = sources[0][1].shape[1]
    count = len(sources)
    bins = NFFT_BINS = sr.NFFT // 2 + 1
    freqs = np.fft.rfftfreq(sr.NFFT, d=1.0 / sample_rate)
    window = torch.from_numpy(sr._hann()).to(device)
    low_primary = torch.from_numpy(sr._low_frequency_primary_weight(freqs)).to(device)
    left_table = torch.from_numpy(direct.left).to(device)
    right_table = torch.from_numpy(direct.right).to(device)
    gain_table = torch.from_numpy(direct.gain).to(device)
    ambient_t = torch.from_numpy(ambient).to(device)
    smooth_kernel = torch.tensor([1, 2, 3, 4, 3, 2, 1], dtype=torch.float32, device=device) / 16.0
    pool_kernel = torch.from_numpy(sr.ONSET_POOL_KERNEL).to(device)
    bin_index = torch.arange(bins, device=device)
    zone_centres = torch.tensor(sr.ZONE_CENTERS_DEG, dtype=torch.float32, device=device)
    slow = math.exp(-sr.HOP / (sr.PAE_TIME_CONSTANT_S * sample_rate))
    fast = math.exp(-sr.HOP / (max(sr.PAE_ONSET_ATTACK_S, 1e-4) * sample_rate))
    onsets = sr.PAE_ONSET_ATTACK_S > 0

    zone_counts = [len(zones) for zones in early]
    zone_total = sum(zone_counts)
    early_taps = max(brir.shape[1] for zones in early for brir in zones)
    segment_max = (GPU_CHUNK_FRAMES - 1) * sr.HOP + sr.NFFT
    early_fft = _next_pow2(segment_max + early_taps)
    early_spectra = torch.stack([
        torch.fft.rfft(torch.from_numpy(brir).to(device), n=early_fft) for zones in early for brir in zones
    ])  # (zones, 2, bins)

    frame_total = (n + sr.WINDOW) // sr.HOP + 1
    padded_length = n + 2 * sr.WINDOW + sr.NFFT
    output = np.zeros((2, padded_length + early_fft), dtype=np.float32)
    state = torch.zeros((count, 4, bins), dtype=torch.float32, device=device)
    reference_state = torch.zeros((count, 1, bins), dtype=torch.float32, device=device)
    reference_last = torch.zeros((count, 1, bins), dtype=torch.float32, device=device)

    for first in range(0, frame_total, GPU_CHUNK_FRAMES):
        if cancel is not None:
            cancel()
        last = min(frame_total, first + GPU_CHUNK_FRAMES)
        frames_n = last - first
        start = first * sr.HOP
        length = (frames_n - 1) * sr.HOP + sr.WINDOW
        # Padded coordinate p maps to signal sample p - WINDOW.
        block = np.stack([_segment(stereo, start - sr.WINDOW, length) for _, stereo in sources])
        signal = torch.from_numpy(block).to(device)
        frames = signal.unfold(-1, sr.WINDOW, sr.HOP) * window  # (S, 2, F, W)
        spectrum = torch.fft.rfft(frames, n=sr.NFFT)  # (S, 2, F, K)
        left, right = spectrum[:, 0], spectrum[:, 1]
        power_left = left.real.square() + left.imag.square()
        power_right = right.real.square() + right.imag.square()
        cross = left * right.conj()
        observed = torch.stack([power_left, power_right, cross.real, cross.imag], dim=2)  # (S, F, 4, K)

        total = power_left + power_right
        if onsets:
            reference, reference_state = _scan(
                total.unsqueeze(2), torch.full_like(total, slow), reference_state)
            reference = reference[:, :, 0]
            previous = torch.cat([reference_last, reference[:, :-1]], dim=1)
            reference_last = reference[:, -1:]
            onset = _smooth_bins(total, pool_kernel) > 3.0 * _smooth_bins(previous, pool_kernel)
            coefficients = torch.where(onset, fast, slow)
        else:
            coefficients = torch.full_like(total, slow)
        smoothed, state = _scan(observed, coefficients, state)

        smoothed = _smooth_bins(smoothed, smooth_kernel)
        r_ll, r_rr = smoothed[:, :, 0], smoothed[:, :, 1]
        cross_power = smoothed[:, :, 2].square() + smoothed[:, :, 3].square()
        cross_power = torch.clamp(cross_power - sr.PAE_COHERENCE_BIAS * r_ll * r_rr, min=0.0) / (
            1 - sr.PAE_COHERENCE_BIAS)
        ambient_power = torch.clamp(
            0.5 * ((r_ll + r_rr) - torch.sqrt((r_ll - r_rr).square() + 4 * cross_power)), min=0.0)
        primary_left_power = torch.clamp(r_ll - ambient_power, min=0.0)
        primary_right_power = torch.clamp(r_rr - ambient_power, min=0.0)
        mask_left = torch.clamp(primary_left_power / (r_ll + 1e-12), max=1.0)
        mask_right = torch.clamp(primary_right_power / (r_rr + 1e-12), max=1.0)
        mask_left = mask_left + (1 - mask_left) * low_primary
        mask_right = mask_right + (1 - mask_right) * low_primary

        gain_left = torch.sqrt(primary_left_power)
        gain_right = torch.sqrt(primary_right_power)
        pan = (gain_right - gain_left) / (gain_right + gain_left + 1e-12)
        azimuth = torch.atan(pan * math.tan(math.radians(30.0))) * (math.degrees(1.0) * sr.STAGE_SPREAD)
        azimuth = torch.clamp(azimuth, -sr.STAGE_LIMIT_DEG, sr.STAGE_LIMIT_DEG)
        table_index = torch.round(azimuth).to(torch.long) + 90

        primary_left = torch.sqrt(mask_left) * left
        primary_right = torch.sqrt(mask_right) * right
        summed = primary_left + primary_right
        summed_magnitude = summed.abs()
        magnitude = torch.sqrt(0.5 * (primary_left.abs().square() + primary_right.abs().square()))
        primary = torch.where(
            summed_magnitude > 1e-9,
            summed * (magnitude / torch.clamp(summed_magnitude, min=1e-20)),
            primary_left,
        )
        ambient_left = torch.sqrt(1 - mask_left) * left
        ambient_right = torch.sqrt(1 - mask_right) * right

        spatial = primary * gain_table[table_index]
        ear_left = (spatial * left_table[table_index, bin_index]).sum(0)
        ear_left += (ambient_left * ambient_t[0, 0] + ambient_right * ambient_t[1, 0]).sum(0)
        ear_right = (spatial * right_table[table_index, bin_index]).sum(0)
        ear_right += (ambient_left * ambient_t[0, 1] + ambient_right * ambient_t[1, 1]).sum(0)
        del spatial, ambient_left, ambient_right, spectrum, left, right, observed, smoothed

        zone_spectra = []
        for source_index, zones in enumerate(zone_counts):
            if zones == 1:
                zone_spectra.append(primary[source_index].unsqueeze(0))
            else:
                clipped = torch.clamp(azimuth[source_index], zone_centres[0], zone_centres[-1])
                spacing = float(sr.ZONE_CENTERS_DEG[1] - sr.ZONE_CENTERS_DEG[0])
                weights = torch.sqrt(torch.clamp(
                    1.0 - (clipped.unsqueeze(0) - zone_centres.view(-1, 1, 1)).abs() / spacing, 0.0, 1.0))
                zone_spectra.append(primary[source_index].unsqueeze(0) * weights)
        spectra = torch.cat([torch.stack([ear_left, ear_right]), *zone_spectra])  # (2+Z, F, K)

        frames_time = torch.fft.irfft(spectra, n=sr.NFFT)  # (2+Z, F, NFFT)
        segment_length = (frames_n - 1) * sr.HOP + sr.NFFT
        overlap = F.fold(
            frames_time.transpose(1, 2),
            output_size=(1, segment_length),
            kernel_size=(1, sr.NFFT),
            stride=(1, sr.HOP),
        ).reshape(2 + zone_total, segment_length) * 0.5
        segment = torch.zeros((2, segment_length + early_taps), dtype=torch.float32, device=device)
        segment[:, :segment_length] = overlap[:2]
        zone_frequency = torch.fft.rfft(overlap[2:], n=early_fft)  # (Z, K)
        reflections = torch.fft.irfft(torch.einsum("zk,zek->ek", zone_frequency, early_spectra), n=early_fft)
        segment += reflections[:, : segment_length + early_taps]
        output[:, start : start + segment.shape[1]] += segment.cpu().numpy()
        del spectra, frames_time, overlap, zone_frequency, reflections, segment, primary

    return np.ascontiguousarray(output[:, sr.WINDOW : sr.WINDOW + n])


def convolve_add(output: np.ndarray, signal: np.ndarray, responses: np.ndarray,
                 device: "torch.device", block: int = 1 << 18) -> None:
    """output += sum_c signal[c] * responses[c] (responses: (C, 2, taps)), overlap-add on the GPU."""
    channels, length = signal.shape
    taps = responses.shape[-1]
    size = _next_pow2(block + taps)
    kernel = torch.fft.rfft(torch.from_numpy(np.ascontiguousarray(responses)).to(device), n=size)  # (C, 2, K)
    for start in range(0, length, block):
        piece = torch.from_numpy(np.ascontiguousarray(signal[:, start : start + block])).to(device)
        spectrum = torch.fft.rfft(piece, n=size)
        result = torch.fft.irfft(torch.einsum("ck,cek->ek", spectrum, kernel), n=size)
        end = min(length, start + piece.shape[1] + taps - 1)
        output[:, start:end] += result[:, : end - start].cpu().numpy()


def apply_linear_phase(signal: np.ndarray, impulse: np.ndarray, device: "torch.device") -> np.ndarray:
    """Same result as ``sr.apply_linear_phase`` (delay-compensated FIR on every channel)."""
    delay = (len(impulse) - 1) // 2
    padded = np.pad(signal, ((0, 0), (0, delay)))
    out = np.zeros_like(padded)
    responses = np.zeros((signal.shape[0], signal.shape[0], len(impulse)), dtype=np.float32)
    for channel in range(signal.shape[0]):
        responses[channel, channel] = impulse
    convolve_add(out, padded, responses, device)
    return np.ascontiguousarray(out[:, delay : delay + signal.shape[1]])


def true_peak_8x(samples: np.ndarray, device: "torch.device") -> float:
    """GPU version of ``audio_io.estimate_true_peak_8x`` (same 24-tap 8x interpolators)."""
    data = torch.from_numpy(np.ascontiguousarray(samples, dtype=np.float32)).to(device)
    data = data.reshape(-1, data.shape[-1]).unsqueeze(1)  # (C, 1, n)
    tap_count = 24
    half = tap_count // 2
    offsets = np.arange(-half + 1, half + 1, dtype=np.float64)
    window = np.blackman(tap_count)
    kernels = []
    for fraction in (index / 8 for index in range(1, 8)):
        kernel = np.sinc(offsets - fraction) * window
        kernels.append((kernel / np.sum(kernel))[::-1].copy())
    weight = torch.tensor(np.stack(kernels), dtype=torch.float32, device=device).unsqueeze(1)
    peak = float(data.abs().max())
    block = 1 << 22
    for start in range(0, data.shape[-1], block):
        piece = data[..., max(0, start - half) : start + block + half]
        peak = max(peak, float(F.conv1d(piece, weight).abs().max()))
    return max(peak, 1e-9)


def warm_up(device: "torch.device") -> None:
    """Create the CUDA context and FFT plans before the first render needs them."""
    probe = torch.zeros((2, 1, 2, sr.WINDOW), device=device)
    torch.fft.irfft(torch.fft.rfft(probe, n=sr.NFFT), n=sr.NFFT)
    torch.cuda.synchronize(device)


def third_octave_levels(signal: np.ndarray, sample_rate: int, device: "torch.device",
                        segment: int = 8192) -> tuple[np.ndarray, np.ndarray]:
    """GPU equivalent of ``sr.third_octave_levels`` (Welch: periodic Hann, 50 % overlap, mean removed)."""
    data = torch.from_numpy(np.ascontiguousarray(signal, dtype=np.float32)).to(device)
    window = torch.hann_window(segment, periodic=True, device=device)
    power = torch.zeros(segment // 2 + 1, dtype=torch.float64, device=device)
    count = 0
    block = 2048 * (segment // 2)
    for start in range(0, data.shape[-1] - segment + 1, block):
        piece = data[:, start : start + block + segment // 2]
        frames = piece.unfold(-1, segment, segment // 2)
        frames = frames - frames.mean(dim=-1, keepdim=True)
        spectrum = torch.fft.rfft(frames * window)
        power += (spectrum.real.square() + spectrum.imag.square()).sum(dim=(0, 1)).double()
        count += frames.shape[0] * frames.shape[1]
    power = (power / max(count, 1)).cpu().numpy()
    freqs = np.fft.rfftfreq(segment, d=1.0 / sample_rate)
    power[1:-1] *= 2  # one-sided, as scipy.signal.welch
    scale = 1.0 / (sample_rate * float((window.square().sum()).item()))
    power *= scale
    centres = sr.third_octave_centres()
    centres = centres[centres < sample_rate * 0.45]
    levels = []
    for centre in centres:
        mask = (freqs >= centre / 2 ** (1 / 6)) & (freqs < centre * 2 ** (1 / 6))
        levels.append(10 * math.log10(float(np.sum(power[mask])) + 1e-30))
    return centres, np.asarray(levels)
