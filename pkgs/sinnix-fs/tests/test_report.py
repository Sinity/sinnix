import json
import stat
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from sinnix_fs import catalog_page

TEMPLATE = '<html data-accent=""><head><title>Example</title></head><body><script>/* shared controls */</script></body></html>'


class ScriptCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.current = {"attributes": dict(attrs), "text": ""}

    def handle_endtag(self, tag):
        if tag == "script":
            self.scripts.append(self.current)
            self.current = None

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"] += data


def test_descriptions_are_text_and_embedded_data_round_trips(tmp_path):
    asset = {
        "id": "example",
        "kind": "file",
        "current_path": str(tmp_path / "sample.txt"),
        "title": '<img src=x onerror="alert(1)">',
        "description": '</script><script>alert("unsafe")</script>',
        "inspections": [
            {"method": "excerpt", "scope": "first paragraph", "basis": "read"}
        ],
        "relations": [],
    }
    catalog = {"schema_version": 1, "updated_at": "2026-01-01", "assets": [asset]}
    page = catalog_page.render(
        catalog, tmp_path / "catalog.json", TEMPLATE, "render example"
    )
    assert "<img src=x" not in page
    parser = ScriptCollector()
    parser.feed(page)
    assert len(parser.scripts) == 3
    data = next(
        script
        for script in parser.scripts
        if script["attributes"].get("id") == "catalog-source"
    )
    assert json.loads(data["text"]) == catalog
    assert "first paragraph" in page
    assert 'id="asset-example"' in page


def test_dangling_relationship_is_not_rendered_as_valid(tmp_path):
    import pytest

    catalog = {
        "schema_version": 1,
        "updated_at": "2026-01-01",
        "assets": [{"id": "sample", "relations": [{"target_id": "missing"}]}],
    }
    with pytest.raises(ValueError, match="dangling relation"):
        catalog_page.render(
            catalog, tmp_path / "catalog.json", TEMPLATE, "render example"
        )


def test_cli_publishes_private_report(tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"schema_version": 1, "updated_at": "2026-01-01", "assets": []}),
        encoding="utf-8",
    )
    template = tmp_path / "template.html"
    template.write_text(TEMPLATE, encoding="utf-8")
    output = tmp_path / "reports" / "catalog.html"
    script = Path(__import__("sinnix_fs.catalog", fromlist=["__file__"]).__file__)
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--catalog",
            str(catalog),
            "report",
            "--template",
            str(template),
            "--output",
            str(output),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(output)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert "File inspection catalog" in output.read_text(encoding="utf-8")


def test_collection_facets_coverage_and_proposals_are_visible(tmp_path):
    asset = {
        "id": "collection",
        "kind": "collection",
        "current_path": str(tmp_path),
        "title": "Field notes",
        "description": "Observations from expeditions",
        "inspections": [
            {"method": "collection_survey", "scope": "Two notes", "basis": "Read pages"}
        ],
        "facets": {"topic": "geology"},
        "coverage": {
            "status": "sampled",
            "scope": "Two of five notes",
            "unit": "files",
            "discovered_count": 5,
            "inspected_count": 2,
        },
        "organization": {
            "action": "navigate",
            "rationale": "Connect to the research index",
        },
        "utility": ["Which sites were observed?"],
        "related_paths": [
            {
                "path": str(tmp_path / "index.md"),
                "type": "index",
                "basis": "Explicit link",
            }
        ],
    }
    page = catalog_page.render(
        {"schema_version": 1, "updated_at": "2026-01-01", "assets": [asset]},
        tmp_path / "catalog.json",
        TEMPLATE,
        "render",
    )
    assert 'data-kind="collection"' in page
    assert 'data-coverage="sampled"' in page
    assert "2 / 5 files" in page
    assert "geology" in page
    assert "Connect to the research index" in page
    assert "Which sites were observed?" in page


