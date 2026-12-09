import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Generator, Optional
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI()

DEFAULT_COOKIE = os.environ.get("ESSELUNGA_COOKIE", "")
CACHE_TTL_SECONDS = 1200  # 20 minutes

MENU_PRODUCTSET_CACHE: dict[str, list[int]] = {}
CATALOG_CACHE: dict[str, tuple[float, list[dict]]] = {}

CATEGORY_MENU_IDS = [
    # Stagionali & Novità Alimentari
    "600000001051062",  # Specialità di Natale
    "600000001051066",  # Menù delle Feste
    "600000001033374",  # Aspettando l'Epifania
    "600000001048359",  # Ultime Occasioni
    "300000001002633",  # Tutte le Novità

    # Reparti Alimentari & Bevande
    "600000001047175",  # Frutta
    "600000001047177",  # Verdura
    "300000001002007",  # Carne
    "300000001002027",  # Pesce e Sushi
    "600000001047244",  # Formaggi
    "600000001047246",  # Salumi
    "600000001047248",  # Latte, Yogurt e Uova
    "300000001002050",  # Pane e Sostitutivi
    "300000001002033",  # Gastronomia
    "300000001021465",  # Biologico
    "300000001006876",  # Vegetariano e Vegano
    "600000001047565",  # Piatti Pronti e Cibi Etnici
    "600000001047586",  # Caffè, Colazione e Merende
    "300000001019692",  # Patatine e Dolciumi
    "600000001047712",  # Pasta, Riso e Sughi
    "300000001002399",  # Dispensa
    "300000001002075",  # Surgelati e Gelati
    "300000001002062",  # Acqua, Bibite e Birra
    "600000001033930",  # Senza Glutine
    "300000001033931",  # Senza Lattosio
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
    kwargs.setdefault("timeout", (6, 15))
    for attempt in range(3):
        try:
            resp = session.request(method, url, **kwargs)
        except requests.exceptions.ConnectTimeout:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
            continue

        if resp.status_code == 404:
            return None
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
        retry_after = int(resp.headers.get("Retry-After", 3 * (attempt + 1)))
        time.sleep(min(retry_after, 10))
    resp.raise_for_status()
    return resp


def resolve_menu_product_sets(session: requests.Session, headers: dict, menu_id: str) -> tuple[str, list[int]]:
    if menu_id in MENU_PRODUCTSET_CACHE:
        return menu_id, MENU_PRODUCTSET_CACHE[menu_id]
    time.sleep(0.30)
    req_headers = {**headers, "Referer": f"https://spesaonline.esselunga.it/commerce/nav/supermercato/store/menu/{menu_id}"}
    r_menu = request_with_backoff(
        session, "GET", f"https://spesaonline.esselunga.it/commerce/resources/menu/{menu_id}",
        headers=req_headers
    )
    ps_ids = find_product_set_ids(r_menu.json()) if r_menu is not None else []
    MENU_PRODUCTSET_CACHE[menu_id] = ps_ids
    return menu_id, ps_ids


def fetch_productset_batch(session: requests.Session, headers: dict, menu_id: str, ps_ids: list[int]) -> list[dict]:
    req_headers = {**headers, "Referer": f"https://spesaonline.esselunga.it/commerce/nav/supermercato/store/menu/{menu_id}"}
    plp_url = "https://spesaonline.esselunga.it/commerce/resources/displayable/productset"
    all_entities = []
    start = 0

    while True:
        time.sleep(0.30)
        payload = {
            "filters": [],
            "length": 60,
            "menuItemId": int(menu_id),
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
        all_entities.extend(entities)
        start += len(entities)

    return all_entities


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


def stream_search(req: QueryRequest) -> Generator[str, None, None]:
    cookie = " ".join((req.cookie or DEFAULT_COOKIE).split())
    low = round(min(req.min_price, req.max_price), 2)
    high = round(max(req.min_price, req.max_price), 2)
    t0 = time.time()

    cache_key = hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:16]
    now = time.time()

    # Fast path: serve from 20-minute RAM cache
    if not req.force_refresh and cache_key in CATALOG_CACHE:
        cached_at, cached_items = CATALOG_CACHE[cache_key]
        if now - cached_at < CACHE_TTL_SECONDS and cached_items:
            matches = filter_catalog(cached_items, low, high, req.only_discounts)
            yield json.dumps({
                "type": "done",
                "count": len(matches),
                "total_scanned": len(cached_items),
                "from_cache": True,
                "elapsed_seconds": round(time.time() - t0, 2),
                "errors": [],
                "items": matches,
            }) + "\n"
            return

    session = requests.Session()
    headers = make_headers(cookie)

    seen_ps_ids: set[int] = set()
    work_batches: list[tuple[str, list[int]]] = []
    errors = []
    consecutive_timeouts = 0
    total_menus = len(CATEGORY_MENU_IDS)

    yield json.dumps({
        "type": "progress",
        "step": f"Step 1/2: Checking {total_menus} categories...",
        "percent": 2,
    }) + "\n"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(resolve_menu_product_sets, session, headers, mid) for mid in CATEGORY_MENU_IDS]
        done_menus = 0
        for future in as_completed(futures):
            done_menus += 1
            try:
                mid, ps_ids = future.result()
                consecutive_timeouts = 0
                unique_ids = [pid for pid in ps_ids if pid not in seen_ps_ids]
                if unique_ids:
                    seen_ps_ids.update(unique_ids)
                    work_batches.append((mid, unique_ids))
            except Exception as e:
                err_msg = str(e)
                if len(errors) < 3:
                    errors.append(err_msg)
                if "ConnectTimeout" in err_msg or "timed out" in err_msg:
                    consecutive_timeouts += 1
                    if consecutive_timeouts >= 3 and not work_batches:
                        for f in futures:
                            f.cancel()
                        yield json.dumps({
                            "type": "done",
                            "count": 0,
                            "total_scanned": 0,
                            "from_cache": False,
                            "elapsed_seconds": round(time.time() - t0, 2),
                            "errors": ["Esselunga timed out connections from Azure (temporary WAF rate-limit). Wait 2 minutes and try again."],
                            "items": [],
                        }) + "\n"
                        return

            pct = int(5 + (done_menus / total_menus) * 20)
            yield json.dumps({
                "type": "progress",
                "step": f"Step 1/2: Categories {done_menus}/{total_menus} ({len(work_batches)} shelves queued)",
                "percent": pct,
            }) + "\n"

    products_by_code: dict[str, dict] = {}
    total_batches = len(work_batches)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(fetch_productset_batch, session, headers, mid, ps_ids): mid
            for mid, ps_ids in work_batches
        }
        done_batches = 0
        for future in as_completed(futures):
            done_batches += 1
            mid = futures[future]
            try:
                entities = future.result()
                for raw in entities:
                    norm = normalize_product(raw)
                    if norm:
                        products_by_code[norm["code"]] = norm
            except Exception as e:
                if len(errors) < 3:
                    errors.append(f"{mid}: {str(e)}")

            pct = int(25 + (done_batches / max(total_batches, 1)) * 75)
            yield json.dumps({
                "type": "progress",
                "step": f"Step 2/2: Shelf {done_batches}/{total_batches} • {len(products_by_code)} products scanned...",
                "percent": pct,
            }) + "\n"

    catalog_list = list(products_by_code.values())
    if catalog_list:
        CATALOG_CACHE[cache_key] = (time.time(), catalog_list)

    matches = filter_catalog(catalog_list, low, high, req.only_discounts)
    yield json.dumps({
        "type": "done",
        "count": len(matches),
        "total_scanned": len(catalog_list),
        "from_cache": False,
        "elapsed_seconds": round(time.time() - t0, 2),
        "errors": errors,
        "items": matches,
    }) + "\n"


