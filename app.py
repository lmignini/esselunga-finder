import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI()

DEFAULT_COOKIE = os.environ.get("ESSELUNGA_COOKIE", "")

# In-memory cache so we only fetch /menu/{id} once per container session
MENU_PRODUCTSET_CACHE: dict[str, list[int]] = {}

CATEGORY_MENU_IDS = [
    "600000001051036", "600000001051037", "600000001051042", "600000001051062",
    "600000001051066", "600000001048359", "600000001048536", "600000001048541",
    "600000001048542", "600000001048543", "600000001048544", "600000001048545",
    "600000001048546", "600000001048547", "600000001048548", "600000001048549",
    "600000001048550", "600000001048551", "600000001048552", "600000001050393",
    "600000001048553", "600000001033374", "600000001047175", "600000001047177",
    "300000001002007", "300000001002027", "600000001047244", "600000001047246",
    "600000001047248", "300000001002050", "300000001002033", "300000001021465",
    "300000001006876", "600000001047565", "600000001047586", "300000001019692",
    "600000001047712", "300000001002399", "300000001002075", "300000001002062",
    "300000001002081", "300000001002206", "300000001034067", "300000001034208",
    "300000001002264", "300000001002278", "300000001024351", "300000001021339",
    "300000001002633", "300000001033315", "600000001049662", "300000001033930",
    "600000001033931", "300000001002681", "600000001050328", "300000001003458",
]

class QueryRequest(BaseModel):
    target_price: float
    only_discounts: bool = False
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
    for attempt in range(4):
        resp = session.request(method, url, **kwargs)
        if resp.status_code == 404:
            return None
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
        retry_after = int(resp.headers.get("Retry-After", 2 * (attempt + 1)))
        time.sleep(min(retry_after, 10))
    resp.raise_for_status()
    return resp