def enriched_asset(tmp_path):
    return {
        "id": "enriched",
        "kind": "file",
        "current_path": str(tmp_path / "unread-source.html"),
        "title": "A retained report",
        "description": "A bounded observation",
        "inspections": [
            {
                "method": "static",
                "scope": "Opening paragraph",
                "basis": "saved evidence",
            }
        ],
        "utility": ["Where is the source argument?"],
        "enrichment": {
            "document_type": "historical-design",
            "language": "en",
            "topics": ["reconstruction"],
            "questions": [
                "Where is the source argument?",
                "Which uncertainty remains?",
            ],
            "claims": [
                {
                    "claim": "The source proposes a design.",
                    "status": "source_statement",
                    "source_locator": "report.html:42",
                }
            ],
            "outline": [{"heading": "Limitations", "source_locator": "report.html:89"}],
            "extraction": {
                "path": str(tmp_path / "evidence.json"),
                "source_sha256": "a" * 64,
                "recipe": "static sample",
                "truncated": True,
            },
            "limitations": ["Not a current execution record."],
        },
    }


def test_enrichment_is_readable_outside_the_raw_json(tmp_path):
    asset = enriched_asset(tmp_path)
    fragment = catalog_page.render_enrichment(asset)
    assert "<pre" not in fragment and "<script" not in fragment
    assert "Useful for finding" in fragment
    assert fragment.count("Where is the source argument?") == 1
    assert "source_statement" in fragment and "report.html:42" in fragment
    assert "Inspected document outline" in fragment and "report.html:89" in fragment
    assert "Not a current execution record." in fragment
    assert "does not independently verify" in fragment


def test_enrichment_escapes_every_annotation_including_locators(tmp_path):
    asset = enriched_asset(tmp_path)
    e = asset["enrichment"]
    bad = '</script><img src=x onerror="alert(1)">'
    e["document_type"] = bad
    e["language"] = bad
    e["summary"] = bad
    e["topics"] = [bad]
    e["questions"] = [bad]
    e["claims"] = [{"claim": bad, "status": bad, "source_locator": "javascript:" + bad}]
    e["outline"] = [{"heading": bad, "source_locator": bad}]
    e["extraction"] = {
        "path": "javascript:alert(1)",
        "recipe": bad,
        "source_sha256": bad,
    }
    e["limitations"] = [bad]
    fragment = catalog_page.render_enrichment(asset)
    assert "<img " not in fragment and "</script>" not in fragment
    assert 'href="javascript:' not in fragment
    assert "&lt;img" in fragment and "Evidence locator:" in fragment


def test_rendering_does_not_open_or_stat_evidence_files(tmp_path, monkeypatch):
    asset = enriched_asset(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("renderer opened or statted a source")

    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "stat", forbidden)
    monkeypatch.setattr(Path, "exists", forbidden)
    fragment = catalog_page.render_enrichment(asset)
    assert "evidence.json" in fragment and "a" * 64 in fragment


def test_unknown_enrichment_shape_survives_roundtrip(tmp_path):
    import copy

    asset = enriched_asset(tmp_path)
    asset["enrichment"] = {
        "document_type": ["legacy"],
        "claims": [None, {"unexpected": 42}],
        "questions": {"not": "list"},
        "future_field": {"opaque": "preserved"},
    }
    catalog = {"schema_version": 1, "updated_at": "2026-01-01", "assets": [asset]}
    original = copy.deepcopy(catalog)
    page = catalog_page.render(catalog, tmp_path / "catalog.json", TEMPLATE, "render")
    parser = ScriptCollector()
    parser.feed(page)
    embedded = next(
        s["text"]
        for s in parser.scripts
        if s["attributes"].get("id") == "catalog-source"
    )
    assert json.loads(embedded) == original and catalog == original
    assert "future_field" in page


def test_type_filter_reflects_only_actual_document_types(tmp_path):
    a = enriched_asset(tmp_path)
    b = {**a, "id": "plain", "enrichment": {}}
    page = catalog_page.render(
        {"schema_version": 1, "updated_at": "2026-01-01", "assets": [a, b]},
        tmp_path / "catalog.json",
        TEMPLATE,
        "render",
    )
    assert 'id="catalog-document-type"' in page
    assert '<option value="historical-design">historical-design</option>' in page
    assert 'data-document-type="historical-design"' in page
    assert 'data-document-type=""' in page


