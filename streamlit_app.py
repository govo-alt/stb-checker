import asyncio
import html
import re
import shutil
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
import streamlit as st
from playwright.async_api import async_playwright

st.set_page_config(
    page_title="Steuerberater-Checker",
    page_icon="🏛️",
    layout="centered",
)

COMPANY_KEYWORDS = [
    "&", "gbr", "egbr", "gmbh", "partg", "partner", "mbb",
    "steuerberat", "gesellschaft", "kanzlei", "ug", " kg", " ag", "ohg", "treuhand"
]


def clean_breaks(text: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.IGNORECASE)
    return re.sub(r"\n{2,}", "\n", s).strip()


def normalize(text: str) -> str:
    return unicodedata.normalize("NFC", clean_breaks(text)).lower()


def split_name(full_name: str) -> tuple[str, str]:
    raw = (full_name or "").strip()
    if not raw:
        return "", ""
    if any(kw in raw.lower() for kw in COMPANY_KEYWORDS):
        return "", raw
    clean = re.sub(
        r"\b(dr|prof|dipl\.-?[a-zäöüß]+|ll\.m|m\.sc|b\.a)\.\s*",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    if "," in clean:
        nach, vor = [p.strip() for p in clean.split(",", 1)]
        return vor, nach
    parts = clean.split()
    if len(parts) <= 1:
        return "", clean
    return " ".join(parts[:-1]), parts[-1]


async def launch_browser(p):
    args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
    sys_chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if sys_chromium:
        try:
            return await p.chromium.launch(headless=True, executable_path=sys_chromium, args=args)
        except Exception:
            pass
    try:
        return await p.chromium.launch(headless=True, args=args)
    except Exception:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
        return await p.chromium.launch(headless=True, args=args)


async def find_input(page, labels: list[str], selectors: list[str]):
    for lbl in labels:
        loc = page.get_by_label(lbl, exact=False)
        for i in range(await loc.count()):
            el = loc.nth(i)
            if await el.is_visible():
                return el
    for sel in selectors:
        loc = page.locator(sel)
        for i in range(await loc.count()):
            el = loc.nth(i)
            if await el.is_visible():
                return el
    return None


def format_card(item: dict) -> dict:
    fields = item.get("fields", [])
    vorname_val, nachname_val, kammer_val = "", "", ""
    details = []

    for f in fields:
        lbl = clean_breaks(f.get("label") or "")
        val = clean_breaks(f.get("value") or "")
        if not val:
            continue
        low = lbl.lower()
        if "vorname" in low and not vorname_val:
            vorname_val = val
        elif ("nachname" in low or "gesellschaft" in low or low == "name") and not nachname_val:
            nachname_val = val
        else:
            if not kammer_val and ("kammer" in low or "steuerberaterkammer" in val.lower()):
                kammer_val = val
            details.append({"label": lbl, "value": val})

    if vorname_val or nachname_val:
        title = f"{vorname_val} {nachname_val}".strip()
    elif details:
        if (
            len(details) >= 2
            and not details[0]["label"]
            and not details[1]["label"]
            and len(details[0]["value"].split()) == 1
            and len(details[1]["value"].split()) == 1
            and not any(ch.isdigit() for ch in details[0]["value"] + details[1]["value"])
        ):
            title = f"{details[0]['value']} {details[1]['value']}"
            details = details[2:]
        else:
            lines = details[0]["value"].split("\n")
            title = lines[0].strip()
            rest = "\n".join(lines[1:]).strip()
            if rest:
                details[0]["value"] = rest
            else:
                details = details[1:]
    else:
        title = "Gefundener Eintrag"

    return {"title": title, "kammer": kammer_val, "details": details, "url": item.get("url", "")}


JS_EXTRACT = """() => {
  const clean = (s) => (s || '')
    .replace(/<br\\s*\\/?>/gi, '\\n')
    .replace(/[ \\t]+/g, ' ')
    .replace(/\\n{2,}/g, '\\n')
    .trim();
  const vis = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && el.offsetWidth > 0;
  };
  const items = [];
  const tables = Array.from(document.querySelectorAll('table')).filter(vis);
  for (const t of tables) {
    const headers = Array.from(t.querySelectorAll('thead th, tr:first-child th')).map(h => clean(h.innerText));
    const rows = Array.from(t.querySelectorAll('tbody tr, tr')).filter(r => r.querySelectorAll('td').length > 0 && vis(r));
    for (const tr of rows) {
      const cells = Array.from(tr.querySelectorAll('td')).map(td => clean(td.innerText));
      const a = tr.querySelector('a[href*="details"]') || tr.querySelector('a[href]');
      const fields = [];
      cells.forEach((v, i) => {
        if (!v || /^(details|mehr|anzeigen|öffnen)$/i.test(v)) return;
        fields.push({ label: headers[i] || '', value: v });
      });
      if (fields.length) items.push({ fields, url: a ? a.href : '', raw: clean(tr.innerText) });
    }
  }
  if (items.length) return { items, bodyText: clean(document.body.innerText) };

  const detailLinks = Array.from(document.querySelectorAll('a[href*="details"]')).filter(vis);
  if (detailLinks.length) {
    const seen = new Set();
    for (const link of detailLinks) {
      let box = link.parentElement;
      while (box && box !== document.body) {
        if (box.querySelectorAll('a[href*="details"]').length > 1) break;
        if (['LI', 'ARTICLE', 'TR'].includes(box.tagName) || /result|item|card|entry|row|treffer/i.test(box.className)) break;
        if (!box.parentElement || box.parentElement.querySelectorAll('a[href*="details"]').length > 1) break;
        box = box.parentElement;
      }
      if (box && !seen.has(box)) {
        seen.add(box);
        const lines = clean(box.innerText).split('\\n').map(l => l.trim()).filter(l => l && !/^(details|mehr|anzeigen|öffnen)$/i.test(l));
        if (lines.length) {
          items.push({ fields: lines.map(v => ({ label: '', value: v })), url: link.href, raw: lines.join(' | ') });
        }
      }
    }
    if (items.length) return { items, bodyText: clean(document.body.innerText) };
  }

  const cards = Array.from(document.querySelectorAll('[class*="result"], [class*="treffer"], [class*="entry"]'))
    .filter(el => vis(el) && clean(el.innerText).length > 15 && !el.querySelector('form'));
  for (const el of cards) {
    const lines = clean(el.innerText).split('\\n').map(l => l.trim()).filter(Boolean);
    const a = el.querySelector('a[href]');
    items.push({ fields: lines.map(v => ({ label: '', value: v })), url: a ? a.href : '', raw: lines.join(' | ') });
  }
  return { items, bodyText: clean(document.body.innerText) };
}"""


async def check_steuerberater(full_name: str = "", plz: str = "", ort: str = "") -> dict:
    vorname, nachname = split_name(full_name)
    plz = (plz or "").strip()
    ort = (ort or "").strip()

    async with async_playwright() as p:
        browser = await launch_browser(p)
        try:
            page = await browser.new_page()
            await page.goto("https://steuerberaterverzeichnis.berufs-org.de/", wait_until="networkidle", timeout=25000)

            name_el = await find_input(page, ["Nachname", "Name"], ['input[name*="name" i]', 'input[id*="name" i]'])
            if nachname and name_el:
                await name_el.fill(nachname)

            plz_el = await find_input(page, ["PLZ", "Postleitzahl"], ['input[name*="plz" i]', 'input[id*="plz" i]', 'input[placeholder*="PLZ" i]'])
            ort_el = await find_input(page, ["Ort", "Stadt"], ['input[name*="ort" i]', 'input[id*="ort" i]', 'input[placeholder*="Ort" i]'])

            same_field = False
            if plz_el and ort_el:
                h1, h2 = await plz_el.element_handle(), await ort_el.element_handle()
                if h1 and h2:
                    same_field = await page.evaluate("([a, b]) => a === b", [h1, h2])

            if same_field:
                combined = f"{plz} {ort}".strip()
                if combined:
                    await plz_el.fill(combined)
            else:
                if plz and plz_el:
                    await plz_el.fill(plz)
                elif plz and ort_el and not ort:
                    await ort_el.fill(plz)
                if ort and ort_el:
                    await ort_el.fill(ort)

            before_text = await page.inner_text("body")

            submitted = False
            for selector in ['input[type="submit"]', 'button[type="submit"]', 'button:has-text("Suche")']:
                btn = page.locator(selector).first
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click()
                    submitted = True
                    break
            if not submitted:
                await page.keyboard.press("Enter")

            for _ in range(18):
                await page.wait_for_timeout(400)
                if await page.inner_text("body") != before_text:
                    await page.wait_for_timeout(500)
                    break

            extracted = await page.evaluate(JS_EXTRACT)
        finally:
            await browser.close()

    body_norm = normalize(extracted["bodyText"])
    raw_items = extracted["items"]

    if "zu viele" in body_norm or "einschränken" in body_norm or "präzisieren" in body_norm:
        return {
            "status": "too_many",
            "message": "Zu viele Treffer – bitte grenze die Suche weiter ein (z. B. PLZ oder Name ergänzen).",
            "results": [],
        }

    if any(m in body_norm for m in ["keine einträge", "keine ergebnisse", "keine treffer", "0 treffer", "kein eintrag"]):
        return {"status": "not_found", "message": "Kein Eintrag im amtlichen Verzeichnis gefunden.", "results": []}

    total_before = len(raw_items)
    if vorname and raw_items:
        vor_parts = [normalize(p) for p in vorname.split() if p.strip()]
        raw_items = [it for it in raw_items if all(vp in normalize(it["raw"]) for vp in vor_parts)]

    cards = [format_card(it) for it in raw_items]

    if not cards and total_before == 0 and nachname and normalize(nachname) in body_norm:
        if not vorname or normalize(vorname) in body_norm:
            lines = [
                clean_breaks(ln) for ln in extracted["bodyText"].splitlines()
                if ln.strip() and (normalize(nachname) in normalize(ln) or (vorname and normalize(vorname) in normalize(ln)))
            ]
            if lines:
                cards = [{"title": full_name, "kammer": "", "details": [{"label": "Eintrag", "value": "\n".join(lines[:6])}], "url": ""}]

    if not cards:
        hint = ""
        if vorname and total_before > 0:
            hint = f" (Es gibt {total_before} andere Einträge mit Nachnamen „{nachname}“, aber keinen mit Vornamen „{vorname}“.)"
        return {"status": "not_found", "message": f"Kein passender Eintrag im amtlichen Verzeichnis gefunden.{hint}", "results": []}

    wort = "Eintrag" if len(cards) == 1 else "Einträge"
    return {"status": "found", "message": f"{len(cards)} {wort} im amtlichen Steuerberaterverzeichnis gefunden.", "results": cards}


@st.cache_resource
def get_executor():
    return ThreadPoolExecutor(max_workers=1)


@st.cache_data(ttl=1800, show_spinner=False)
def run_cached_search(name: str, plz: str, ort: str) -> dict:
    future = get_executor().submit(lambda: asyncio.run(check_steuerberater(name, plz, ort)))
    return future.result(timeout=45)


def esc(val: str) -> str:
    return html.escape(val or "").replace("\n", "<br>")


# Optionaler Passwortschutz (falls später in Streamlit unter "Secrets" APP_PASSWORD hinterlegt wird)
try:
    required_pw = st.secrets.get("APP_PASSWORD", "")
except Exception:
    required_pw = ""

if required_pw:
    pw = st.text_input("Passwort eingeben", type="password")
    if pw != required_pw:
        st.info("Bitte gib das Passwort ein, um den Steuerberater-Checker zu nutzen.")
        st.stop()

st.markdown("""
<style>
  .stb-badge {
    display: inline-block; background: #dbeafe; color: #1e40af;
    font-size: 12px; font-weight: 700; padding: 4px 10px;
    border-radius: 999px; margin-bottom: 6px;
  }
  .stb-card {
    background: #ffffff; color: #0f172a; border: 1px solid #e2e8f0;
    border-radius: 14px; padding: 18px 20px; margin-bottom: 14px;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
  }
  .stb-top {
    display: flex; justify-content: space-between; align-items: flex-start;
    gap: 10px; flex-wrap: wrap; margin-bottom: 10px;
  }
  .stb-title { font-size: 18px; font-weight: 700; color: #0f172a; margin: 0; }
  .stb-ok {
    background: #ecfdf5; color: #065f46; border: 1px solid #a7f3d0;
    font-size: 12px; font-weight: 700; padding: 3px 10px; border-radius: 999px;
  }
  .stb-detail { font-size: 14px; color: #334155; line-height: 1.5; margin-bottom: 4px; }
  .stb-lbl { font-weight: 600; color: #64748b; margin-right: 6px; }
  .stb-foot {
    margin-top: 12px; padding-top: 10px; border-top: 1px solid #f1f5f9;
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 8px;
  }
  .stb-kammer {
    font-size: 12.5px; font-weight: 600; color: #475569;
    background: #f1f5f9; padding: 4px 10px; border-radius: 6px;
  }
  .stb-link { font-size: 13.5px; font-weight: 600; color: #1d4ed8 !important; text-decoration: none; }
  .stb-link:hover { text-decoration: underline; }
</style>
<span class="stb-badge">Bundessteuerberaterkammer · Live-Abfrage</span>
""", unsafe_allow_html=True)

st.title("Steuerberater-Checker")
st.caption("Bundesweite Prüfung über alle 21 Steuerberaterkammern nach Name/Kanzlei, PLZ oder Ort.")

with st.form("search_form"):
    col1, col2, col3 = st.columns([2.2, 1, 1.4])
    with col1:
        name_input = st.text_input("Name oder Kanzlei", placeholder="z. B. Max Mustermann")
    with col2:
        plz_input = st.text_input("PLZ", placeholder="z. B. 10789")
    with col3:
        ort_input = st.text_input("Ort", placeholder="z. B. Berlin")

    submitted = st.form_submit_button("Jetzt prüfen", type="primary", use_container_width=True)

if submitted:
    n, p, o = name_input.strip(), plz_input.strip(), ort_input.strip()
    if not n and not p and not o:
        st.warning("Bitte gib mindestens einen Namen, eine PLZ oder einen Ort ein.")
    else:
        with st.spinner("Durchsuche live das amtliche Steuerberaterverzeichnis..."):
            try:
                data = run_cached_search(n, p, o)
            except Exception as err:
                data = {"status": "not_found", "message": f"Technischer Fehler bei der Abfrage: {err}", "results": []}

        status = data.get("status")
        if status == "found":
            st.success(data.get("message", ""))
        elif status == "too_many":
            st.warning(data.get("message", ""))
        else:
            st.error(data.get("message", ""))

        for card in data.get("results", []):
            rows_html = "".join(
                f'<div class="stb-detail">'
                f'{f"<span class=stb-lbl>{esc(d.get(chr(108)+chr(97)+chr(98)+chr(101)+chr(108)))}:</span>" if d.get("label") else ""}'
                f'{esc(d.get("value", ""))}</div>'
                for d in card.get("details", [])
            )
            kammer_html = f'<span class="stb-kammer">🏛️ {esc(card["kammer"])}</span>' if card.get("kammer") else "<span></span>"
            url_target = card.get("url") or "https://steuerberaterverzeichnis.berufs-org.de/"
            link_html = f'<a class="stb-link" href="{esc(url_target)}" target="_blank" rel="noopener">Amtlichen Eintrag öffnen ↗</a>'

            st.markdown(
                f"""
                <div class="stb-card">
                  <div class="stb-top">
                    <div class="stb-title">{esc(card.get("title", "Eintrag"))}</div>
                    <span class="stb-ok">✓ Amtlich zugelassen</span>
                  </div>
                  {rows_html}
                  <div class="stb-foot">{kammer_html}{link_html}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
