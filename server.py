import os
import re
import math
import time
import unicodedata
from datetime import datetime, date

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from io import BytesIO
from flask import Flask, jsonify, send_from_directory

app = Flask(__name__, static_folder='.')
API_KEY = os.getenv('API_NINJAS_KEY', '').strip()
NINJAS_BASE = 'https://api.api-ninjas.com/v1'
SELAE_AVISOS = 'https://www.selae.es/es/web-corporativa/comunicacion/avisos-de-interes'
CACHE_SECONDS = 600
_cache = {}
session = requests.Session()
session.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; QuinielaAnalytics/1.1)'})


def cached(key, ttl=CACHE_SECONDS):
    item = _cache.get(key)
    if item and time.time() - item['time'] < ttl:
        return item['data']
    return None


def save_cache(key, data):
    _cache[key] = {'time': time.time(), 'data': data}
    return data


def clean_team(value):
    value = re.sub(r'\([^)]*\)', '', value)
    value = re.sub(r'\s+', ' ', value)
    return value.strip(' .\t-–—')


def extract_pdf_text(url):
    response = session.get(url, timeout=30)
    response.raise_for_status()
    reader = PdfReader(BytesIO(response.content))
    return '\n'.join(page.extract_text() or '' for page in reader.pages)


def pdf_matches(text):
    """Extrae partidos numerados del PDF de composición; exige 15 exactos."""
    found = {}
    lines = [re.sub(r'\s+', ' ', line).strip() for line in text.splitlines()]
    patterns = [
        re.compile(r'^\s*(\d{1,2})\s*[.)-]?\s+(.{2,90}?)\s+(?:-|–|—)\s+(.{2,90}?)\s*$'),
        re.compile(r'^\s*(\d{1,2})\s*[.)-]?\s+(.{2,90}?)\s+\([MF]\)\s*(?:-|–|—)\s*(.{2,90}?)\s+\([MF]\)\s*$'),
    ]
    for line in lines:
        if not line:
            continue
        for pattern in patterns:
            m = pattern.match(line)
            if not m:
                continue
            number = int(m.group(1))
            if not 1 <= number <= 15 or number in found:
                continue
            home, away = clean_team(m.group(2)), clean_team(m.group(3))
            # Descarta encabezados y líneas que no parecen nombres de equipos.
            if len(home) < 2 or len(away) < 2:
                continue
            if any(word in (home + ' ' + away).lower() for word in ('jornada', 'quiniela', 'pleno al')):
                continue
            found[number] = {'number': number, 'home': home, 'away': away}
            break
    if len(found) != 15:
        # Algunos extractores PDF colocan número/local/visitante en la misma línea sin separador.
        # Esta pasada no inventa partidos: solo acepta líneas con ambos equipos y un guion.
        joined = ' '.join(lines)
        for m in re.finditer(r'(?<!\d)(\d{1,2})\s*[.)]\s*([A-ZÁÉÍÓÚÜÑ0-9][A-ZÁÉÍÓÚÜÑ0-9 .\'&]+?)\s+(?:-|–|—)\s*([A-ZÁÉÍÓÚÜÑ0-9][A-ZÁÉÍÓÚÜÑ0-9 .\'&]+?)(?=\s+\d{1,2}\s*[.)]|$)', joined):
            n = int(m.group(1))
            if 1 <= n <= 15 and n not in found:
                found[n] = {'number': n, 'home': clean_team(m.group(2)), 'away': clean_team(m.group(3))}
    if len(found) != 15 or any(i not in found for i in range(1, 16)):
        raise RuntimeError(f'El PDF oficial se ha descargado, pero solo he podido leer {len(found)} de los 15 partidos. No cargaré datos incompletos.')
    return [found[i] for i in range(1, 16)]


