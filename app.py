import csv
import os
import re
from datetime import datetime
from urllib.parse import quote

from ddgs import DDGS
from flask import Flask, jsonify, render_template_string, request, send_from_directory
from playwright.sync_api import sync_playwright

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

LINKEDIN_URL_RE = re.compile(r"linkedin\.com/in/([A-Za-z0-9][A-Za-z0-9_.-]*)")
RESERVED_SLUGS = {"en", "in", "es", "de", "fr", "company", "public-profile"}
TITLE_COMPANY_RE = re.compile(r"^(.+?)\s+(?:at|@|•|·)\s+(.+)$")

DDG_SEARCH_URL = "https://duckduckgo.com/?q={query}&kl=wt-wt"
MAX_PAGES = 50


def slug_to_name(slug):
    return re.sub(r"[_-]+", " ", slug).strip()


def split_headline(headline):
    if not headline:
        return None, None
    headline = headline.strip()
    m = TITLE_COMPANY_RE.search(headline)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    if " - " in headline:
        position, company = headline.split(" - ", 1)
        return position.strip(), company.strip()
    return headline, None


def parse_search_title(title):
    text = re.sub(r"\s*\|\s*LinkedIn.*$", "", title or "").strip()
    if not text:
        return None, None, None
    if " - " in text:
        name, rest = text.split(" - ", 1)
        position, company = split_headline(rest)
        return name.strip(), position, company
    return text, None, None


def parse_snippet(snippet):
    m = re.search(
        r"[A-Z][A-Za-z0-9 '.-]+?\s+(?:is|are)\s+(?:a|an|the)?\s*"
        r"(.+?)\s+(?:at|@)\s+([A-Z][^.!?]*)\.?",
        snippet or "",
    )
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return None, None


def add_profile(profiles, seen, url, title, snippet):
    href = (url or "").split("?")[0].split("#")[0]
    m = LINKEDIN_URL_RE.search(href)
    if not m:
        return
    slug = m.group(1)
    if slug.lower() in RESERVED_SLUGS or slug in seen:
        return
    seen.add(slug)
    name, position, company = parse_search_title(title)
    if not position and not company:
        position, company = parse_snippet(snippet)
    profiles.append(
        {
            "slug": slug,
            "url": href,
            "name": name or slug_to_name(slug),
            "position": position,
            "company": company,
        }
    )


def search_with_browser(keywords, max_results):
    query = f"{keywords} site:linkedin.com/in/"
    profiles = []
    seen = set()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=False,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            page = browser.new_page(
                locale="en-US",
                viewport={"width": 1366, "height": 900},
            )
            page.goto(DDG_SEARCH_URL.format(query=quote(query)), timeout=60000)

            page.locator("a[data-testid='result-title-a']").first.wait_for(
                timeout=30000
            )
            for _ in range(MAX_PAGES):
                result = page.locator("a[data-testid='result-title-a']")
                count = result.count()
                for i in range(count):
                    if len(profiles) >= max_results:
                        break
                    try:
                        title = result.nth(i).inner_text()
                        url = result.nth(i).get_attribute("href")
                        block = result.nth(i).locator(
                            "xpath=ancestor::*[contains(@data-testid,'result')]"
                        )
                        snippet = block.inner_text() if block.count() else ""
                    except Exception:
                        continue
                    add_profile(profiles, seen, url, title, snippet)
                if len(profiles) >= max_results:
                    break

                more = page.locator(
                    "#more-results, button:has-text('More Results'), "
                    "a:has-text('More results'), .result-link[href='#']"
                )
                if more.count() == 0 or not more.first.is_visible():
                    break
                more.first.click()
                try:
                    page.wait_for_function(
                        "prev => document.querySelectorAll('a[data-testid=\"result-title-a\"]').length > prev",
                        arg=count,
                        timeout=30000,
                    )
                except Exception:
                    break
            browser.close()
    except Exception as exc:
        return profiles, f"Ошибка браузера: {exc}"
    return profiles, None


