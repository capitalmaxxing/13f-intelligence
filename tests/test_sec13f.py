import json
import unittest
from unittest.mock import patch, MagicMock
from xml.etree import ElementTree as ET
from urllib.error import HTTPError
import tempfile
from pathlib import Path

import sec13f as sec
from scripts import scan

def item(value=100, shares=10, option="", share_type="SH"):
    return dict(issuer="Example", cusip="123456789", **{"class":"COM"},
                option=option, shareType=share_type, discretion="SOLE", value=value, shares=shares)

def entry(value=100, shares=10):
    return f"""<infoTable><nameOfIssuer>Example</nameOfIssuer><titleOfClass>COM</titleOfClass>
    <cusip>123456789</cusip><value>{value}</value><shrsOrPrnAmt><sshPrnamt>{shares}</sshPrnamt>
    <sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt><investmentDiscretion>SOLE</investmentDiscretion></infoTable>"""

def filing(form="13F-HR", amendment="", rows=None, acc="one"):
    rows = [item()] if rows is None else rows
    return dict(accession=acc, reportDate="2026-09-30", filingDate="2026-11-16", form=form,
                amendmentType=amendment, holdings=rows, reportedTotal=sum(x["value"] for x in rows),
                reportedRows=len(rows), xmlUrls=[], filingUrl="https://www.sec.gov/example")

