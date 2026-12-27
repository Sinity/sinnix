"""Render the file catalog as one searchable offline page.

Everything here turns recorded values into text. It opens no described file,
checks no location and writes nothing, so the page can change freely without
touching what the catalog knows. `catalog.py` owns identity and relocation.
"""

from __future__ import annotations

import datetime as _dt
import html
import json
import re
from pathlib import Path

from sinnix_lib.catalog_paths import resolve_historical_path
from sinnix_lib.judgments import resolve_judgments

STYLE = """
.catalog-controls{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center}
.catalog-controls label{display:flex;flex-direction:column;gap:.25rem;max-width:100%}
.catalog-controls select{max-width:min(28rem,100%)}
.retrieval-aid{padding:.45rem .7rem;border-left:2px solid var(--line);margin:.6rem 0}
.catalog-controls input,.catalog-controls select{font:inherit;padding:.45rem;
 background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:.35rem}
.catalog-controls input{min-width:18rem;max-width:100%}
.asset{border-top:1px solid var(--line);padding:1.1rem 0;scroll-margin-top:5rem}
.asset:target{outline:2px solid var(--accent);outline-offset:.4rem}
.asset h3{margin:.1rem 0 .4rem}.asset p{margin:.45rem 0}
.asset .path,.asset code{overflow-wrap:anywhere;word-break:break-word}
.asset .tags{display:flex;gap:.3rem;flex-wrap:wrap;margin:.4rem 0}
.asset details{margin:.6rem 0}.asset .related{display:flex;gap:.45rem;flex-wrap:wrap}
.scope{color:var(--muted)}.catalog-controls[hidden],.asset[hidden]{display:none!important}
.catalog-count{font-variant-numeric:tabular-nums}.catalog-data{white-space:pre-wrap}
"""

SCRIPT = r"""
(()=>{
 if(location.protocol==='http:'||location.protocol==='https:'){
  document.querySelectorAll('a[href^="file:"]').forEach(link=>{
   const label=document.createElement('span');label.className=link.className;
   label.textContent=link.textContent+' (local path)';link.replaceWith(label);
  });
 }
 const rows=[...document.querySelectorAll('.asset')];
 const indexedRows=rows.map(row=>({row,text:row.textContent.toLocaleLowerCase(),methods:JSON.parse(row.dataset.methods)}));
 const q=document.getElementById('catalog-query');
 const method=document.getElementById('catalog-method');
 const kind=document.getElementById('catalog-kind');
 const docType=document.getElementById('catalog-document-type');
 const coverage=document.getElementById('catalog-coverage');
 const count=document.getElementById('catalog-count');
 let related=null;
 function filter(){
  const terms=q.value.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
  let visible=0;
  indexedRows.forEach(({row,text,methods})=>{
   const show=terms.every(term=>text.includes(term))&&(!method.value||methods.includes(method.value))
      &&(!kind.value||kind.value===row.dataset.kind)
      &&(!docType.value||docType.value===row.dataset.documentType)
      &&(!coverage.value||coverage.value===row.dataset.coverage)
      &&(!related||related.has(row.id));
   row.hidden=!show;if(show)visible++;
  });
  count.textContent=visible+' of '+rows.length+' records shown';
 }
 q.addEventListener('input',filter);method.addEventListener('change',filter);
 kind.addEventListener('change',filter);coverage.addEventListener('change',filter);docType.addEventListener('change',filter);
 document.getElementById('catalog-reset').addEventListener('click',()=>{
  q.value='';method.value='';kind.value='';coverage.value='';docType.value='';related=null;filter();
 });
 document.querySelectorAll('[data-related]').forEach(button=>button.addEventListener('click',()=>{
  related=new Set(JSON.parse(button.dataset.related));q.value='';method.value='';kind.value='';coverage.value='';docType.value='';filter();
  document.getElementById('catalog').scrollIntoView();
 }));
 function revealTarget(){
  if(location.hash.startsWith('#asset-')){
   q.value='';method.value='';kind.value='';coverage.value='';docType.value='';related=null;filter();
   const target=document.getElementById(location.hash.slice(1));
   if(target)target.scrollIntoView();
  }
 }
 addEventListener('hashchange',revealTarget);
 document.querySelector('.catalog-controls').hidden=false;
 filter();revealTarget();
})();
"""


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def path_link(path: str) -> str:
    return f'<a class="path" href="{esc(Path(path).as_uri())}">{esc(path)}</a>'


