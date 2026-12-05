import unittest

from radar.cpu import lookup_cpu, normalize_cpu


class CpuDatabaseTests(unittest.TestCase):
    def test_provider_model_spellings(self):
        cases = {
            "Intel(R) Core(TM) i5‑10400 CPU @ 2.90GHz": "Intel Core i5-10400",
            "12th Gen Intel(R) Core(TM) i7 12700 K": "Intel Core i7-12700K",
            "Intel® Core™ Ultra 7 265": "Intel Core Ultra 7 265",
            "Intel® Core™ Ultra 7 Processor 265": "Intel Core Ultra 7 265",
            "Intel® Core™ Ultra7-265KF": "Intel Core Ultra 7 265KF",
            "Intel Xeon-E 2386G 6c / 12t 3,5 GHz / 4,7 GHz": "Intel Xeon E-2386G",
            "Intel(R) Xeon(R) CPU E5-2620v4 @ 2.10 GHz": "Intel Xeon E5-2620 v4",
            "AMD Ryzen™ 9 7950 X-3D (16-Core Processor)": "AMD Ryzen 9 7950X3D",
            "Ryzen 9900X": "AMD Ryzen 9 9900X",
            "AMD EPYC 4345P 8 c / 16 t 3,8 GHz / 5,5 GHz": "AMD EPYC 4345P",
            "AMD EPYC™ 4345P - 8c / 16t - 3.8GHz / 5.3GHz": "AMD EPYC 4345P",
            "AMD EPYC 4465 P 12-Core Processor": "AMD EPYC 4465P",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(normalize_cpu(name), normalize_cpu(expected))
                self.assertEqual(lookup_cpu(name).model, expected)

    def test_model_variants_keep_their_own_profiles(self):
        bare = lookup_cpu("i5-10400")
        variant = lookup_cpu("i5-10400 F")
        self.assertNotEqual(bare.model, variant.model)
        self.assertNotEqual(bare.multi_core, variant.multi_core)
        ultra_variants = [lookup_cpu(f"Core Ultra 7 265{suffix}") for suffix in ("", "F", "K", "KF")]
        self.assertEqual(len({profile.multi_core for profile in ultra_variants}), 4)
        for unknown in ("i5-10400 T", "Core Ultra 7 265HX", "Ryzen 7 3700", "EPYC 4465", "EPYC 4585P"):
            with self.subTest(unknown=unknown):
                self.assertIsNone(lookup_cpu(unknown))

    def test_repeated_cpu_labels_use_one_profile(self):
        self.assertEqual(
            lookup_cpu("AMD EPYC 4345P + 2x EPYC 4345P 8-Core Processor"),
            lookup_cpu("EPYC 4345P"),
        )
        self.assertIsNone(lookup_cpu("AMD EPYC 4345P + AMD EPYC 4465P"))
        self.assertIsNone(lookup_cpu("Intel Xeon E5-2620 at 9950 MHz + unknown CPU"))

    def test_benchmark_scale_and_tiers(self):
        baseline = lookup_cpu("Intel Core i5-10400")
        self.assertEqual((baseline.single_core, baseline.multi_core, baseline.tier), (2556, 11951, "legacy"))
        self.assertTrue(baseline.source.startswith("https://www.cpubenchmark.net/"))
        self.assertEqual(lookup_cpu("Ryzen 7 5700X").tier, "value")
        self.assertLess(lookup_cpu("AMD EPYC 7232P").single_core, 2301)
        for model in ("Core Ultra 7 265", "Core Ultra 9 285K", "Ryzen 9 7950X3D", "Ryzen 9 9900X", "EPYC 4465P"):
            with self.subTest(model=model):
                profile = lookup_cpu(model)
                self.assertEqual(profile.tier, "modern")
                self.assertGreater(profile.single_core, baseline.single_core)
                self.assertGreater(profile.multi_core, baseline.multi_core)
