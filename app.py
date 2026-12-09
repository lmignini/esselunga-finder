import hashlib
import os
import threading
import time
import uuid
from typing import Optional
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI()

DEFAULT_COOKIE = os.environ.get("ESSELUNGA_COOKIE", "")
CACHE_TTL_SECONDS = 1200  # 20 minutes

MENU_PRODUCTSET_CACHE: dict[str, list[int]] = {}
CATALOG_CACHE: dict[str, tuple[float, list[dict]]] = {}
JOBS: dict[str, dict] = {}

CATEGORY_MENU_IDS = [
    # Reparti Alimentari & Bevande principali
    "300000001002050",  # Pane e Sostitutivi
    "600000001047248",  # Latte, Yogurt e Uova
    "600000001047712",  # Pasta, Riso e Sughi
    "300000001002399",  # Dispensa
    "600000001047586",  # Caffè, Colazione e Merende
    "300000001002062",  # Acqua, Bibite e Birra
    "600000001047175",  # Frutta
    "600000001047177",  # Verdura
    "300000001002007",  # Carne
    "300000001002027",  # Pesce e Sushi
    "600000001047244",  # Formaggi
    "600000001047246",  # Salumi
    "300000001002033",  # Gastronomia
    "600000001047565",  # Piatti Pronti e Cibi Etnici
    "300000001019692",  # Patatine e Dolciumi
    "300000001002075",  # Surgelati e Gelati
    "300000001021465",  # Biologico
    "300000001006876",  # Vegetariano e Vegano
    "600000001033930",  # Senza Glutine
    "600000001033931",  # Senza Lattosio
    "600000001048359",  # Ultime Occasioni
    "300000001002633",  # Tutte le Novità
    "600000001051062",  # Specialità di Natale
    "600000001051066",  # Menù delle Feste
    "600000001033374",  # Aspettando l'Epifania
]


class QueryRequest(BaseModel):
    min_price: float
    max_price: float
    only_discounts: bool = False
    force_refresh: bool = False
    cookie: Optional[str] = None


def make_headers(cookie: str) -> dict:
    return {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://spesaonline.esselunga.it",
        "Referer": "https://spesaonline.esselunga.it/",
        "X-Page-Path": "supermercato",
        "Cookie": " ".join(cookie.split()),
    }


def find_product_set_ids(node) -> list[int]:
    ids = []
    if isinstance(node, dict):
        if isinstance(node.get("menuItemProductSets"), list):
            for entry in node["menuItemProductSets"]:
                if isinstance(entry, dict):
                    pk = entry.get("pk") or {}
                    ps_id = pk.get("productSetId") or entry.get("productSetId")
                    if isinstance(ps_id, int):
                        ids.append(ps_id)
        if isinstance(node.get("productSetIds"), list):
            ids.extend(node["productSetIds"])
        for v in node.values():
            ids.extend(find_product_set_ids(v))
    elif isinstance(node, list):
        for item in node:
            ids.extend(find_product_set_ids(item))
    return list(dict.fromkeys(ids))


def request_with_backoff(session: requests.Session, method: str, url: str, **kwargs) -> Optional[requests.Response]:
    kwargs.setdefault("timeout", (5, 12))
    for attempt in range(2):
        resp = session.request(method, url, **kwargs)
        if resp.status_code == 404:
            return None
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
        retry_after = int(resp.headers.get("Retry-After", 4 * (attempt + 1)))
        time.sleep(min(retry_after, 10))
    resp.raise_for_status()
    return resp


def normalize_product(item: dict) -> Optional[dict]:
    base_price = item.get("price")
    disc_price = item.get("discountedPrice")
    active_price = disc_price if disc_price is not None else base_price
    if active_price is None:
        return None

    code = str(item.get("code") or item.get("id"))
    brand = (item.get("brand") or "").strip()
    name = (item.get("description") or "").strip()
    if brand and name.lower().startswith(brand.lower()):
        brand = ""

    images = item.get("images") or []
    thumb = (images[0].get("small") if images and isinstance(images[0], dict) else None) or item.get("imageURL") or ""

    promo_texts = [
        v.get("text", "").strip()
        for v in (item.get("values") or [])
        if v.get("text")
    ]

    is_discounted = (
        disc_price is not None
        and base_price is not None
        and float(disc_price) < float(base_price)
    )

    return {
        "code": code,
        "brand": brand,
        "name": name,
        "image": thumb,
        "unit_price": (item.get("label") or "").strip(),
        "price": float(active_price),
        "original_price": float(base_price) if base_price else None,
        "discounted": is_discounted,
        "promo": " • ".join(promo_texts),
    }