def document_type(asset: dict) -> str:
    enrichment = asset.get("enrichment")
    value = enrichment.get("document_type") if isinstance(enrichment, dict) else None
    return value if isinstance(value, str) else ""


def render_enrichment(asset: dict, catalog: dict | None = None) -> str:
    """A readable projection of optional observations; raw fields stay intact.

    Annotation strings are text, never markup. A source locator is not treated
    as a URL or executed instruction. Rendering never stats or opens payloads.
    """
    enrichment = asset.get("enrichment")
    enrichment = enrichment if isinstance(enrichment, dict) else {}

    def strings(value):
        return (
            [x for x in value if isinstance(x, str) and x.strip()]
            if isinstance(value, list)
            else []
        )

    def text(value, missing):
        # A recorded value is shown as written; an absent or non-text one is
        # named as missing rather than invented.
        return value if isinstance(value, str) and value else missing

    parts = []
    labels = [
        ("Document type", document_type(asset)),
        ("Language", enrichment.get("language")),
    ]
    labels = [(k, v) for k, v in labels if isinstance(v, str) and v]
    if labels:
        parts.append(
            '<dl class="meta">'
            + "".join(f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in labels)
            + "</dl>"
        )
    summary = enrichment.get("summary")
    if isinstance(summary, str) and summary and summary != asset.get("description"):
        parts.append(f"<p><strong>Catalog summary:</strong> {esc(summary)}</p>")
    topics = strings(enrichment.get("topics"))
    if topics:
        parts.append(
            "<p><strong>Topics:</strong> " + "; ".join(map(esc, topics)) + "</p>"
        )
    questions = list(
        dict.fromkeys(
            strings(asset.get("utility")) + strings(enrichment.get("questions"))
        )
    )
    if questions:
        parts.append(
            '<div class="retrieval-aid"><strong>Useful for finding</strong><ul>'
            + "".join(f"<li>{esc(question)}</li>" for question in questions)
            + "</ul></div>"
        )
    claims = enrichment.get("claims")
    claims = (
        [c for c in claims if isinstance(c, dict) and isinstance(c.get("claim"), str)]
        if isinstance(claims, list)
        else []
    )
    if claims:
        parts.append("<details><summary>Recorded claims and source locators</summary>")
        parts.append(
            '<p class="scope">Statuses and locators belong to the recorded inspection; this view does not independently verify the claims.</p><ul>'
        )
        for claim in claims:
            status = text(claim.get("status"), "status not recorded")
            locator = text(claim.get("source_locator"), "locator not recorded")
            parts.append(
                f'<li><span class="chip">{esc(status)}</span> {esc(claim["claim"])}'
                f"<br><code>{esc(locator)}</code></li>"
            )
        parts.append("</ul></details>")
    outline = enrichment.get("outline")
    outline = (
        [
            x
            for x in outline
            if isinstance(x, dict) and isinstance(x.get("heading"), str)
        ]
        if isinstance(outline, list)
        else []
    )
    if outline:
        parts.append("<details><summary>Inspected document outline</summary><ul>")
        parts.extend(
            f'<li>{esc(item["heading"])} <span class="scope">{esc(text(item.get("source_locator"), ""))}</span></li>'
            for item in outline
        )
        parts.append("</ul></details>")
    extraction = enrichment.get("extraction")
    if isinstance(extraction, dict):
        parts.append("<details><summary>Extraction evidence and limits</summary>")
        path = extraction.get("path")
        if (
            isinstance(path, str)
            and path.startswith("/")
            and not path.startswith("//")
            and not any(ord(c) < 32 for c in path)
        ):
            historical = catalog is not None and any(
                path == address
                or (
                    owner["kind"] == "collection"
                    and path.startswith(address.rstrip("/") + "/")
                )
                for owner in catalog["assets"]
                for address in owner.get("previous_paths", [])
            )
            if historical:
                parts.append(
                    f"<p>Recorded evidence locator: <code>{esc(path)}</code></p>"
                )
                try:
                    current = resolve_historical_path(catalog, path)
                except ValueError as error:
                    parts.append(f"<p>Evidence unavailable: {esc(error)}</p>")
                else:
                    parts.append("<p>Evidence: " + path_link(current) + "</p>")
            else:
                parts.append("<p>Evidence: " + path_link(path) + "</p>")
        elif path is not None:
            parts.append(f"<p>Evidence locator: <code>{esc(path)}</code></p>")
        for key, label in (
            ("source_sha256", "Inspected source SHA-256"),
            ("recipe", "Inspection recipe"),
        ):
            if isinstance(extraction.get(key), str):
                parts.append(f"<p><strong>{label}:</strong> {esc(extraction[key])}</p>")
        if "truncated" in extraction:
            value = extraction["truncated"]
            scope = (
                "yes"
                if value is True
                else "no (does not imply full review)"
                if value is False
                else "not established"
            )
            parts.append(f"<p>Selection/truncation recorded: {scope}.</p>")
        limitations = strings(enrichment.get("limitations"))
        if limitations:
            parts.append(
                "<ul>" + "".join(f"<li>{esc(x)}</li>" for x in limitations) + "</ul>"
            )
        parts.append("</details>")
    elif strings(enrichment.get("limitations")):
        parts.append(
            "<details><summary>Enrichment limitations</summary><ul>"
            + "".join(f"<li>{esc(x)}</li>" for x in strings(enrichment["limitations"]))
            + "</ul></details>"
        )
    return "\n".join(parts)


