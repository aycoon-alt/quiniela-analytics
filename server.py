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
MUNDO_DEPORTIVO_URL = 'https://www.mundodeportivo.com/servicios/quiniela'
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


def previous_nonempty(lines, index):
    j = index - 1
    while j >= 0 and not lines[j].strip():
        j -= 1
    return lines[j].strip() if j >= 0 else ''


def parse_mundo_deportivo(html, source_url):
    """Extrae las 14 casillas 1X2 y los dos equipos del Pleno al 15.

    Mundo Deportivo presenta las casillas 1-14 como una línea LOCAL - VISITANTE
    seguida del número de casilla. El Pleno aparece como dos equipos separados,
    cada uno marcado con el número 15.
    """
    soup = BeautifulSoup(html, 'html.parser')
    page_text = soup.get_text('\n', strip=True).replace('\xa0', ' ')
    lines = [re.sub(r'\s+', ' ', line).strip() for line in page_text.splitlines()]
    lines = [line for line in lines if line]
    compact = ' '.join(lines)
    jm = re.search(r'Jornada\s*(\d{1,3})\s*[ªº]?\s*(?:20\d{2})?', compact, re.I)
    jornada = int(jm.group(1)) if jm else None

    numbered = {}
    row_pattern = re.compile(r'^(.{2,70}?)\s+(?:-|–|—)\s+(.{2,70}?)$')
    for i, line in enumerate(lines):
        m = row_pattern.match(line)
        if not m:
            continue
        home, away = clean_team(m.group(1)), clean_team(m.group(2))
        if len(home) < 2 or len(away) < 2:
            continue
        # El número de casilla aparece en las líneas inmediatamente posteriores.
        for j in range(i + 1, min(i + 4, len(lines))):
            if re.fullmatch(r'\d{1,2}', lines[j]):
                number = int(lines[j])
                if 1 <= number <= 14 and number not in numbered:
                    numbered[number] = {'number': number, 'home': home, 'away': away}
                break

    # El Pleno al 15 se representa con dos filas: ESPANYOL / 15 y BARCELONA / 15.
    pleno_teams = []
    if all(n in numbered for n in range(1, 15)):
        last_14_index = -1
        for i, line in enumerate(lines):
            if not row_pattern.match(line):
                continue
            for j in range(i + 1, min(i + 4, len(lines))):
                if lines[j] == '14':
                    last_14_index = j
                    break
        for i in range(last_14_index + 1, len(lines)):
            if lines[i] != '15':
                continue
            team = clean_team(previous_nonempty(lines, i))
            # Descarta horas, porcentajes y encabezados numéricos.
            if (len(team) >= 2 and not re.fullmatch(r'[\d\s:.,/%-]+', team)
                    and normalize(team) not in {normalize(x) for x in pleno_teams}):
                pleno_teams.append(team)
            if len(pleno_teams) == 2:
                break
        if len(pleno_teams) == 2:
            numbered[15] = {'number': 15, 'home': pleno_teams[0], 'away': pleno_teams[1]}

    return {
        'jornada': jornada,
        'matches': [numbered[n] for n in range(1, 16) if n in numbered],
        'found_numbers': sorted(numbered),
        'source': source_url,
        'sourceTitle': 'Mundo Deportivo – Quiniela por Eduardo Losilla',
        'updated': datetime.now().astimezone().isoformat(timespec='minutes'),
        'page_title': soup.title.get_text(strip=True) if soup.title else '',
    }


def get_official_quiniela():
    hit = cached('mundo-deportivo-quiniela', 300)
    if hit:
        return hit
    try:
        response = session.get(MUNDO_DEPORTIVO_URL, timeout=30)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f'No se pudo acceder a la Quiniela de Mundo Deportivo: {exc}') from exc

    parsed = parse_mundo_deportivo(response.text, response.url)
    missing = [n for n in range(1, 16) if n not in parsed['found_numbers']]
    if missing:
        raise RuntimeError(
            'Mundo Deportivo respondió, pero no se pudo extraer el boleto completo. '
            f'Jornada detectada: {parsed["jornada"] or "no identificada"}. '
            f'Casillas detectadas: {parsed["found_numbers"] or "ninguna"}; faltan: {missing}. '
            'No se han inventado partidos.'
        )
    if len(parsed['matches']) != 15:
        raise RuntimeError('La página no contiene exactamente 15 casillas distintas.')
    return save_cache('mundo-deportivo-quiniela', parsed)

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


@app.route('/api/source-check')
def source_check():
    """Comprueba desde Render el acceso y la extracción de Mundo Deportivo."""
    try:
        response = session.get(MUNDO_DEPORTIVO_URL, timeout=30)
        response.raise_for_status()
        parsed = parse_mundo_deportivo(response.text, response.url)
        return jsonify({'ok': len(parsed['matches']) == 15,
                        'http_status': response.status_code,
                        'page_title': parsed['page_title'],
                        'jornada': parsed['jornada'],
                        'numbers_detected': parsed['found_numbers'],
                        'matches_detected': len(parsed['matches']),
                        'matches': parsed['matches'],
                        'source': response.url})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 502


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