def filter_catalog(catalog: list[dict], low: float, high: float, only_discounts: bool) -> list[dict]:
    matches = []
    for item in catalog:
        if only_discounts and not item["discounted"]:
            continue
        p = round(item["price"], 2)
        if low <= p <= high:
            matches.append(item)
    matches.sort(key=lambda x: (x["price"], x["name"]))
    return matches


def run_background_job(job_id: str, cookie: str, low: float, high: float, only_discounts: bool, force_refresh: bool):
    job = JOBS[job_id]
    t0 = time.time()
    cache_key = hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:16]

    try:
        if not force_refresh and cache_key in CATALOG_CACHE:
            cached_at, cached_items = CATALOG_CACHE[cache_key]
            if time.time() - cached_at < CACHE_TTL_SECONDS and cached_items:
                matches = filter_catalog(cached_items, low, high, only_discounts)
                job.update({
                    "status": "done",
                    "percent": 100,
                    "count": len(matches),
                    "total_scanned": len(cached_items),
                    "from_cache": True,
                    "elapsed_seconds": round(time.time() - t0, 2),
                    "errors": [],
                    "items": matches,
                })
                return

        session = requests.Session()
        headers = make_headers(cookie)
        job["step"] = "Testing connection to Esselunga..."
        job["percent"] = 3

        # Fast 4-second probe
        first_mid = CATEGORY_MENU_IDS[0]
        probe = session.get(
            f"https://spesaonline.esselunga.it/commerce/resources/menu/{first_mid}",
            headers={**headers, "Referer": f"https://spesaonline.esselunga.it/commerce/nav/supermercato/store/menu/{first_mid}"},
            timeout=(4, 8),
        )
        if probe.status_code in (401, 403):
            job.update({
                "status": "done",
                "percent": 100,
                "count": 0,
                "total_scanned": 0,
                "from_cache": False,
                "elapsed_seconds": round(time.time() - t0, 2),
                "errors": [f"Session cookie rejected (HTTP {probe.status_code}). Paste a fresh Cookie header."],
                "items": [],
            })
            return
        probe.raise_for_status()
        MENU_PRODUCTSET_CACHE[first_mid] = find_product_set_ids(probe.json())

        # Step 1: Resolve productSetIds sequentially (1 worker = WAF safe)
        seen_ps_ids: set[int] = set()
        work_batches: list[tuple[str, list[int]]] = []
        errors = []
        total_menus = len(CATEGORY_MENU_IDS)

        for idx, mid in enumerate(CATEGORY_MENU_IDS, start=1):
            if mid in MENU_PRODUCTSET_CACHE:
                ps_ids = MENU_PRODUCTSET_CACHE[mid]
            else:
                time.sleep(0.45)
                req_headers = {**headers, "Referer": f"https://spesaonline.esselunga.it/commerce/nav/supermercato/store/menu/{mid}"}
                r_menu = request_with_backoff(
                    session, "GET", f"https://spesaonline.esselunga.it/commerce/resources/menu/{mid}",
                    headers=req_headers
                )
                ps_ids = find_product_set_ids(r_menu.json()) if r_menu is not None else []
                MENU_PRODUCTSET_CACHE[mid] = ps_ids

            unique_ids = [pid for pid in ps_ids if pid not in seen_ps_ids]
            if unique_ids:
                seen_ps_ids.update(unique_ids)
                work_batches.append((mid, unique_ids))

            job["step"] = f"Step 1/2: Categories {idx}/{total_menus} ({len(work_batches)} shelves)"
            job["percent"] = int(5 + (idx / total_menus) * 20)

        # Step 2: Paginate shelves
        products_by_code: dict[str, dict] = {}
        total_batches = len(work_batches)
        plp_url = "https://spesaonline.esselunga.it/commerce/resources/displayable/productset"

        for b_idx, (mid, ps_ids) in enumerate(work_batches, start=1):
            req_headers = {**headers, "Referer": f"https://spesaonline.esselunga.it/commerce/nav/supermercato/store/menu/{mid}"}
            start = 0
            try:
                while True:
                    time.sleep(0.45)
                    payload = {
                        "filters": [],
                        "length": 60,
                        "menuItemId": int(mid),
                        "productSetIds": ps_ids,
                        "rmtCookieAllowed": False,
                        "sort": None,
                        "start": start,
                    }
                    r_plp = request_with_backoff(session, "POST", plp_url, json=payload, headers=req_headers)
                    if r_plp is None:
                        break
                    entities = (r_plp.json() or {}).get("entities") or []
                    if not entities:
                        break
                    for raw in entities:
                        norm = normalize_product(raw)
                        if norm:
                            products_by_code[norm["code"]] = norm
                    start += len(entities)
            except Exception as e:
                if len(errors) < 3:
                    errors.append(f"{mid}: {str(e)}")

            job["step"] = f"Step 2/2: Shelf {b_idx}/{total_batches} • {len(products_by_code)} products..."
            job["percent"] = int(25 + (b_idx / max(total_batches, 1)) * 75)

        catalog_list = list(products_by_code.values())
        if catalog_list:
            CATALOG_CACHE[cache_key] = (time.time(), catalog_list)

        matches = filter_catalog(catalog_list, low, high, only_discounts)
        job.update({
            "status": "done",
            "percent": 100,
            "count": len(matches),
            "total_scanned": len(catalog_list),
            "from_cache": False,
            "elapsed_seconds": round(time.time() - t0, 2),
            "errors": errors,
            "items": matches,
        })
    except Exception as e:
        job.update({
            "status": "done",
            "percent": 100,
            "count": 0,
            "total_scanned": 0,
            "from_cache": False,
            "elapsed_seconds": round(time.time() - t0, 2),
            "errors": [f"Esselunga unreachable right now ({type(e).__name__}: {e}). Wait a few minutes and retry."],
            "items": [],
        })