def render_asset(
    asset: dict, by_id: dict, judgments: dict | None = None, catalog: dict | None = None
) -> str:
    asset_id = asset["id"]
    inspections = asset["inspections"]
    methods = sorted({item["method"] for item in inspections})
    tags = "".join(
        f'<span class="chip">{esc(tag)}</span>' for tag in asset.get("tags", [])
    )
    unavailable = asset.get("location_status") in {
        "unavailable",
        "missing",
        "offline_mount",
        "denied",
        "inaccessible",
        "wrong_type",
    }
    current_path = (
        f'<span class="path">{esc(asset["current_path"])}</span>'
        if unavailable
        else path_link(asset["current_path"])
    )
    parts = [
        f'<article class="asset" id="asset-{esc(asset_id)}" data-kind="{esc(asset["kind"])}" '
        f'data-coverage="{esc(asset.get("coverage", {}).get("status", "unrecorded"))}" '
        f'data-document-type="{esc(document_type(asset))}" data-methods="{esc(json.dumps(methods))}">',
        f"<h3>{esc(asset['title'])}</h3>",
        f"<p>{esc(asset['description'])}</p>",
        f'<p>{current_path}</p><div class="tags">{tags}</div>',
    ]
    if unavailable:
        parts.append(
            "<p><strong>Location unavailable.</strong> The retained address is historical; no new physical identity is asserted.</p>"
        )
    location = asset.get("current_location")
    if location:
        parts.append(
            f"<p>Latest location observation: {esc(location['observed_at'])}. Content continuity: {esc(location['content_continuity'])}.</p>"
        )
        review = location.get("review_reason") or location.get("reason", "")
        parts.append(
            f"<p>Review: {esc(review)}. Basis: {esc(location.get('basis', ''))}.</p>"
        )
        if location.get("reason") and location["reason"] != review:
            parts.append(f"<p>Location diagnosis: {esc(location['reason'])}</p>")
    for revision in asset.get("revisions", []):
        parts.append(
            f"<details><summary>Earlier revision {esc(revision['revision_id'])}</summary>"
        )
        parts.append(f"<p>{esc(revision.get('description', ''))}</p>")
        for inspection in revision["inspections"]:
            parts.append(
                f"<p>{esc(inspection['method'])}: {esc(inspection['scope'])}. {esc(inspection['basis'])}</p>"
            )
        parts.append("</details>")
    if judgments is not None:
        current = resolve_judgments(judgments, asset["current_path"])
        parts.append(
            "<p><strong>Current classification</strong> · ledger precedence and explicit uncertainty</p>"
        )
        parts.append(
            '<dl class="meta">'
            + "".join(
                f"<dt>{esc(key.replace('_', ' '))}</dt><dd>{esc(value.get('value') if value['status'] == 'known' else value['status'])}"
                f"{(' · ' + esc('; '.join(value['details']))) if value.get('details') else ''}</dd>"
                for key, value in current.items()
            )
            + "</dl>"
        )
    if asset.get("facets"):
        parts.append(
            '<p><strong>Recorded observations</strong> · original wording retained</p><dl class="meta">'
            + "".join(
                f"<dt>{esc(key.replace('_', ' '))}</dt><dd>{esc(value)}</dd>"
                for key, value in asset["facets"].items()
            )
            + "</dl>"
        )
    if asset.get("coverage"):
        coverage = asset["coverage"]
        denominator = coverage.get("discovered_count")
        count = f"{coverage['inspected_count']} / {denominator if denominator is not None else 'unknown'} {coverage['unit']}"
        parts.append(
            f"<p><strong>Inspection: {esc(coverage['status'])}</strong> · {esc(count)}. {esc(coverage['scope'])}</p>"
        )
    parts.append(render_enrichment(asset, catalog))
    if asset.get("organization"):
        organization = asset["organization"]
        parts.append(
            f"<p><strong>Organization proposal: {esc(organization['action'])}</strong>. {esc(organization['rationale'])}</p>"
        )
        if organization.get("proposed_path"):
            parts.append(
                f"<p>Proposed location: <code>{esc(organization['proposed_path'])}</code></p>"
            )
    if asset.get("annotation_conflicts"):
        parts.append(
            "<p><strong>Competing annotations retained.</strong> See the evidence details for proposed values.</p>"
        )
    for relation in asset.get("related_paths", []):
        parts.append(
            f"<p><strong>{esc(relation['type'])}</strong>: {path_link(relation['path'])}. {esc(relation['basis'])}</p>"
        )
    for inspection in inspections:
        parts.append(
            f'<p class="scope"><strong>{esc(inspection["method"])}</strong>: '
            f"{esc(inspection['scope'])}</p>"
        )
    if asset.get("uncertainties"):
        parts.append("<details><summary>Uncertainty and limits</summary><ul>")
        parts.extend(f"<li>{esc(note)}</li>" for note in asset["uncertainties"])
        parts.append("</ul></details>")
    if asset.get("visible_text"):
        parts.append("<details><summary>Selected visible text</summary><ul>")
        parts.extend(f"<li>{esc(text)}</li>" for text in asset["visible_text"])
        parts.append("</ul></details>")
    related_ids = {"asset-" + asset_id}
    for relation in asset.get("relations", []):
        target = by_id[relation["target_id"]]
        related_ids.add("asset-" + target["id"])
        parts.append(
            f"<p><strong>{esc(relation['type'].replace('_', ' '))}</strong>: "
            f'<a href="#asset-{esc(target["id"])}">{esc(target["title"])}</a>. '
            f'<span class="scope">{esc(relation["basis"])}</span></p>'
        )
    if len(related_ids) > 1:
        parts.append(
            f'<button class="fs" data-related="{esc(json.dumps(sorted(related_ids)))}">'
            "Show this record and related files</button>"
        )
    details = {
        "id": asset_id,
        "kind": asset["kind"],
        "previous_paths": asset.get("previous_paths", []),
        "identity": asset.get("identity", {}),
        "inspections": inspections,
    }
    for key, value in asset.items():
        if key not in {"title", "description", "tags", "relations", *details}:
            details[key] = value
    parts.append(
        "<details><summary>Identity, path history and inspection evidence</summary>"
    )
    parts.append(
        f'<pre class="catalog-data">{esc(json.dumps(details, ensure_ascii=False, indent=2))}</pre>'
    )
    parts.append("</details></article>")
    return "\n".join(parts)


