import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from backend import spatial_render as sr  # noqa: E402
from backend.audio_io import estimate_true_peak_8x, integrated_loudness_bs1770  # noqa: E402
import evaluate_spatial_render as ev  # noqa: E402

RATE = 48000


def noise(seconds: float, seed: int) -> np.ndarray:
    return ev.pink_noise(int(seconds * RATE), seed)


class SpatialRenderEngineTest(unittest.TestCase):
    def test_stft_engine_reconstructs_identity_scene(self) -> None:
        self.assertLess(ev.reconstruction_error_db(), -100.0)

    def test_panned_sources_localise_monotonically_and_symmetrically(self) -> None:
        results = ev.localisation()
        itd = [item["itdMs"] for item in results]
        ild = [item["ildDb"] for item in results]
        self.assertEqual(itd, sorted(itd))
        self.assertEqual(ild, sorted(ild))
        centre = results[len(results) // 2]
        self.assertAlmostEqual(centre["itdMs"], 0.0, places=3)
        self.assertAlmostEqual(centre["ildDb"], 0.0, places=1)
        self.assertGreater(results[-1]["itdMs"], 0.5)
        self.assertAlmostEqual(results[0]["itdMs"], -results[-1]["itdMs"], places=3)

    def test_late_field_is_diffuse_above_500_hz(self) -> None:
        iacc = ev.late_iacc()
        for band in ("500", "1000", "2000", "4000", "8000"):
            self.assertLess(iacc[band], 0.3, band)

    def test_every_stem_keeps_positive_clarity_and_depth_order(self) -> None:
        c80 = {stem: ev.clarity_c80(ev.system_response(stem)) for stem in ("vocals", "other", "drums")}
        for stem, value in c80.items():
            self.assertGreater(value, 1.0, stem)
        self.assertGreater(c80["vocals"], c80["other"])
        self.assertGreater(c80["other"], c80["drums"])

    def test_uncorrelated_input_goes_to_the_ambient_field(self) -> None:
        model = sr.get_hrtf_model()
        direct = sr.build_direct_table(model, RATE)
        ambient = sr.build_ambient_filters(model, RATE)
        stereo = np.stack([noise(1.0, 1), noise(1.0, 2)])
        _, zone = sr.render_source_stft(stereo, RATE, direct, ambient, 1)
        sos = ev.butter(4, 400, "highpass", fs=RATE, output="sos")
        primary = ev.sosfiltfilt(sos, zone[0])
        source = ev.sosfiltfilt(sos, stereo[0])
        # Mostly ambience: the primary carries far less than the input above the bass range.
        share = 10 * math.log10(np.mean(primary**2) / np.mean(source**2))
        self.assertLess(share, -6.0)


class SpatialRenderAlignmentTest(unittest.TestCase):
    def test_stem_lag_is_detected_and_undone(self) -> None:
        mix = np.stack([noise(3.0, 7), noise(3.0, 8)])
        self.assertEqual(sr.estimate_lag(mix, mix, RATE), 0)
        early = sr.shift_samples(mix, -37)
        self.assertEqual(sr.estimate_lag(mix, early, RATE), 37)
        realigned = sr.shift_samples(early, 37)
        np.testing.assert_allclose(realigned[:, 37:-37], mix[:, 37:-37])


class SpatialRenderSceneTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        rng = np.random.default_rng(5)
        length = int(4.0 * RATE)
        vocal = noise(4.0, 21) * 1.4
        guitar = noise(4.0, 22)
        drums = (rng.standard_normal(length) * (np.arange(length) % (RATE // 2) < 900)).astype(np.float32) * 0.5
        cls.stems = {
            "vocals": np.stack([vocal, vocal]),
            "other": np.stack([guitar * 0.95, guitar * 0.3]),
            "drums": np.stack([drums * 0.6, drums * 0.8]),
        }
        cls.mix = sum(cls.stems.values())
        cls.directory = tempfile.TemporaryDirectory()
        cls.paths = []
        for stem_id, data in cls.stems.items():
            path = Path(cls.directory.name) / f"{stem_id}.wav"
            sf.write(str(path), data.T, RATE, subtype="FLOAT")
            cls.paths.append(path)
        cls.render, cls.report = sr.render_conductor_scene(cls.mix.T, RATE, cls.paths)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.directory.cleanup()

    def test_render_keeps_length_and_is_finite(self) -> None:
        self.assertEqual(self.render.shape, (2, self.mix.shape[1]))
        self.assertTrue(np.all(np.isfinite(self.render)))
        self.assertEqual(self.report["sources"], ["vocals", "other", "drums", "residual"])

    def test_render_matches_original_spectrum_within_one_db(self) -> None:
        centres, mix_db = sr.third_octave_levels(self.mix, RATE)
        _, render_db = sr.third_octave_levels(self.render, RATE)
        band = (centres >= 40) & (centres <= 16000)
        deviation = render_db[band] - mix_db[band]
        deviation -= np.mean(deviation)
        self.assertLess(float(np.max(np.abs(deviation))), 1.0)

    def test_render_matches_loudness_and_respects_true_peak(self) -> None:
        mix_lufs = integrated_loudness_bs1770(self.mix.T, RATE)
        render_lufs = integrated_loudness_bs1770(self.render.T, RATE)
        peak = 20 * math.log10(estimate_true_peak_8x(self.render.T))
        self.assertLessEqual(peak, -0.95)
        expected = mix_lufs + self.report["peakHeadroomGainDb"]
        self.assertAlmostEqual(render_lufs, expected, delta=0.3)
        self.assertEqual(self.report["originalMatchGainDb"], self.report["peakHeadroomGainDb"])

    def test_render_stays_time_aligned_with_the_mix(self) -> None:
        mono_mix = self.mix.mean(axis=0)
        mono_render = self.render.mean(axis=0)
        size = 1 << int(math.ceil(math.log2(mono_mix.size * 2)))
        corr = np.fft.irfft(np.fft.rfft(mono_render, size) * np.conj(np.fft.rfft(mono_mix, size)), size)
        window = 64
        lags = np.concatenate([corr[-window:], corr[: window + 1]])
        self.assertLessEqual(abs(int(np.argmax(lags)) - window), 2)

    def test_render_entry_caches_flac_with_report(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            output_dir = Path(workspace)
            source = output_dir / "song.wav"
            sf.write(str(source), self.mix.T[: RATE * 2], RATE, subtype="FLOAT")
            first = sr.render_spatial_scene_for_analysis(
                source, output_dir, cache_key="abc123", stem_relative_paths=[]
            )
            self.assertEqual(first["status"], "completed")
            self.assertFalse(first["cached"])
            self.assertTrue(first["path"].startswith("_cache/spatial/"))
            data, rate = sf.read(str(output_dir / first["path"]), always_2d=True)
            self.assertEqual((rate, data.shape[1]), (RATE, 2))
            second = sr.render_spatial_scene_for_analysis(
                source, output_dir, cache_key="abc123", stem_relative_paths=[]
            )
            self.assertTrue(second["cached"])
            self.assertEqual(second["path"], first["path"])


@unittest.skipUnless(sr.spatial_render_gpu.cuda_device() is not None, "CUDA not available")
class SpatialRenderGpuTest(unittest.TestCase):
    def test_gpu_render_matches_cpu_reference(self) -> None:
        import os

        length = int(3.0 * RATE)
        vocal = noise(3.0, 41)
        wide = np.stack([noise(3.0, 42), noise(3.0, 43)]) * 0.4
        mix = np.stack([vocal, vocal * 0.7]) + wide
        previous = os.environ.get("SPATIAL_RENDER_DEVICE")
        try:
            os.environ["SPATIAL_RENDER_DEVICE"] = "cpu"
            cpu, cpu_report = sr.render_conductor_scene(mix.T, RATE)
            os.environ["SPATIAL_RENDER_DEVICE"] = "auto"
            gpu, gpu_report = sr.render_conductor_scene(mix.T, RATE)
        finally:
            if previous is None:
                os.environ.pop("SPATIAL_RENDER_DEVICE", None)
            else:
                os.environ["SPATIAL_RENDER_DEVICE"] = previous
        self.assertEqual((cpu_report["device"], gpu_report["device"]), ("cpu", "cuda"))
        self.assertEqual(gpu.shape, (2, length))
        error = 20 * math.log10(np.sqrt(np.mean((gpu - cpu) ** 2)) / np.sqrt(np.mean(cpu**2)))
        # Float32 GPU vs CPU arithmetic can flip a borderline onset decision; the
        # residual stays far below audibility.
        self.assertLess(error, -50.0)

    def test_gpu_third_octave_levels_match_welch(self) -> None:
        device = sr.spatial_render_gpu.cuda_device()
        signal = np.stack([noise(4.0, 51), noise(4.0, 52)])
        _, cpu = sr.third_octave_levels(signal, RATE)
        _, gpu = sr.spatial_render_gpu.third_octave_levels(signal, RATE, device)
        self.assertLess(float(np.max(np.abs(cpu - gpu))), 1e-3)

    def test_gpu_true_peak_matches_meter(self) -> None:
        device = sr.spatial_render_gpu.cuda_device()
        signal = np.stack([noise(2.0, 61), noise(2.0, 62)]) * 3
        self.assertAlmostEqual(
            sr.spatial_render_gpu.true_peak_8x(signal, device), estimate_true_peak_8x(signal.T), places=4)


if __name__ == "__main__":
    unittest.main()