def get_official_quiniela():
    hit = cached('official-quiniela', 300)
    if hit:
        return hit
    try:
        response = session.get(SELAE_AVISOS, timeout=25)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f'No se pudo consultar los avisos oficiales de SELAE: {exc}') from exc

    soup = BeautifulSoup(response.text, 'html.parser')
    compositions = {}
    sale_notices = []
    for a in soup.find_all('a', href=True):
        title_parts = [a.get_text(' ', strip=True)]
        if a.parent:
            title_parts.append(a.parent.get_text(' ', strip=True))
        if a.parent and a.parent.parent:
            title_parts.append(a.parent.parent.get_text(' ', strip=True))
        title = re.sub(r'\s+', ' ', ' '.join(title_parts)).strip()
        href = a['href'].strip()
        searchable = title.upper()
        if '.pdf' not in href.lower():
            continue
        jm = re.search(r'JORNADAS?\s+(\d+)', searchable)
        if not jm:
            continue
        jornada = int(jm.group(1))
        url = requests.compat.urljoin(SELAE_AVISOS, href)
        if 'COMPOSICI' in searchable and 'QUINIELA' in searchable:
            compositions[jornada] = (title, url)
        elif 'AVISO HORARIO VENTA' in searchable and 'QUINIELA' in searchable:
            sale_notices.append((jornada, title, url))

    if not compositions:
        raise RuntimeError('SELAE no ha mostrado PDFs de composición de La Quiniela.')

    # La jornada correcta es la que tiene el cierre de venta futuro más próximo,
    # no el PDF publicado más recientemente (puede haber varias jornadas futuras publicadas).
    month_names = {'enero':1,'febrero':2,'marzo':3,'abril':4,'mayo':5,'junio':6,
                   'julio':7,'agosto':8,'septiembre':9,'octubre':10,'noviembre':11,'diciembre':12}
    today = datetime.now().date()
    active = []
    for jornada, title, url in sale_notices:
        try:
            notice_text = extract_pdf_text(url)
            section = notice_text.split('CIERRE DE VENTA', 1)[-1]
            dates = re.findall(r'(?:lunes|martes|miércoles|miercoles|jueves|viernes|sábado|sabado|domingo)?[, ]*\s*(\d{1,2})\s+de\s+([A-Za-záéíóúÁÉÍÓÚ]+)\s+de\s+(\d{4})', section, re.IGNORECASE)
            closing = None
            for day, month, year in dates:
                month_num = month_names.get(normalize(month))
                if month_num:
                    candidate_date = date(int(year), month_num, int(day))
                    if closing is None or candidate_date > closing:
                        closing = candidate_date
            if closing and closing >= today and jornada in compositions:
                active.append((closing, jornada, title, url))
        except Exception as exc:
            app.logger.warning('No se pudo leer aviso de venta de la jornada %s: %s', jornada, exc)

    if not active:
        raise RuntimeError('No he encontrado una jornada futura con aviso de venta y composición oficial publicada en SELAE. No cargaré partidos de una jornada distinta.')

    closing, jornada, sale_title, sale_url = sorted(active, key=lambda x: x[0])[0]
    title, composition_url = compositions[jornada]
    try:
        text = extract_pdf_text(composition_url)
        games = pdf_matches(text)
    except Exception as exc:
        raise RuntimeError(f'La jornada {jornada} está anunciada por SELAE, pero no he podido extraer sus 15 partidos: {exc}') from exc

    data = {
        'jornada': jornada,
        'matches': games,
        'source': composition_url,
        'sourceTitle': title,
        'saleCloses': closing.isoformat(),
        'updated': datetime.now().astimezone().isoformat(timespec='minutes'),
    }
    return save_cache('official-quiniela', data)


def normalize(text):
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', ' ', text.lower()).strip()


def ninjas_get(endpoint, params):
    if not API_KEY:
        raise RuntimeError('Falta API_NINJAS_KEY en las variables de entorno de Render.')
    try:
        response = session.get(NINJAS_BASE + endpoint, headers={'X-Api-Key': API_KEY}, params=params, timeout=25)
        if response.status_code == 401:
            raise RuntimeError('API Ninjas no acepta la clave configurada en Render.')
        if response.status_code == 403:
            raise RuntimeError('API Ninjas no permite esta consulta con el plan actual.')
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and data.get('error'):
            raise RuntimeError(str(data['error']))
        return data if isinstance(data, list) else []
    except requests.RequestException as exc:
        raise RuntimeError(f'Error consultando API Ninjas: {exc}') from exc


def ninjas_season(league):
    key = ('ninjas-matches', league, 2026)
    hit = cached(key, 1800)
    if hit is not None:
        return hit
    rows, offset = [], 0
    while offset < 500:
        page = ninjas_get('/soccermatches', {'league': league, 'season': 2026, 'offset': offset})
        rows.extend(page)
        if len(page) < 50:
            break
        offset += 50
    return save_cache(key, rows)


def ninjas_table(league):
    key = ('ninjas-table', league, 2026)
    hit = cached(key, 1800)
    if hit is not None:
        return hit
    rows = ninjas_get('/soccerstandings', {'league': league, 'season': 2026})
    by_id = {}
    for row in rows:
        team = row.get('team') or {}
        team_id = team.get('team_id')
        if team_id:
            by_id[team_id] = {'rank': row.get('league_rank'), 'points': row.get('points') or 0,
                              'played': row.get('games_played') or 0, 'team': team.get('name') or ''}
    return save_cache(key, by_id)


def team_recent(team_id, games, limit=8):
    rows = []
    for game in games:
        status = (game.get('status') or '').lower()
        if status not in ('final', 'finished', 'ft', 'completed'):
            continue
        hs, aws = game.get('home_score'), game.get('away_score')
        if hs is None or aws is None:
            continue
        home, away = game.get('home_team') or {}, game.get('away_team') or {}
        if team_id == home.get('team_id'):
            scored, conceded = hs, aws
        elif team_id == away.get('team_id'):
            scored, conceded = aws, hs
        else:
            continue
        pts = 3 if scored > conceded else 1 if scored == conceded else 0
        rows.append((scored, conceded, pts))
    return rows[-limit:]