@app.post("/api/search")
def search_catalog(req: QueryRequest):
    cookie = " ".join((req.cookie or DEFAULT_COOKIE).split())
    if not cookie:
        raise HTTPException(status_code=400, detail="Missing Esselunga session cookie.")
    return StreamingResponse(stream_search(req), media_type="application/x-ndjson")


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
        <input id="minPrice" type="number" step="0.01" min="0" value="1.00" />
      </div>
      <div>
        <label>Max Price (€)</label>
        <input id="maxPrice" type="number" step="0.01" min="0" value="1.10" />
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
        <div id="progText" style="font-size:14px;font-weight:600">Connecting to Esselunga...</div>
        <div class="prog-wrap"><div id="progBar" class="prog-bar"></div></div>
      </div>`;

      try {
        const res = await fetch('/api/search', {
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

        if (!res.ok) {
          const err = await res.json();
          throw new Error(err.detail || 'Request failed');
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let finalData = null;

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split('\\n');
          buffer = lines.pop();

          for (const line of lines) {
            if (!line.trim()) continue;
            const msg = JSON.parse(line);
            if (msg.type === 'progress') {
              const pText = document.getElementById('progText');
              const pBar = document.getElementById('progBar');
              if (pText) pText.textContent = msg.step;
              if (pBar) pBar.style.width = msg.percent + '%';
            } else if (msg.type === 'done') {
              finalData = msg;
            }
          }
        }

        document.getElementById('refresh').checked = false;
        if (!finalData) throw new Error('Stream ended unexpectedly.');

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