def search_with_ddgs(keywords, max_results):
    query = f"{keywords} site:linkedin.com/in/"
    profiles = []
    seen = set()
    try:
        with DDGS() as ddgs:
            items = ddgs.text(query, region="wt-wt", safesearch="moderate", max_results=max_results)
    except Exception as exc:
        return profiles, f"Ошибка поиска: {exc}"
    for item in items or []:
        add_profile(profiles, seen, item.get("href"), item.get("title"), item.get("body"))
    return profiles, None


def search_duckduckgo(keywords, max_results):
    profiles, error = search_with_browser(keywords, max_results)
    if not profiles and error:
        fallback, fallback_error = search_with_ddgs(keywords, max_results)
        if fallback:
            profiles, error = fallback, None
        else:
            error = f"{error} (fallback: {fallback_error or 'ничего не найдено'})"
    return profiles, error


def save_csv(profiles, keywords):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"linkedin_{ts}.csv"
    path = os.path.join(DATA_DIR, filename)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["имя", "ссылка на профиль", "должность", "компания"],
        )
        writer.writeheader()
        for p in profiles:
            writer.writerow(
                {
                    "имя": p["name"] or "",
                    "ссылка на профиль": p["url"],
                    "должность": p["position"] or "",
                    "компания": p["company"] or "",
                }
            )
    return filename


def perform_search(keywords, max_results):
    profiles, error = search_duckduckgo(keywords, max_results)
    filename = None
    if profiles and not error:
        filename = save_csv(profiles, keywords)
    return profiles, filename, error


TEMPLATE = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>LinkedIn-парсер через DuckDuckGo</title>
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <style>
    #loader {
      position: fixed;
      inset: 0;
      z-index: 1050;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-direction: column;
    }
    #loader .backdrop {
      position: absolute;
      inset: 0;
      background: rgba(15, 23, 42, 0.55);
      backdrop-filter: blur(4px);
    }
    #loader .box {
      position: relative;
      background: #fff;
      border-radius: 16px;
      padding: 32px 44px;
      text-align: center;
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.35);
    }
    .spinner {
      width: 60px;
      height: 60px;
      margin: 0 auto 18px;
      border: 6px solid #e9ecef;
      border-top-color: #0d6efd;
      border-radius: 50%;
      animation: spin 0.8s linear infinite;
    }
    .loader-title {
      font-size: 1.15rem;
      font-weight: 600;
      color: #0f172a;
    }
    .loader-sub {
      margin-top: 6px;
      font-size: 0.9rem;
      color: #64748b;
    }
    .dots::after {
      content: '';
      animation: dots 1.4s steps(4, end) infinite;
    }
    @keyframes spin { to { transform: rotate(360deg); } }
    @keyframes dots {
      0%   { content: ''; }
      25%  { content: '.'; }
      50%  { content: '..'; }
      75%  { content: '...'; }
      100% { content: ''; }
    }
  </style>
</head>
<body class="bg-light">
<div class="container py-4" id="content">
  <h1 class="mb-3">Поиск профилей LinkedIn</h1>
  <form method="post" class="row g-2 mb-3" id="search-form">
    <div class="col-md-7">
      <input type="text" name="keywords" id="keywords" class="form-control" placeholder="Ключевые слова, например: software engineer python"
             value="{{ keywords }}" required>
    </div>
    <div class="col-md-2">
      <input type="number" name="max_results" id="max_results" class="form-control" min="20" step="20" value="{{ max_results }}"
             title="Максимум результатов, будет листать страницы">
    </div>
    <div class="col-md-3 d-grid">
      <button type="submit" class="btn btn-primary">Найти профили</button>
    </div>
  </form>
  <div id="results">
    {% if error %}<div class="alert alert-danger">{{ error }}</div>{% endif %}
    {% if filename %}
      <div class="alert alert-success">
        Найдено профилей: <b>{{ profiles|length }}</b>.
        <a class="btn btn-sm btn-success ms-2" href="/download/{{ filename }}">Скачать CSV</a>
      </div>
    {% endif %}
    {% if profiles %}
    <div class="table-responsive">
      <table class="table table-striped align-middle">
        <thead class="table-dark">
          <tr><th>#</th><th>Имя</th><th>Профиль</th><th>Должность</th><th>Компания</th></tr>
        </thead>
        <tbody>
          {% for p in profiles %}
          <tr>
            <td>{{ loop.index }}</td>
            <td>{{ p.name }}</td>
            <td><a href="{{ p.url }}" target="_blank" rel="noopener">{{ p.url }}</a></td>
            <td>{{ p.position or "—" }}</td>
            <td>{{ p.company or "—" }}</td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
    {% endif %}
  </div>
