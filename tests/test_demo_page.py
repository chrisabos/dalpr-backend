"""The sales demo at /demo/: it must never reach real data, and must answer like the real API."""
import json
import re
import shutil
import subprocess

import pytest

from app import demo_page
from app.config import settings
from app.similar import closeness
from tests.conftest import buy, jpeg, make_contributor, report
from tests.test_accounts import agency_signup, clock, verify_agency  # noqa: F401  (clock is a fixture)

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs Node to run demo.js")


def run_js(script):
    """Runs ``script`` with Demo loaded; it returns what the script passes to out()."""
    js = (f"const Demo = require({json.dumps(str(demo_page.DEMO_DIR / 'demo.js'))});"
          "const get = (p) => Demo.handle('GET', p), post = (p, b) => Demo.handle('POST', p, b);"
          "const out = (x) => console.log(JSON.stringify(x));" + script)
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_demo_is_served_and_cannot_send_anything(client):
    assert client.get("/demo", follow_redirects=False).headers["location"] == "/demo/"
    r = client.get("/demo/")
    csp = r.headers["content-security-policy"]
    assert r.status_code == 200 and "connect-src 'none'" in csp and "unsafe-inline" not in csp
    assert "noindex" in r.headers["x-robots-tag"]
    for url in re.findall(r'(?:src|href)="(/[^"]+)"', r.text):
        assert client.get(url).status_code == 200, url
    assert r.text.index("/demo/demo.js") < r.text.index("/portal/common.js")  # fetch is replaced first
    assert client.get("/demo/demo_page.py").status_code == 404
    assert "connect-src 'self'" in client.get("/portal/").headers["content-security-policy"]  # the real one is unchanged


def test_one_file_copy_needs_nothing_else():
    html = demo_page.standalone()
    assert not re.search(r'<script src|<link rel="stylesheet"|url\("?/|href="/', html.split("<script>")[0])
    assert "<script src" not in html and html.count("window.Portal = ") == 1


def fields(x):
    """The names in an answer, all the way down; a list counts as its first item."""
    if isinstance(x, dict):
        return {k: fields(v) for k, v in x.items()}
    return [fields(x[0])] if isinstance(x, list) and x else None


@needs_node
def test_demo_answers_have_the_same_fields_as_the_real_api(client, clock):  # noqa: F811
    b = agency_signup(client, clock)
    verify_agency(client, b)
    settings_in = {"webhook_url": "https://dispatch.example.gov/alpr", "alert_email": None, "rotate_secret": True}
    real = {"alert_settings": b.send("PUT", "/v1/agency/alert-settings", settings_in).json()}
    entry = {"plate": "DEMO147", "reason": "stolen_vehicle", "source": "ncic", "case_reference": "26-1", "days": 14}
    real["created"] = b.post("/v1/taskings", entry).json()
    driver, _ = make_contributor(client, "driver@example.com")
    for plate in ("DEMO147", "DEMO82S"):
        sid = report(client, driver, plate=plate, confidence=.9, minutes_ago=0)["sighting_id"]
        client.put(f"/v1/sightings/{sid}/photo", content=jpeg(b"p"), headers={**driver, "Content-Type": "image/jpeg"})
        client.put(f"/v1/sightings/{sid}/scene", content=jpeg(b"s"),
                   headers={**driver, "Content-Type": "image/jpeg", "X-Plate-Box": "0.35,0.6,0.65,0.8"})
    tid = real["created"]["tasking_id"]
    check = "/v1/plates/DEMO825/availability?purpose=law_enforcement&similar=true"
    looked = b.post("/v1/purchases", {"plate": "DEMO82S", "purpose": "law_enforcement", "case_reference": "26-2",
                                      "idempotency_key": "idem-demo-1", "searched_plate": "DEMO825"})
    assert looked.status_code == 201, looked.text
    real |= {"bought": looked.json(), "lookup": b.get(f"/v1/purchases/{looked.json()['purchase_id']}").json(),
             "entry": b.get(f"/v1/taskings/{tid}").json(), "check": b.get(check).json()}
    for name, path in (("me", "/v1/auth/me"), ("agency", "/v1/agency/me"), ("list", "/v1/taskings"), ("lookups", "/v1/purchases"),
                       ("usage", "/v1/agency/usage"), ("users", "/v1/agency/users"), ("audit", "/v1/agency/audit?days=90")):
        real[name] = b.get(path).json()

    demo = run_js(f"""
      const alert_settings = Demo.handle('PUT', '/v1/agency/alert-settings', {json.dumps(settings_in)});
      const created = post('/v1/taskings', {json.dumps(entry)});
      Demo.simulate();
      const check = get({json.dumps(check)});
      const bought = post('/v1/purchases', {{ plate: 'DEMO82S', purpose: 'law_enforcement', case_reference: '26-2' }});
      out({{ alert_settings, created, check, bought, lookup: get('/v1/purchases/' + bought.purchase_id),
        entry: get('/v1/taskings/' + created.tasking_id), me: get('/v1/auth/me'), agency: get('/v1/agency/me'),
        list: get('/v1/taskings'), lookups: get('/v1/purchases'), usage: get('/v1/agency/usage'),
        users: get('/v1/agency/users'), audit: get('/v1/agency/audit?days=90') }});""")
    for name in real:
        assert fields(demo[name]) == fields(real[name]), name
    assert demo["agency"]["tasking_options"] == real["agency"]["tasking_options"]
    assert demo["check"]["lookback_days"] == settings.effective_lookback_days