def render(
    catalog: dict,
    source: Path,
    template: str,
    command: str,
    judgments: dict | None = None,
) -> str:
    if catalog.get("schema_version") != 1 or not isinstance(
        catalog.get("assets"), list
    ):
        raise ValueError("expected schema_version 1 catalog with assets")
    assets = catalog["assets"]
    collections = sum(asset.get("kind") == "collection" for asset in assets)
    coverage_states = sorted(
        {asset.get("coverage", {}).get("status", "unrecorded") for asset in assets}
    )
    coverage_options = "".join(
        f'<option value="{esc(value)}">{esc(value)}</option>'
        for value in coverage_states
    )
    by_id = {asset["id"]: asset for asset in assets}
    if len(by_id) != len(assets):
        raise ValueError("duplicate asset IDs")
    for asset in assets:
        for relation in asset.get("relations", []):
            if relation["target_id"] not in by_id:
                raise ValueError("dangling relation target")
    if "<body>" not in template or "<script>" not in template:
        raise ValueError("template needs body and inline script blocks")
    preamble = template.split("<body>", 1)[0]
    preamble = re.sub(
        r"<title>.*?</title>",
        "<title>File inspection catalog</title>",
        preamble,
        flags=re.S,
    )
    preamble = re.sub(
        r'data-accent="[^"]*"', 'data-accent="archive"', preamble, count=1
    )
    preamble = preamble.replace("</head>", f"<style>{STYLE}</style>\n</head>")
    common_script = template.split("<script>", 1)[1].rsplit("</script>", 1)[0]
    generated = _dt.datetime.now(_dt.timezone.utc).isoformat()
    methods = sorted(
        {item["method"] for asset in assets for item in asset["inspections"]}
    )
    type_options = '<option value="">All document types</option>' + "".join(
        f'<option value="{esc(value)}">{esc(value)}</option>'
        for value in sorted({document_type(asset) for asset in assets} - {""})
    )
    options = "".join(
        f'<option value="{esc(method)}">{esc(method)}</option>' for method in methods
    )
    relationship_rows = []
    for asset in assets:
        for relation in asset.get("relations", []):
            target = by_id[relation["target_id"]]
            relationship_rows.append(
                f'<tr><td><a href="#asset-{esc(asset["id"])}">{esc(asset["title"])}</a></td>'
                f"<td>{esc(relation['type'].replace('_', ' '))}</td>"
                f'<td><a href="#asset-{esc(target["id"])}">{esc(target["title"])}</a></td>'
                f"<td>{esc(relation['basis'])}</td></tr>"
            )
    cards = "\n".join(
        render_asset(asset, by_id, judgments, catalog)
        for asset in sorted(assets, key=lambda a: a["title"].casefold())
    )
    # The canonical data is embedded losslessly, but cannot terminate its script element.
    data = (
        json.dumps(catalog, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace("&", "\\u0026")
    )
    return f'''{preamble}
<body>
<header class="page"><h1>File inspection catalog</h1><span class="chip">private · portable</span>
<span class="spacer"></span><button class="fs" onclick="fs(-1)">A−</button>
<button class="fs" onclick="fs(1)">A+</button><button class="theme" onclick="tgl()">◐ theme</button></header>
<div class="layout"><nav id="toc" aria-label="contents"></nav><main>
<section id="about"><h2>Knowledge retained from inspections</h2>
<p>Descriptions, original paths and relationships stay attached to stable asset IDs. Descriptions are authored observations;
each record states the inspected surface and its limits. A title-page or filename inspection does not imply a full-content review.</p>
<dl class="meta"><dt>generated</dt><dd><time class="age" datetime="{esc(generated)}">{esc(generated)}</time></dd>
<dt>catalog updated</dt><dd>{esc(catalog["updated_at"])}</dd><dt>inspection dates</dt><dd>Recorded individually below</dd>
<dt>canonical source</dt><dd>{path_link(str(source))}</dd><dt>basis</dt><dd>Authored observations and attributed source metadata; counts derived from catalog records</dd></dl>
<div class="tiles"><div class="tile"><span class="n">{len(assets)}</span><span class="l">catalog records</span></div>
<div class="tile"><span class="n">{collections}</span><span class="l">collections described</span></div>
<div class="tile"><span class="n">{len(relationship_rows)}</span><span class="l">explicit relationships</span></div></div>
<p>Inspection counts describe each record's stated scope. Collections can overlap; their counts are not a filesystem-wide completion percentage. Organization proposals are not executed moves.</p>
</section>
<section id="catalog"><h2>Browse files and collections</h2>
<div class="catalog-controls" hidden><label>Search descriptions, tags and old names
<input id="catalog-query" type="search" placeholder="certificate, GPU, postcard…"></label>
<label>Inspection method<select id="catalog-method"><option value="">All methods</option>{options}</select></label>
<label>Record kind<select id="catalog-kind"><option value="">Files and collections</option><option value="collection">Collections</option><option value="file">Files</option></select></label>
<label>Document type<select id="catalog-document-type">{type_options}</select></label>
<label>Inspection coverage<select id="catalog-coverage"><option value="">All coverage</option>{coverage_options}</select></label>
<button class="fs" id="catalog-reset">Reset filters</button></div>
<p id="catalog-count" class="catalog-count" aria-live="polite">{len(assets)} records shown</p>
{cards}</section>
<section id="relationships"><h2>Relationships and their evidence</h2>
<p>These links are explicit assertions with a stated basis. They do not identify unknown people or imply causal relationships.</p>
<div class="tablewrap"><table><thead><tr><th>From</th><th>Relationship</th><th>To</th><th>Basis</th></tr></thead>
<tbody>{"".join(relationship_rows)}</tbody></table></div></section>
<section id="maintenance"><h2>Updating this view</h2>
<p>Edit observations through the catalog tool, retain prior inspections and path history, then regenerate this view.
The page does not edit source files or send annotations anywhere. Original-file links require local access.</p>
<pre class="catalog-data">{esc(command)}</pre></section>
</main></div>
<script type="application/json" id="catalog-source">{data}</script>
<script>{common_script}</script>
<script>{SCRIPT}</script>
</body></html>'''
