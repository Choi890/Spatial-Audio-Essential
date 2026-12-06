import unittest

import numpy as np

from backend.features import (
    AnalysisFrames,
    estimate_tempo_with_confidence,
    normalize_curve,
    spectral_flux,
    spectral_rolloff,
)


class FeatureWorkspaceTests(unittest.TestCase):
    def test_spectral_flux_matches_unmodified_reference(self):
        rng = np.random.default_rng(237)
        for order in ("C", "F"):
            magnitude = np.array(rng.random((513, 1027), dtype=np.float32), order=order)
            logged = np.log1p(magnitude)
            diff = np.diff(logged, axis=1, prepend=logged[:, :1])
            expected = normalize_curve(np.mean(np.maximum(diff, 0), axis=0))
            np.testing.assert_array_equal(spectral_flux(magnitude), expected)

    def test_rolloff_matches_full_cumulative_spectrum(self):
        rng = np.random.default_rng(721)
        for order in ("C", "F"):
            for frames in (0, 1, 255, 256, 257, 1027):
                power = np.array(rng.random((513, frames), dtype=np.float32), order=order)
                if frames:
                    power[:, 0] = 0
                freqs = np.linspace(0, 11025, 513)
                cumulative = np.cumsum(power, axis=0)
                threshold = cumulative[-1] * 0.85
                indices = np.argmax(cumulative >= threshold[None, :], axis=0)
                expected = freqs[indices].astype(np.float32)
                np.testing.assert_array_equal(spectral_rolloff(power, freqs, 0.85), expected)

    @staticmethod
    def _click_track(bpm: float, seconds: float, sample_rate: int = 22050) -> np.ndarray:
        rng = np.random.default_rng(int(bpm * 10))
        samples = rng.standard_normal(int(sample_rate * seconds)).astype(np.float32) * 0.01
        click = (np.hanning(400) * np.sin(np.arange(400) * 0.5)).astype(np.float32)
        period = sample_rate * 60 / bpm
        for beat in range(int(len(samples) / period)):
            start = int(beat * period)
            samples[start:start + 400] += click[: len(samples) - start]
        return samples

    def test_tempo_is_accurate_on_long_tracks(self):
        # The display timeline hop reaches 4096+ samples on long tracks, which used to
        # quantize tempo to a handful of values (e.g. 128 BPM reported as 64.6).
        for bpm in (92, 100, 120, 128, 140, 174):
            with self.subTest(bpm=bpm):
                tempo, confidence = estimate_tempo_with_confidence(self._click_track(bpm, 180), 22050)
                self.assertLess(abs(tempo - bpm) / bpm, 0.03)
                self.assertGreater(confidence, 0.5)

    def test_tempo_confidence_is_low_without_periodicity(self):
        noise = np.random.default_rng(3).standard_normal(22050 * 30).astype(np.float32) * 0.1
        _, confidence = estimate_tempo_with_confidence(noise, 22050)
        self.assertLess(confidence, 0.2)

    def test_tempo_handles_silence_and_short_input(self):
        self.assertEqual(estimate_tempo_with_confidence(np.zeros(22050 * 5, np.float32), 22050), (0.0, 0.0))
        self.assertEqual(estimate_tempo_with_confidence(np.ones(300, np.float32), 22050), (0.0, 0.0))
        self.assertEqual(estimate_tempo_with_confidence(np.zeros(0, np.float32), 22050), (0.0, 0.0))

    def test_direct_band_contraction_matches_weighted_spectrogram(self):
        rng = np.random.default_rng(23)
        for order in ("C", "F"):
            power = np.array(rng.random((2049, 250), dtype=np.float32), order=order)
            weights = rng.random(2049, dtype=np.float32)
            expected = np.sum(power * weights[:, None], axis=0)
            actual = np.einsum("ij,i->j", power, weights, optimize=False)
            np.testing.assert_allclose(actual, expected, rtol=2e-6, atol=1e-6)

    def test_blocked_features_equal_independent_scalar_frames(self):
        rng = np.random.default_rng(641)
        for size, n_fft, hop in [(0, 15, 4), (3, 16, 5), (9000, 32, 7), (5000, 31, 9)]:
            with self.subTest(size=size, n_fft=n_fft):
                samples = rng.normal(size=size).astype(np.float32)
                workspace = AnalysisFrames(samples, n_fft, hop)
                padded = np.pad(samples, (n_fft // 2, n_fft // 2))
                if len(padded) < n_fft:
                    padded = np.pad(padded, (0, n_fft - len(padded)))
                frames = [padded[i:i + n_fft] for i in range(0, len(padded) - n_fft + 1, hop)]
                spectra = np.stack([np.abs(np.fft.rfft(frame * np.hanning(n_fft).astype(np.float32)))
                                    for frame in frames], axis=1).astype(np.float32)
                rms = np.array([np.sqrt(np.mean(frame * frame) + 1e-12) for frame in frames], dtype=np.float32)
                zcr = np.array([np.mean(np.signbit(frame[1:]) != np.signbit(frame[:-1]))
                                for frame in frames], dtype=np.float32)
                np.testing.assert_array_equal(workspace.magnitude(), spectra)
                np.testing.assert_array_equal(workspace.rms(), rms)
                np.testing.assert_array_equal(workspace.zero_crossings(), zcr)
                self.assertTrue(np.shares_memory(workspace.frames, workspace.padded))
                self.assertFalse(workspace.frames.flags.writeable)

    def test_single_sample_windows_have_no_zero_crossings(self):
        workspace = AnalysisFrames(np.array([-1, 1], dtype=np.float32), 1, 1)
        np.testing.assert_array_equal(workspace.zero_crossings(), [0, 0])


if __name__ == "__main__":
    unittest.main()