@needs_node
def test_the_story_the_demo_tells():
    r = run_js("""
      const check = (p) => get(`/v1/plates/${p}/availability?purpose=law_enforcement&similar=true`);
      const near = check('DEMO825'), exact = check('DEMO714'), none = check('ABC1234');
      const t = post('/v1/taskings', { plate: 'test 407', reason: 'stolen_vehicle', source: 'ncic', case_reference: '26-9', days: 14 });
      const before = get('/v1/taskings/' + t.tasking_id), hit = Demo.simulate(), after = get('/v1/taskings/' + t.tasking_id);
      const hits = []; let h; while ((h = Demo.simulate())) hits.push(h.plate);
      out({ near, exact, none, before, hit, after, hits, seen: get('/v1/taskings?active_only=false').map((x) => x.plate) });""")
    assert not r["near"]["available"] and [s["plate"] for s in r["near"]["similar"]] == ["DEMO82S", "DEMO895"]
    assert r["exact"]["available"] and not r["exact"]["similar"]
    assert not r["none"]["available"] and not r["none"]["similar"]
    assert r["before"]["latest_sighting"] is None and r["hit"]["plate"] == "TEST407"  # the plate just added
    assert r["after"]["match_count"] == 1 and r["after"]["latest_sighting"]["photo_url"]
    assert len(r["hits"]) == len(set(r["hits"])) and "TEST407" not in r["hits"]  # one alert per 15 minutes
    assert all(re.fullmatch(r"(DEMO|TEST)\d{3}", p) for p in r["seen"])  # never a plate that could be someone's


@needs_node
def test_demo_finds_the_close_matches_the_server_would():
    plates = ["DEMO825", "DEMO82S", "DEMO895", "DEMO8255", "DEM0825", "DEMO82", "DEMO147", "TEST825", "DEMO8B5"]
    js = run_js("""const src = require('fs').readFileSync(require.resolve(process.argv[1] || '%s'), 'utf8');
      const f = new Function(src.slice(src.indexOf('const LOOKALIKES'), src.indexOf('function similar')) + 'return closeness;')();
      const ps = %s; out(ps.map((a) => ps.map((b) => f(a, b))));""" % (demo_page.DEMO_DIR / "demo.js", json.dumps(plates)))
    assert js == [[closeness(a, b) for b in plates] for a in plates]