class SEC(unittest.TestCase):
    def mock_filing(self, raw=100, total=100, count=1, filing_date="2026-11-16", amendment="", form="13F-HR"):
        row = dict(accessionNumber="0001777813-26-000013", reportDate="2026-09-30", filingDate=filing_date,
                   form=form, primaryDocument="xslForm13F_X02/primary_doc.xml")
        index = json.dumps({"directory":{"item":[{"name":"primary_doc.xml"},{"name":"table.xml"}]}}).encode()
        cover = f"<edgarSubmission xmlns='urn:sec'><tableEntryTotal>{count}</tableEntryTotal><tableValueTotal>{total}</tableValueTotal><amendmentType>{amendment}</amendmentType></edgarSubmission>".encode()
        table = f"<informationTable xmlns='urn:sec'>{entry(raw)}</informationTable>".encode()
        with patch.object(sec,"fetch",side_effect=[index,cover,table]):
            return sec.read_filing("0001777813",row)

    def test_dollar_and_legacy_units(self):
        self.assertEqual(self.mock_filing()["holdings"][0]["value"],100)
        self.assertEqual(self.mock_filing(filing_date="2022-11-14")["holdings"][0]["value"],100000)

    def test_mismatched_summary(self):
        with self.assertRaisesRegex(ValueError,"reconciliation"):
            self.mock_filing(total=999)
        with self.assertRaisesRegex(ValueError,"reconciliation"):
            self.mock_filing(count=2)

    def test_small_rounding_difference_preserved(self):
        result = self.mock_filing(raw=101, total=100)
        self.assertEqual(result["valueDifference"], 1)
        self.assertEqual(result["holdings"][0]["value"], 101)
        self.assertTrue(result["warnings"])
        q = sec.assemble_quarter([result])
        self.assertEqual(q["totalValue"], 101)
        self.assertTrue(q["warnings"])
        with self.assertRaisesRegex(ValueError, "reconciliation"):
            self.mock_filing(raw=102, total=100)

    def test_duquesne_rounding_case(self):
        row = dict(accessionNumber="0001536411-26-000011", reportDate="2026-09-30",
                   filingDate="2026-11-16", form="13F-HR", primaryDocument="primary_doc.xml")
        index = json.dumps({"directory":{"item":[{"name":"primary_doc.xml"},{"name":"table.xml"}]}}).encode()
        cover = b"<edgarSubmission><tableEntryTotal>65</tableEntryTotal><tableValueTotal>4470866</tableValueTotal></edgarSubmission>"
        # Synthetic entries reproduce the publicly reported count and sums, not real holdings.
        table = ("<informationTable>" + entry(4470803) + entry(1)*64 + "</informationTable>").encode()
        with patch.object(sec, "fetch", side_effect=[index, cover, table]):
            result = sec.read_filing("0001536411", row)
        self.assertEqual(result["valueDifference"], 1)
        self.assertEqual(result["reportedRows"], 65)
        self.assertTrue(result["warnings"])

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            sec.parse_table(ET.fromstring("<informationTable>"+entry(-10)+"</informationTable>"))

    def test_amendments(self):
        base=filing(rows=[item(100)],acc="a")
        supplement=filing("13F-HR/A","NEW HOLDINGS",[item(40)],"b")
        restatement=filing("13F-HR/A","RESTATEMENT",[item(200)],"c")
        self.assertEqual(sec.assemble_quarter([base,supplement])["totalValue"],140)
        self.assertEqual(sec.assemble_quarter([base,supplement,restatement])["totalValue"],200)
        self.assertEqual(sec.assemble_quarter([base,restatement,supplement])["totalValue"],240)
        with self.assertRaises(ValueError):
            sec.assemble_quarter([supplement])
        with self.assertRaises(ValueError):
            self.mock_filing(amendment="UNKNOWN",form="13F-HR/A")

    def test_comparison(self):
        rows=sec.compare([item(100,10),item(300,30),item(20,2,"CALL")],
                         [item(100,15),item(50,5),item(5,1,"PUT")])
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[0]["shares"],40)
        self.assertEqual(rows[0]["shareDelta"],20)
        self.assertEqual(rows[0]["lineItems"],2)
        self.assertEqual(rows[0]["status"],"Increased")
        self.assertEqual(sum(x["weight"] for x in rows),100)
        self.assertEqual({x["status"] for x in rows},{"Increased","New","Exited"})
        self.assertEqual(sec.compare([item()],None)[0]["shareDelta"],None)
        self.assertEqual(sec.compare([item()],[])[0]["status"],"New")
        self.assertEqual(len(sec.aggregate([item(),item(share_type="PRN")])),2)

    def test_adjacent(self):
        self.assertTrue(sec.adjacent("2026-03-31","2025-12-31"))
        self.assertFalse(sec.adjacent("2026-09-30","2026-03-31"))

    def test_rebuild_and_no_reuse_legacy(self):
        with tempfile.TemporaryDirectory() as p, patch.object(scan,"DATA",Path(p)):
            m={"name":"Example","cik":"0001777813"}
            dest=Path(p)/"0001777813.json"
            scan.save(dest,{"filings":[{"holdings":[item(100000)]}]})
            row={"accessionNumber":"one"}
            with patch.object(sec,"submissions",return_value=("Example",[[row]])), patch.object(sec,"read_filing",return_value=filing()) as fetch:
                changed,_=scan.scan_manager(m)
                self.assertTrue(changed)
                self.assertEqual(scan.load(dest)["filings"][0]["totalValue"],100)
                self.assertEqual(fetch.call_count,1)
                changed,_=scan.scan_manager(m)
                self.assertFalse(changed)
                self.assertEqual(fetch.call_count,1)

    def test_restatement_skips_bad_original_and_keeps_supplement(self):
        with tempfile.TemporaryDirectory() as p, patch.object(scan,"DATA",Path(p)):
            m={"name":"Scion example","cik":"0001649339"}
            group=[{"accessionNumber":x} for x in ("bad-original","restated","supplement")]
            def retrieve(cik, row):
                acc=row["accessionNumber"]
                if acc=="bad-original":
                    raise ValueError("Original reported zero rows")
                if acc=="restated":
                    return filing("13F-HR/A","RESTATEMENT",[item(200)],acc)
                return filing("13F-HR/A","NEW HOLDINGS",[item(40)],acc)
            with patch.object(sec,"submissions",return_value=("Example",[group])), patch.object(sec,"read_filing",side_effect=retrieve) as fetch:
                scan.scan_manager(m)
                self.assertEqual([a.args[1]["accessionNumber"] for a in fetch.call_args_list], ["supplement","restated"])
                q=scan.load(Path(p)/"0001649339.json")["filings"][0]
                self.assertEqual(q["sourceAccessions"],["restated","supplement"])
                self.assertEqual(q["totalValue"],240)

    def test_access_limit_stops_requests(self):
        opener=MagicMock()
        opener.open.side_effect=HTTPError("https://www.sec.gov/test",429,"limit",{},None)
        with patch.object(sec,"UA","Research user@example.org"),patch.object(sec,"_BLOCKED",False),patch.object(sec,"_NEXT",0),patch.object(sec,"CACHE",{}),patch.object(sec.urllib.request,"build_opener",return_value=opener):
            with self.assertRaises(sec.AccessBlocked):
                sec.fetch("https://www.sec.gov/test")
            with self.assertRaises(sec.AccessBlocked):
                sec.fetch("https://www.sec.gov/test2")
            self.assertEqual(opener.open.call_count,1)

    def test_non_sec_host_rejected(self):
        with patch.object(sec,"UA","Research user@example.org"):
            with self.assertRaises(ValueError):
                sec.fetch("https://example.org/file")

if __name__=="__main__":
    unittest.main()
