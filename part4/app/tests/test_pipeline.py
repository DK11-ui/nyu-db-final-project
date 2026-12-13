"""Data-driven module tests: detection, data quality, conform, drift, re-training, gates, registration, NLP."""
import shutil
from pathlib import Path
import pandas as pd
from django.conf import settings
from django.test import TransactionTestCase, TestCase
from core.models import CountyMeasure, ModelVersion, RateAdjustment, DataQualityResult, Document, DocumentCondition
from riskengine import pipeline, lake, training, registry
from riskengine.features import snapshot, psi
from riskengine.models import PipelineRun, DriftResult, CountyFactorDriver
from riskengine.nlp import extract
from workflow.models import WorkflowTask

P4 = Path(settings.BASE_DIR).parent
GOOD = P4 / "data_release" / "CHR_2026_supplement_GA_AL_FL_NJ_NY.csv"
BAD = P4 / "tests" / "fixtures" / "CHR_2026_supplement_BAD.csv"


def land(src, name, day="2026-12-12", folder="chr_supp"):
    d = lake.root() / "bronze" / folder / f"ingest_date={day}"
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, d / name)
    return d / name


class NLPTests(TestCase):
    def test_negation_and_experiencer(self):
        tags = extract("Type 2 diabetes on metformin. Denies chest pain. Family history: father with colon cancer. COPD ruled out.")
        self.assertEqual(tags, {"DIABETES": False, "CARDIOVASCULAR": True, "CHRONIC_RESP": True})

    def test_positive_mention_wins(self):
        self.assertEqual(extract("No asthma as a child. Asthma diagnosed 2021, uses inhaler."), {"CHRONIC_RESP": False})

    def test_part2_documents_reproduce(self):
        """The Part IV extractor gives the same tags as Part II for the four documents in the lake."""
        for doc in Document.objects.filter(doc_type__in=["APS", "UW_NOTE"]):
            stored = dict(DocumentCondition.objects.filter(document=doc).values_list("condition_id", "negated"))
            self.assertEqual(extract(lake.path_for(doc.storage_uri).read_text()), stored, doc.storage_uri)


class FeatureTests(TestCase):
    def test_snapshot_matches_part3_gold_table(self):
        df, periods = snapshot()
        gold = pd.read_csv(lake.root() / "gold" / "risk" / "county_features_wide.csv", dtype={"county_fips": str})
        m = df.merge(gold, on="county_fips", suffixes=("", "_g"))
        self.assertEqual(len(m), 376)
        for c in ("PLACES_DIABETES", "CHR_UNINSURED", "CHR_INCOME"):
            self.assertLess((m[c] - m[c + "_g"]).abs().max(), 1e-6, c)

    def test_psi(self):
        self.assertAlmostEqual(psi(range(100), range(100)), 0.0)
        self.assertGreater(psi(range(100), [x + 50 for x in range(100)]), 0.25)

    def test_v2_refit_reproduces_filed_factors(self):
        v2 = ModelVersion.objects.get(version="2.0")
        base = pd.read_csv(lake.path_for(v2.training_asset.storage_uri), dtype={"county_fips": str})
        geo = pd.read_csv(lake.root() / "silver" / "county_measures" / "geo_county.csv", dtype={"county_fips": str})
        res = training.train(geo.merge(base, on="county_fips"), registry.model_inputs(v2), importance_repeats=1)
        filed = dict(RateAdjustment.objects.filter(model=v2).values_list("county_id", "factor"))
        self.assertLess(max(abs(float(filed[f]) - round(float(x), 4)) for f, x in zip(res["df"].county_fips, res["factors"])), 1e-9)


class PipelineTests(TestCase):
    """Each test runs the real pipeline inside a rolled-back transaction (its own atomic blocks become savepoints)."""

    def tearDown(self):
        shutil.rmtree(lake.root() / "bronze" / "chr_supp", ignore_errors=True)

    def test_1_no_new_files_means_no_change(self):
        r = pipeline.run(trigger="TEST", user="t")
        self.assertEqual(r.status, "NO_CHANGE")

    def test_2_bad_file_is_blocked_and_routed_to_steward(self):
        land(BAD, "bad.csv")
        r = pipeline.run(trigger="TEST", user="t")
        self.assertEqual(r.status, "BLOCKED")
        failed = set(DataQualityResult.objects.filter(asset__storage_uri__endswith="bad.csv", passed=False).values_list("rule_name", flat=True))
        self.assertTrue({"values_within_published_range", "no_duplicate_county"} <= failed)
        self.assertTrue(WorkflowTask.objects.filter(role="STEWARD", status="OPEN").exists())
        self.assertFalse(CountyMeasure.objects.filter(period_year=2026).exists())
        self.assertEqual(pipeline.run(trigger="TEST", user="t").status, "NO_CHANGE")   # blocked file is not retried

    def test_3_new_release_retrains_and_waits_for_actuary(self):
        land(GOOD, GOOD.name)
        r = pipeline.run(trigger="TEST", user="t")
        self.assertEqual(r.status, "CANDIDATE", r.summary)
        self.assertEqual(CountyMeasure.objects.filter(period_year=2026).count(), 1123)   # 3 x 376 minus 5 suppressed values
        changed = set(DriftResult.objects.filter(run=r, changed_counties__gt=0).values_list("measure_id", flat=True))
        self.assertEqual(changed, {"CHR_UNINSURED", "CHR_FOOD_ENV", "CHR_FOOD_INSECURE"})
        m = r.candidate
        self.assertEqual((m.version, m.status), ("3.0", "CANDIDATE"))
        self.assertTrue(all(g["passed"] for g in m.metrics["gates"]))
        self.assertEqual(RateAdjustment.objects.filter(model=m, status="PROPOSED").count(), 376)
        self.assertEqual(CountyFactorDriver.objects.filter(model=m).count(), 376 * 14)
        self.assertTrue(WorkflowTask.objects.filter(role="ACTUARY", status="OPEN", instance__business_key=f"MODEL-{m.model_id}").exists())
        self.assertTrue((lake.root() / "gold" / "models" / "county_prevalence_v3_0_diabetes.joblib").exists())
        # the summary table pivots the LATEST period (Part IV fix of sp_refresh_county_features)
        from django.db import connection
        with connection.cursor() as c:
            c.execute("SELECT CHR_FOOD_ENV FROM mv_county_features WHERE CountyFIPS='01001'")
            self.assertAlmostEqual(float(c.fetchone()[0]), 7.1)
        self.assertEqual(pipeline.run(trigger="TEST", user="t").status, "NO_CHANGE")   # idempotent