def poisson(k, rate):
    return math.exp(-rate) * rate ** k / math.factorial(k)


def estimate(home_id, away_id, games, table):
    hf, af = team_recent(home_id, games), team_recent(away_id, games)
    if not hf or not af:
        return [33.3, 33.3, 33.4], 's/d', 's/d'
    def means(rows):
        n = len(rows)
        return sum(x[0] for x in rows) / n, sum(x[1] for x in rows) / n
    hg, hc = means(hf); ag, ac = means(af)
    hr, ar = table.get(home_id, {}), table.get(away_id, {})
    hp = hr.get('points', 0) / max(1, hr.get('played', 1))
    ap = ar.get('points', 0) / max(1, ar.get('played', 1))
    strength = hp - ap
    lh = max(.25, min(3.5, (hg + ac) / 2 + .20 + strength * .10))
    la = max(.20, min(3.3, (ag + hc) / 2 - strength * .10))
    probs = [0.0, 0.0, 0.0]
    for i in range(9):
        for j in range(9):
            v = poisson(i, lh) * poisson(j, la)
            probs[0 if i > j else 1 if i == j else 2] += v
    total = sum(probs) or 1
    return [round(100 * x / total, 1) for x in probs], f'{len(hf)} partidos', f'{len(af)} partidos'


def enrich_with_stats(official_matches):
    # La API Ninjas actual se usa para Primera y Segunda. Para otras competiciones
    # conservamos el partido oficial y señalamos que no hay datos compatibles.
    leagues = {}
    for code in ('laliga', 'laliga2'):
        try:
            leagues[code] = (ninjas_season(code), ninjas_table(code))
        except Exception as exc:
            app.logger.warning('Estadísticas %s no disponibles: %s', code, exc)
    teams = {}
    for league, (games, table) in leagues.items():
        for game in games:
            for side in ('home_team', 'away_team'):
                team = game.get(side) or {}
                tid, name = team.get('team_id'), team.get('name', '')
                if tid and name:
                    teams.setdefault(normalize(name), []).append((tid, league, games, table))
    aliases = {
        'atletico madrid': 'atletico de madrid', 'at madrid': 'atletico de madrid',
        'atletico': 'atletico de madrid', 'racing santander': 'racing de santander',
        'athletic club': 'athletic bilbao', 'r valladolid': 'real valladolid',
        'real oviedo': 'oviedo', 'celta': 'celta vigo', 'betis': 'real betis',
        'alaves': 'deportivo alaves', 'r sociedad': 'real sociedad',
    }
    output = []
    for item in official_matches:
        hk = aliases.get(normalize(item['home']), normalize(item['home']))
        ak = aliases.get(normalize(item['away']), normalize(item['away']))
        he, ae = teams.get(hk, [None])[0], teams.get(ak, [None])[0]
        p, hf, af = [33.3, 33.3, 33.4], 's/d', 's/d'
        hrank = arank = 's/d'
        available = False
        if he and ae and he[1] == ae[1]:
            _, league, games, table = he
            p, hf, af = estimate(he[0], ae[0], games, table)
            hrank = table.get(he[0], {}).get('rank') or 's/d'
            arank = table.get(ae[0], {}).get('rank') or 's/d'
            available = hf != 's/d' and af != 's/d'
        output.append({**item, 'date': '', 'venue': '', 'p': p, 'homeForm': hf, 'awayForm': af,
                       'homeRank': hrank, 'awayRank': arank, 'h2h': 's/d', 'statsAvailable': available})
    return output


@app.route('/')
def home():
    return send_from_directory('.', 'index.html')


@app.route('/api/quiniela')
def quiniela():
    official = get_official_quiniela()
    matches = enrich_with_stats(official['matches'])
    return jsonify({'jornada': official['jornada'], 'matches': matches, 'source': official['source'],
                    'sourceTitle': official.get('sourceTitle'), 'updated': official['updated'],
                    'statsNote': 'Las estadísticas se muestran solo cuando API Ninjas identifica a ambos equipos; en los demás casos aparece s/d.'})


@app.route('/api/standings')
def standings():
    rows = []
    for league in ('laliga', 'laliga2'):
        try:
            table = ninjas_table(league)
            for row in table.values():
                rows.append({**row, 'league': 'Primera' if league == 'laliga' else 'Segunda'})
        except Exception as exc:
            app.logger.warning('Clasificación %s no disponible: %s', league, exc)
    rows.sort(key=lambda r: (r['league'], r.get('rank') or 999))
    return jsonify(rows=rows)


@app.route('/api/health')
def health():
    return jsonify({'ok': True, 'apiKeyConfigured': bool(API_KEY)})


@app.errorhandler(Exception)
def handle_error(error):
    app.logger.exception('Error en la aplicación')
    return jsonify(error=str(error)), 400


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '5000')), debug=False)