@app.post("/api/search")
def start_search(req: QueryRequest):
    cookie = " ".join((req.cookie or DEFAULT_COOKIE).split())
    if not cookie:
        raise HTTPException(status_code=400, detail="Missing Esselunga session cookie.")

    low = round(min(req.min_price, req.max_price), 2)
    high = round(max(req.min_price, req.max_price), 2)

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "status": "running",
        "step": "Starting scan...",
        "percent": 1,
    }

    t = threading.Thread(
        target=run_background_job,
        args=(job_id, cookie, low, high, req.only_discounts, req.force_refresh),
        daemon=True,
    )
    t.start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job expired or not found. Please search again.")
    return job


@app.get("/", response_class=HTMLResponse)
def mobile_ui():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Esselunga Price Finder</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 520px; margin: 0 auto; padding: 16px; background: #f7f7f8; }
    .card { background: #fff; padding: 16px; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08); margin-bottom: 16px; }
    .row { display: flex; gap: 10px; }
    .row > div { flex: 1; }
    label { display: block; font-size: 13px; font-weight: 600; margin: 10px 0 4px; }
    input, textarea, button { width: 100%; box-sizing: border-box; padding: 10px; border-radius: 8px; border: 1px solid #ccc; font-size: 15px; }
    button { background: #d6001c; color: #fff; border: none; font-weight: 700; margin-top: 14px; cursor: pointer; }
    button:disabled { opacity: 0.6; }
    .prog-wrap { background: #eee; border-radius: 99px; height: 8px; overflow: hidden; margin: 10px 0 6px; }
    .prog-bar { background: #d6001c; height: 100%; width: 0%; transition: width 0.25s ease; }
    .item { display: flex; gap: 12px; align-items: center; border-bottom: 1px solid #eee; padding: 10px 0; }
    .item img { width: 56px; height: 56px; object-fit: contain; border-radius: 6px; background: #fafafa; flex-shrink: 0; }
    .badge { background: #ffe5e8; color: #b00017; padding: 2px 6px; border-radius: 4px; font-size: 12px; font-weight: 600; }
    .meta { font-size: 12px; color: #666; margin-top: 3px; }
    .checks { display: flex; gap: 16px; margin-top: 10px; font-size: 13px; font-weight: 600; }
    .checks label { margin: 0; display: flex; align-items: center; gap: 5px; cursor: pointer; }
    .checks input { width: auto; }
  </style>
</head>
<body>
  <div class="card">
    <h2 style="margin-top:0">Esselunga Price Finder</h2>
    <div class="row">
      <div>
        <label>Min Price (€)</label>
        <input id="minPrice" type="number" step="0.01" min="0" value="1.45" />
      </div>
      <div>
        <label>Max Price (€)</label>
        <input id="maxPrice" type="number" step="0.01" min="0" value="1.45" />
      </div>
    </div>

    <div class="checks">
      <label><input id="discounts" type="checkbox" /> Only discounted</label>
      <label><input id="refresh" type="checkbox" /> Refresh catalog</label>
    </div>

    <details style="margin-top:10px" open>
      <summary style="font-size:13px;font-weight:600;cursor:pointer">Session Cookie</summary>
      <label>Cookie Header</label>
      <textarea id="cookie" rows="3" placeholder="Paste Esselunga Cookie header..."></textarea>
    </details>

    <button id="btn" onclick="runQuery()">Search Catalog</button>
  </div>
  <div id="results"></div>

  <script>
    document.getElementById('cookie').value = localStorage.getItem('ess_cookie') || '';
    const sleep = ms => new Promise(r => setTimeout(r, ms));

    async function runQuery() {
      const btn = document.getElementById('btn');
      const resDiv = document.getElementById('results');
      const cookie = document.getElementById('cookie').value;
      localStorage.setItem('ess_cookie', cookie);

      const minVal = parseFloat(document.getElementById('minPrice').value);
      const maxVal = parseFloat(document.getElementById('maxPrice').value);

      btn.disabled = true;
      btn.textContent = 'Scanning...';
      resDiv.innerHTML = `<div class="card">
        <div id="progText" style="font-size:14px;font-weight:600">Starting scan...</div>
        <div class="prog-wrap"><div id="progBar" class="prog-bar" style="width:2%"></div></div>
      </div>`;

      try {
        const startRes = await fetch('/api/search', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            min_price: isNaN(minVal) ? 0 : minVal,
            max_price: isNaN(maxVal) ? (isNaN(minVal) ? 0 : minVal) : maxVal,
            only_discounts: document.getElementById('discounts').checked,
            force_refresh: document.getElementById('refresh').checked,
            cookie: cookie
          })
        });
        const startData = await startRes.json();
        if (!startRes.ok) throw new Error(startData.detail || 'Failed to start search');

        const jobId = startData.job_id;
        let finalData = null;

        while (true) {
          await sleep(1200);
          const pollRes = await fetch(`/api/status/${jobId}`);
          const statusData = await pollRes.json();
          if (!pollRes.ok) throw new Error(statusData.detail || 'Status check failed');

          if (statusData.status === 'running') {
            const pText = document.getElementById('progText');
            const pBar = document.getElementById('progBar');
            if (pText) pText.textContent = statusData.step;
            if (pBar) pBar.style.width = statusData.percent + '%';
          } else {
            finalData = statusData;
            break;
          }
        }

        document.getElementById('refresh').checked = false;

        const errHtml = (finalData.errors && finalData.errors.length)
          ? `<div class="meta" style="color:#b00017">Errors: ${finalData.errors.join(' | ')}</div>` : '';

        resDiv.innerHTML = `<div class="card">
          <strong>${finalData.count} items found</strong>
          <div class="meta">Scanned ${finalData.total_scanned} products in ${finalData.elapsed_seconds}s ${finalData.from_cache ? '(instant cache)' : '(live fetch)'}</div>
          ${errHtml}` +
          finalData.items.map(i => `
            <div class="item">
              ${i.image ? `<img src="${i.image}" loading="lazy" alt="" />` : ''}
              <div>
                <div>${i.brand ? `<strong>${i.brand}</strong> ` : ''}${i.name}</div>
                <div><strong>€${i.price.toFixed(2)}</strong> <span class="meta">${i.unit_price}</span> ${i.discounted ? `<span class="badge">Was €${i.original_price.toFixed(2)}</span>` : ''}</div>
                ${i.promo ? `<div class="meta">${i.promo}</div>` : ''}
              </div>
            </div>`).join('') + `</div>`;
      } catch (e) {
        resDiv.innerHTML = `<div class="card" style="color:#b00017">${e.message}</div>`;
      } finally {
        btn.disabled = false;
        btn.textContent = 'Search Catalog';
      }
    }
  </script>
</body>
</html>"""