</div>

<div id="loader" class="d-none" aria-hidden="true">
  <div class="backdrop"></div>
  <div class="box">
    <div class="spinner"></div>
    <div class="loader-title">Ищем профили в DuckDuckGo<span class="dots"></span></div>
    <div class="loader-sub">Перебираем страницы результатов. Обычно это занимает до минуты.</div>
  </div>
</div>

<script>
  const form = document.getElementById('search-form');
  const loader = document.getElementById('loader');
  const results = document.getElementById('results');
  const content = document.getElementById('content');

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, m => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[m]));
  }

  function renderResults(data) {
    if (data.error) {
      results.innerHTML = '<div class="alert alert-danger">' + esc(data.error) + '</div>';
      return;
    }
    const ps = data.profiles || [];
    if (!ps.length) {
      results.innerHTML = '<div class="alert alert-warning">Ничего не найдено. Попробуйте другие ключевые слова.</div>';
      return;
    }
    const rows = ps.map((p, i) =>
      '<tr>' +
      '<td>' + (i + 1) + '</td>' +
      '<td>' + esc(p.name) + '</td>' +
      '<td><a href="' + esc(p.url) + '" target="_blank" rel="noopener">' + esc(p.url) + '</a></td>' +
      '<td>' + (esc(p.position) || '—') + '</td>' +
      '<td>' + (esc(p.company) || '—') + '</td>' +
      '</tr>'
    ).join('');
    results.innerHTML =
      '<div class="alert alert-success">' +
      'Найдено профилей: <b>' + ps.length + '</b>. ' +
      '<a class="btn btn-sm btn-success ms-2" href="/download/' + esc(data.filename) + '">Скачать CSV</a>' +
      '</div>' +
      '<div class="table-responsive">' +
      '<table class="table table-striped align-middle">' +
      '<thead class="table-dark"><tr><th>#</th><th>Имя</th><th>Профиль</th><th>Должность</th><th>Компания</th></tr></thead>' +
      '<tbody>' + rows + '</tbody></table></div>';
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    loader.classList.remove('d-none');
    loader.setAttribute('aria-hidden', 'false');
    content.classList.add('d-none');
    try {
      const res = await fetch('/search', {
        method: 'POST',
        body: new FormData(form),
      });
      const data = await res.json();
      renderResults(data);
    } catch (err) {
      results.innerHTML = '<div class="alert alert-danger">Ошибка запроса: ' + esc(err.message) + '</div>';
    } finally {
      loader.classList.add('d-none');
      loader.setAttribute('aria-hidden', 'true');
      content.classList.remove('d-none');
    }
  });
</script>
</body>
</html>"""


@app.route("/", methods=["GET", "POST"])
def index():
    profiles = []
    filename = None
    error = None
    keywords = ""
    max_results = 100
    if request.method == "POST":
        keywords = (request.form.get("keywords") or "").strip()
        try:
            max_results = max(20, min(int(request.form.get("max_results") or 100), 1000))
        except ValueError:
            max_results = 100
        if not keywords:
            error = "Введите ключевые слова"
        else:
            profiles, filename, error = perform_search(keywords, max_results)
    return render_template_string(
        TEMPLATE,
        profiles=profiles,
        filename=filename,
        keywords=keywords,
        max_results=max_results,
        error=error,
    )


@app.route("/search", methods=["POST"])
def search():
    keywords = (request.form.get("keywords") or "").strip()
    try:
        max_results = max(20, min(int(request.form.get("max_results") or 100), 1000))
    except ValueError:
        max_results = 100
    if not keywords:
        return jsonify({"profiles": [], "filename": None, "error": "Введите ключевые слова"})
    profiles, filename, error = perform_search(keywords, max_results)
    return jsonify({"profiles": profiles, "filename": filename, "error": error})


@app.route("/download/<path:filename>")
def download(filename):
    return send_from_directory(DATA_DIR, filename, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
