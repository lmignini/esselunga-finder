import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI()

# Default credentials (can be overridden from the mobile UI)
DEFAULT_COOKIE = os.environ.get("ESSELUNGA_COOKIE", "")
DEFAULT_CSRF = os.environ.get("ESSELUNGA_CSRF", "")

# Add your frequently used leaf category menu_ids here (from DevTools Network tab)
CATEGORY_MENU_IDS = [
    "600000001047181",  # Example category ID
]

class QueryRequest(BaseModel):
    target_price: float
    only_discounts: bool = False
    cookie: Optional[str] = None
    csrf_token: Optional[str] = None
    store_endpoint: Optional[str] = None
    store_payload: Optional[dict] = None

def make_headers(cookie: str, csrf: str) -> dict:
    return {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://spesaonline.esselunga.it",
        "Referer": "https://spesaonline.esselunga.it/",
        "Cookie": cookie.strip(),
        "X-CSRF-TOKEN": csrf.strip(),
    }

def fetch_category(session: requests.Session, headers: dict, menu_id: str) -> list[dict]:
    menu_url = f"https://spesaonline.esselunga.it/commerce/resources/menu/{menu_id}"
    r_menu = session.get(menu_url, headers=headers, timeout=15)
    if r_menu.status_code in (401, 403):
        raise PermissionError("Cookie expired or invalid CSRF token.")
    r_menu.raise_for_status()

    product_set_ids = r_menu.json().get("productSetIds", [])
    if not product_set_ids:
        return []

    plp_url = "https://spesaonline.esselunga.it/commerce/resources/displayable/productset"
    r_plp = session.post(
        plp_url,
        json={"productSetIds": product_set_ids, "start": 0, "length": 250},
        headers=headers,
        timeout=20,
    )
    r_plp.raise_for_status()
    return r_plp.json().get("displayables", [])

@app.post("/api/search")
def search_catalog(req: QueryRequest):
    cookie = req.cookie or DEFAULT_COOKIE
    csrf = req.csrf_token or DEFAULT_CSRF
    if not cookie:
        raise HTTPException(status_code=400, detail="Missing Esselunga session cookie.")

    session = requests.Session()
    headers = make_headers(cookie, csrf)

    # Optional: switch active shop before querying products
    if req.store_endpoint and req.store_payload:
        r_store = session.post(
            req.store_endpoint, json=req.store_payload, headers=headers, timeout=15
        )
        r_store.raise_for_status()

    matches = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(fetch_category, session, headers, mid): mid
            for mid in CATEGORY_MENU_IDS
        }
        for future in as_completed(futures):
            try:
                items = future.result()
            except PermissionError as e:
                raise HTTPException(status_code=401, detail=str(e))
            except Exception:
                continue

            for item in items:
                base_price = item.get("price")
                disc_price = item.get("discountedPrice")
                active_price = disc_price if disc_price is not None else base_price
                if active_price is None:
                    continue

                is_discounted = disc_price is not None and base_price is not None and disc_price < base_price
                if req.only_discounts and not is_discounted:
                    continue

                if round(float(active_price), 2) == round(req.target_price, 2):
                    code = str(item.get("code") or item.get("id"))
                    matches[code] = {
                        "code": code,
                        "brand": item.get("brand", ""),
                        "name": item.get("description", ""),
                        "price": float(active_price),
                        "original_price": float(base_price) if base_price else None,
                        "discounted": is_discounted,
                        "promo": item.get("promoLabel", ""),
                    }

    return {"count": len(matches), "items": list(matches.values())}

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
    input, textarea, select, button { width: 100%; box-sizing: border-box; padding: 10px; border-radius: 8px; border: 1px solid #ccc; font-size: 15px; }
    button { background: #d6001c; color: #fff; border: none; font-weight: 700; margin-top: 14px; cursor: pointer; }
    button:disabled { opacity: 0.6; }
    .item { border-bottom: 1px solid #eee; padding: 10px 0; }
    .badge { background: #ffe5e8; color: #b00017; padding: 2px 6px; border-radius: 4px; font-size: 12px; font-weight: 600; }
  </style>
</head>
<body>
  <div class="card">
    <h2 style="margin-top:0">Esselunga Price Finder</h2>
    <label>Target Price (€)</label>
    <input id="price" type="number" step="0.01" value="1.99" />

    <label><input id="discounts" type="checkbox" style="width:auto" /> Only discounted items</label>

    <label>Shop Preset</label>
    <select id="shop">
      <option value="">Use shop currently active in Cookie</option>
      <!-- Add your captured shop JSON payloads here -->
    </select>

    <details style="margin-top:10px">
      <summary style="font-size:13px;font-weight:600;cursor:pointer">Session Cookie & CSRF Token</summary>
      <label>Cookie Header</label>
      <textarea id="cookie" rows="3" placeholder="Paste Esselunga Cookie header..."></textarea>
      <label>X-CSRF-TOKEN</label>
      <input id="csrf" type="text" placeholder="Paste X-CSRF-TOKEN..." />
    </details>

    <button id="btn" onclick="runQuery()">Search Current Catalog</button>
  </div>
  <div id="results"></div>

  <script>
    document.getElementById('cookie').value = localStorage.getItem('ess_cookie') || '';
    document.getElementById('csrf').value = localStorage.getItem('ess_csrf') || '';

    async function runQuery() {
      const btn = document.getElementById('btn');
      const resDiv = document.getElementById('results');
      const cookie = document.getElementById('cookie').value;
      const csrf = document.getElementById('csrf').value;
      localStorage.setItem('ess_cookie', cookie);
      localStorage.setItem('ess_csrf', csrf);

      btn.disabled = true;
      btn.textContent = 'Querying Esselunga...';
      resDiv.innerHTML = '';

      try {
        const res = await fetch('/api/search', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            target_price: parseFloat(document.getElementById('price').value),
            only_discounts: document.getElementById('discounts').checked,
            cookie: cookie,
            csrf_token: csrf
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Request failed');

        resDiv.innerHTML = `<div class="card"><strong>${data.count} items found</strong>` +
          data.items.map(i => `
            <div class="item">
              <div><strong>${i.brand}</strong> ${i.name}</div>
              <div>€${i.price.toFixed(2)} ${i.discounted ? `<span class="badge">Was €${i.original_price.toFixed(2)} ${i.promo}</span>` : ''}</div>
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