def resolve_menu_product_sets(session: requests.Session, headers: dict, menu_id: str) -> tuple[str, list[int]]:
    if menu_id in MENU_PRODUCTSET_CACHE:
        return menu_id, MENU_PRODUCTSET_CACHE[menu_id]
    time.sleep(0.2)
    req_headers = {**headers, "Referer": f"https://spesaonline.esselunga.it/commerce/nav/supermercato/store/menu/{menu_id}"}
    r_menu = request_with_backoff(
        session, "GET", f"https://spesaonline.esselunga.it/commerce/resources/menu/{menu_id}",
        headers=req_headers, timeout=15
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
        time.sleep(0.2)
        payload = {
            "filters": [],
            "length": 60,
            "menuItemId": int(menu_id),
            "productSetIds": ps_ids,
            "rmtCookieAllowed": False,
            "sort": None,
            "start": start,
        }
        r_plp = request_with_backoff(session, "POST", plp_url, json=payload, headers=req_headers, timeout=20)
        if r_plp is None:
            break
        entities = (r_plp.json() or {}).get("entities") or []
        if not entities:
            break
        all_entities.extend(entities)
        start += len(entities)

    return all_entities

@app.post("/api/search")
def search_catalog(req: QueryRequest):
    cookie = req.cookie or DEFAULT_COOKIE
    if not cookie:
        raise HTTPException(status_code=400, detail="Missing Esselunga session cookie.")

    session = requests.Session()
    headers = make_headers(cookie)

    # 1. Resolve productSetIds and deduplicate shelves already covered by another menu item
    seen_ps_ids: set[int] = set()
    work_batches: list[tuple[str, list[int]]] = []
    errors = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(resolve_menu_product_sets, session, headers, mid) for mid in CATEGORY_MENU_IDS]
        for future in as_completed(futures):
            try:
                mid, ps_ids = future.result()
                unique_ids = [pid for pid in ps_ids if pid not in seen_ps_ids]
                if unique_ids:
                    seen_ps_ids.update(unique_ids)
                    work_batches.append((mid, unique_ids))
            except Exception as e:
                if len(errors) < 3:
                    errors.append(str(e))

    # 2. Paginate through every unique productSet until exhausted
    matches = {}
    unique_products_seen: set[str] = set()

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            pool.submit(fetch_productset_batch, session, headers, mid, ps_ids): mid
            for mid, ps_ids in work_batches
        }
        for future in as_completed(futures):
            mid = futures[future]
            try:
                entities = future.result()
            except Exception as e:
                if len(errors) < 3:
                    errors.append(f"{mid}: {str(e)}")
                continue

            for item in entities:
                code = str(item.get("code") or item.get("id"))
                unique_products_seen.add(code)

                base_price = item.get("price")
                disc_price = item.get("discountedPrice")
                active_price = disc_price if disc_price is not None else base_price
                if active_price is None:
                    continue

                is_discounted = (
                    disc_price is not None
                    and base_price is not None
                    and float(disc_price) < float(base_price)
                )
                if req.only_discounts and not is_discounted:
                    continue

                if round(float(active_price), 2) == round(req.target_price, 2):
                    brand = (item.get("brand") or "").strip()
                    name = (item.get("description") or "").strip()
                    if brand and name.lower().startswith(brand.lower()):
                        brand = ""
                    promo_texts = [
                        v.get("text", "").strip()
                        for v in (item.get("values") or [])
                        if v.get("text")
                    ]
                    matches[code] = {
                        "code": code,
                        "brand": brand,
                        "name": name,
                        "unit_price": (item.get("label") or "").strip(),
                        "price": float(active_price),
                        "original_price": float(base_price) if base_price else None,
                        "discounted": is_discounted,
                        "promo": " • ".join(promo_texts),
                    }

    return {
        "count": len(matches),
        "total_scanned": len(unique_products_seen),
        "errors": errors,
        "items": list(matches.values()),
    }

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
    label { display: block; font-size: 13px; font-weight: 600; margin: 10px 0 4px; }
    input, textarea, button { width: 100%; box-sizing: border-box; padding: 10px; border-radius: 8px; border: 1px solid #ccc; font-size: 15px; }
    button { background: #d6001c; color: #fff; border: none; font-weight: 700; margin-top: 14px; cursor: pointer; }
    button:disabled { opacity: 0.6; }
    .item { border-bottom: 1px solid #eee; padding: 10px 0; }
    .badge { background: #ffe5e8; color: #b00017; padding: 2px 6px; border-radius: 4px; font-size: 12px; font-weight: 600; }
    .meta { font-size: 12px; color: #666; margin-top: 4px; }
  </style>
</head>
<body>
  <div class="card">
    <h2 style="margin-top:0">Esselunga Price Finder</h2>
    <label>Target Price (€)</label>
    <input id="price" type="number" step="0.01" value="1.05" />

    <label><input id="discounts" type="checkbox" style="width:auto" /> Only discounted items</label>

    <details style="margin-top:10px" open>
      <summary style="font-size:13px;font-weight:600;cursor:pointer">Session Cookie</summary>
      <label>Cookie Header</label>
      <textarea id="cookie" rows="3" placeholder="Paste Esselunga Cookie header..."></textarea>
    </details>

    <button id="btn" onclick="runQuery()">Search Current Catalog</button>
  </div>
  <div id="results"></div>

  <script>
    document.getElementById('cookie').value = localStorage.getItem('ess_cookie') || '';

    async function runQuery() {
      const btn = document.getElementById('btn');
      const resDiv = document.getElementById('results');
      const cookie = document.getElementById('cookie').value;
      localStorage.setItem('ess_cookie', cookie);

      btn.disabled = true;
      btn.textContent = 'Scanning full catalog (~30-45s)...';
      resDiv.innerHTML = '';

      try {
        const res = await fetch('/api/search', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            target_price: parseFloat(document.getElementById('price').value),
            only_discounts: document.getElementById('discounts').checked,
            cookie: cookie
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Request failed');

        const errHtml = (data.errors && data.errors.length)
          ? `<div class="meta" style="color:#b00017">Errors: ${data.errors.join(' | ')}</div>` : '';

        resDiv.innerHTML = `<div class="card">
          <strong>${data.count} items found</strong>
          <div class="meta">Scanned ${data.total_scanned} unique products across catalog</div>
          ${errHtml}` +
          data.items.map(i => `
            <div class="item">
              <div>${i.brand ? `<strong>${i.brand}</strong> ` : ''}${i.name}</div>
              <div>€${i.price.toFixed(2)} <span class="meta">${i.unit_price}</span> ${i.discounted ? `<span class="badge">Was €${i.original_price.toFixed(2)}</span>` : ''}</div>
              ${i.promo ? `<div class="meta">${i.promo}</div>` : ''}
            </div>`).join('') + `</div>`;
      } catch (e) {
        resDiv.innerHTML = `<div class="card" style="color:#b00017">${e.message}</div>`;
      } finally {
        btn.disabled = false;
        btn.textContent = 'Search Current Catalog';
      }
    }
  </script>
</body>
</html>"""