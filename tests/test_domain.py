from unittest import TestCase

from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply

CONTEXT = {"actor": "demo-viewer", "role": "viewer", "generation": 1, "revision": 1}


class WorkflowTests(TestCase):
    def result(self, query, records=RECORDS, policy=POLICY):
        return evaluate(query, records, policy, CONTEXT)

    def test_live_change_recomputes_result(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': 6,
 'region': 'DOCK',
 'need_by': 250}
        change = apply('quarantine_lot', {'lot': 'SF-01', 'version': 1, 'report': 'PAIR-77'}, RECORDS, POLICY, CONTEXT)
        by_id = {row["id"]: row for row in RECORDS}
        for record in change.get("changes", []):
            if record.get("withdrawn"):
                by_id.pop(record["id"], None)
            else:
                by_id[record["id"]] = record
        before = self.result(query)["items"]
        after = self.result(query, list(by_id.values()), change.get("policy", POLICY))["items"]
        key = lambda matches: matches[0]["id"] if matches else None
        self.assertEqual(key(after), 'SF-02')
        self.assertNotEqual(key(before), key(after))

    def test_lower_delivery_lease_uses_adapter(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': 6,
 'region': 'DOCK',
 'need_by': 200}
        result = self.result(query)
        self.assertEqual(result["items"][0]["routes"], ['adapter_registry', 'inspection_report'])

    def test_incompatible_drill_blocked(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': 6,
 'region': 'DOCK',
 'need_by': 250}
        result = self.result(query)
        self.assertEqual(result["excluded"]["fit_or_rating"], 1)

    def test_bad_supply_row_quarantined(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': 6,
 'region': 'DOCK',
 'need_by': 250}
        result = self.result(query)
        self.assertEqual(result["excluded"]["source_quarantine"], 1)

    def test_reserved_stock_reduces_capacity(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': 7,
 'region': 'DOCK',
 'need_by': 250}
        result = self.result(query)
        self.assertEqual(result["items"][0]["id"], 'SF-02')

    def test_narrow_thickness_constraint(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '11.49',
 'units': 6,
 'region': 'DOCK',
 'need_by': 250}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_boolean_units_rejected(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': True,
 'region': 'DOCK',
 'need_by': 250}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_no_region_eta(self):
        query = {'profile': 'PANEL-1',
 'pattern': 'PT-8',
 'grade': 4,
 'max_thickness': '12.5',
 'units': 6,
 'region': 'WEST',
 'need_by': 250}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_older_report_cannot_overwrite(self):
        payload = {'lot': 'SF-01', 'version': 2, 'report': 'PAIR-77'}
        with self.assertRaisesRegex(ValueError, '版本'):
            apply('quarantine_lot', payload, RECORDS, POLICY, CONTEXT)