def test_absent_claim_status_or_locator_is_not_invented(tmp_path):
    a = enriched_asset(tmp_path)
    a["enrichment"]["claims"] = [{"claim": "An unclassified observation"}]
    page = catalog_page.render_enrichment(a)
    assert "status not recorded" in page and "locator not recorded" in page
    assert "source_statement" not in page


def test_same_summary_is_not_repeated_and_complete_extraction_is_not_full_review(
    tmp_path,
):
    a = enriched_asset(tmp_path)
    a["enrichment"]["summary"] = a["description"]
    a["enrichment"]["extraction"]["truncated"] = False
    fragment = catalog_page.render_enrichment(a)
    assert "Catalog summary:" not in fragment
    assert "does not imply full review" in fragment


def test_empty_legacy_record_needs_no_enrichment_scaffolding():
    assert catalog_page.render_enrichment({"enrichment": None}) == ""
    assert catalog_page.document_type({"enrichment": None}) == ""


def test_filter_runs_against_one_cached_search_projection(tmp_path):
    import shutil

    # The file-catalog-suite check provides Node; a missing runtime is a
    # failure, not a skip, so the filter behavior is always exercised.
    node = shutil.which("node")
    assert node is not None, "the page-script test needs node on PATH"
    harness = r"""
const assert=require('node:assert/strict');
const fs=require('node:fs');
const source=fs.readFileSync(process.argv[2],'utf8');
let reads=0,methodReads=0;
const rows=[['asset-a','source argument','historical-design'],['asset-b','current source','navigation-guide']].map(([id,text,type])=>({id,hidden:false,scrollIntoView(){},get textContent(){reads++;return text},dataset:{kind:'file',coverage:'sampled',documentType:type,get methods(){methodReads++;return '["static"]'}}}));
const ids={};
for(const name of ['catalog-query','catalog-method','catalog-kind','catalog-coverage','catalog-document-type','catalog-count','catalog-reset','catalog'])ids[name]={value:'',callbacks:{},addEventListener(event,fn){this.callbacks[event]=fn},scrollIntoView(){}};
for(const row of rows)ids[row.id]=row;
const controls={hidden:true},globalCallbacks={};
let replacement=null;
const localLink={className:'path',textContent:'/synthetic/source',replaceWith(label){replacement=label}};
global.document={createElement(){return {}},querySelectorAll(selector){return selector==='.asset'?rows:selector==='a[href^="file:"]'?[localLink]:[]},getElementById(id){return ids[id]},querySelector(){return controls}};
global.location={hash:'',protocol:'https:'};global.addEventListener=(event,fn)=>globalCallbacks[event]=fn;
eval(source);
assert.equal(replacement.textContent,'/synthetic/source (local path)');
assert.equal(replacement.className,'path');
assert.equal(reads,2);assert.equal(methodReads,2);assert.equal(controls.hidden,false);
ids['catalog-query'].value='SOURCE ARGUMENT';ids['catalog-query'].callbacks.input();
assert.deepEqual(rows.map(r=>r.hidden),[false,true]);
ids['catalog-query'].value='';ids['catalog-document-type'].value='navigation-guide';ids['catalog-document-type'].callbacks.change();
assert.deepEqual(rows.map(r=>r.hidden),[true,false]);
ids['catalog-reset'].callbacks.click();assert.deepEqual(rows.map(r=>r.hidden),[false,false]);
ids['catalog-document-type'].value='historical-design';location.hash='#asset-b';globalCallbacks.hashchange();
assert.equal(ids['catalog-document-type'].value,'');assert.deepEqual(rows.map(r=>r.hidden),[false,false]);
assert.equal(reads,2);assert.equal(methodReads,2);
console.log('cached-search, type-filter, reset and hash navigation passed');
"""
    script = tmp_path / "filter.js"
    script.write_text(catalog_page.SCRIPT)
    driver = tmp_path / "driver.js"
    driver.write_text(harness)
    result = subprocess.run(
        [node, str(driver), str(script)], capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_known_unavailable_current_addresses_are_text_not_active_links(tmp_path):
    path = str(tmp_path / "retained historical address")
    for status in (
        "unavailable",
        "missing",
        "offline_mount",
        "denied",
        "inaccessible",
        "wrong_type",
    ):
        asset = {
            "id": "fixture",
            "kind": "file",
            "current_path": path,
            "title": "Fixture",
            "description": "Retained historical evidence",
            "inspections": [],
            "relations": [],
            "location_status": status,
        }
        page = catalog_page.render_asset(asset, {"fixture": asset})
        assert "Location unavailable." in page
        assert catalog_page.esc(path) in page
        assert catalog_page.path_link(path) not in page


def test_available_and_unobserved_current_addresses_keep_their_links(tmp_path):
    path = str(tmp_path / "fixture")
    for status in (None, "available"):
        asset = {
            "id": "fixture",
            "kind": "file",
            "current_path": path,
            "title": "Fixture",
            "description": "Evidence",
            "inspections": [],
            "relations": [],
            "location_status": status,
        }
        page = catalog_page.render_asset(asset, {"fixture": asset})
        assert catalog_page.path_link(path) in page


def test_location_review_and_diagnosis_are_preserved_and_escaped(tmp_path):
    asset = {
        "id": "fixture",
        "kind": "file",
        "current_path": str(tmp_path / "missing"),
        "title": "Fixture",
        "description": "Historical evidence",
        "inspections": [],
        "relations": [],
        "location_status": "missing",
        "current_location": {
            "observed_at": "2026-01-01T00:00:00Z",
            "content_continuity": "unverified",
            "reason": "No such file",
            "review_reason": "<img src=x onerror=alert(1)>",
            "basis": "retained <input>",
        },
    }
    page = catalog_page.render_asset(asset, {"fixture": asset})
    assert "Location diagnosis: No such file" in page
    assert "&lt;img" in page and "retained &lt;input&gt;" in page
    assert "<img src=x" not in page


def test_evidence_projection_resolves_history_without_changing_annotations():
    import copy

    asset = {"enrichment": {"extraction": {"path": "/old/catalog/evidence/sample.txt"}}}
    catalog = {
        "assets": [
            {
                "id": "broad",
                "kind": "collection",
                "current_path": "/history",
                "previous_paths": ["/old"],
            },
            {
                "id": "evidence",
                "kind": "collection",
                "current_path": "/current/catalog",
                "previous_paths": ["/old/catalog"],
            },
        ]
    }
    before = copy.deepcopy((asset, catalog))
    page = catalog_page.render_enrichment(asset, catalog)
    assert 'href="file:///current/catalog/evidence/sample.txt"' in page
    assert 'href="file:///old/' not in page
    assert "/old/catalog/evidence/sample.txt</code>" in page
    assert (asset, catalog) == before


def test_ambiguous_or_unavailable_evidence_has_no_active_link():
    asset = {"enrichment": {"extraction": {"path": "/old/evidence.txt"}}}
    owner = {
        "id": "first",
        "kind": "collection",
        "current_path": "/first",
        "previous_paths": ["/old"],
    }
    second = {**owner, "id": "second", "current_path": "/second"}
    page = catalog_page.render_enrichment(asset, {"assets": [owner, second]})
    assert "ambiguous historical address" in page
    assert "href=" not in page
    page = catalog_page.render_enrichment(
        asset, {"assets": [{**owner, "location_status": "denied"}]}
    )
    assert "explicitly unavailable" in page
    assert "href=" not in page


@pytest.mark.parametrize("source", ["catalog", "template"])
def test_nonregular_input_keeps_previous_report(tmp_path, source):
    import os

    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"schema_version": 1, "updated_at": "2026-01-01", "assets": []})
    )
    template = tmp_path / "template.html"
    template.write_text(TEMPLATE)
    output = tmp_path / "report.html"
    output.write_bytes(b"verified previous report")
    blocked = catalog if source == "catalog" else template
    blocked.unlink()
    os.mkfifo(blocked)
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__import__("sinnix_fs.catalog", fromlist=["__file__"]).__file__)),
            "--catalog",
            str(catalog),
            "report",
            "--template",
            str(template),
            "--output",
            str(output),
        ],
        text=True,
        capture_output=True,
        timeout=2,
    )
    assert result.returncode == 2
    assert "regular file" in result.stderr
    assert output.read_bytes() == b"verified previous report"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "catalog.json",
        "report.html",
        "template.html",
    ]
