import os
import re
import math
import time
import json
import unicodedata
from datetime import datetime

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, send_from_directory

app = Flask(__name__, static_folder='.')
API_KEY = os.getenv('API_NINJAS_KEY', '').strip()
NINJAS_BASE = 'https://api.api-ninjas.com/v1'
SELAE_URL = 'https://juegos.loteriasyapuestas.es/jugar/la-quiniela/apuesta?access=headercms'
CACHE_SECONDS = 180
_cache = {}
session = requests.Session()
session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
    'Referer': 'https://www.loteriasyapuestas.es/',
})


def cache_get(key, ttl=CACHE_SECONDS):
    item = _cache.get(key)
    if item and time.time() - item['time'] < ttl:
        return item['data']
    return None


def cache_set(key, data):
    _cache[key] = {'time': time.time(), 'data': data}
    return data


def normalize(value):
    value = unicodedata.normalize('NFKD', value or '')
    value = ''.join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]+', ' ', value.lower()).strip()


def clean_team(value):
    value = re.sub(r'\s+', ' ', value or '').strip(' .\t-–—|')
    value = re.sub(r'\s*\([MF]\)\s*$', '', value, flags=re.I)
    value = re.sub(r'\s+(?:LUN|MAR|MIE|MIÉ|JUE|VIE|SAB|SÁB|DOM)\b.*$', '', value, flags=re.I)
    value = re.sub(r'\s+\d{1,2}:\d{2}.*$', '', value)
    return value.strip(' .\t-–—|')


def extract_numbered_matches(text):
    """Extrae filas numeradas sin inventar ni completar equipos."""
    found = {}
    lines = [re.sub(r'\s+', ' ', line).strip() for line in text.replace('\xa0', ' ').splitlines()]
    for line in lines:
        if not line:
            continue
        # Ejemplos: '1. Aston Villa (M) - Leeds (M)' o '14 Rangers - Celtic'.
        match = re.match(r'^\s*(\d{1,2})\s*[.)]\s*(.+?)\s+(?:-|–|—)\s+(.+?)\s*$', line)
        if not match:
            match = re.match(r'^\s*(\d{1,2})\s+(.+?)\s+(?:-|–|—)\s+(.+?)\s*$', line)
        if not match:
            continue
        number = int(match.group(1))
        if number < 1 or number > 15 or number in found:
            continue
        home, away = clean_team(match.group(2)), clean_team(match.group(3))
        if len(home) >= 2 and len(away) >= 2:
            found[number] = {'number': number, 'home': home, 'away': away}
    return found


def extract_from_json_scripts(soup):
    """Busca filas numeradas en scripts que contengan estado/datos embebidos."""
    collected = {}
    for script in soup.find_all('script'):
        content = script.string or script.get_text() or ''
        if not content:
            continue
        # Texto plano de los scripts y cadenas JSON escapadas.
        candidates = [content]
        try:
            decoded = json.loads(content)
            candidates.append(json.dumps(decoded, ensure_ascii=False))
        except Exception:
            pass
        for candidate in candidates:
            for number, item in extract_numbered_matches(candidate).items():
                collected.setdefault(number, item)
    return collected


def parse_selae(html, source_url):
    soup = BeautifulSoup(html, 'html.parser')
    page_text = soup.get_text('\n', strip=True)
    heading_text = ' '.join(page_text.split())
    jornada_match = re.search(r'Jornada\s*(\d{1,3})\s*[ªº]?', heading_text, re.I)
    jornada = int(jornada_match.group(1)) if jornada_match else None

    found = extract_numbered_matches(page_text)
    for number, item in extract_from_json_scripts(soup).items():
        found.setdefault(number, item)

    # Algunas versiones de la página etiquetan explícitamente el Pleno al 15.
    # Solo se acepta si la pareja de equipos está realmente presente en el HTML.
    if 15 not in found:
        pleno_labels = soup.find_all(string=re.compile(r'Pleno\s+al\s+15', re.I))
        for label in pleno_labels:
            parent = label.parent
            for node in [parent, getattr(parent, 'parent', None)]:
                if not node:
                    continue
                local_text = node.get_text('\n', strip=True)
                candidate = extract_numbered_matches(local_text)
                if 15 in candidate:
                    found[15] = candidate[15]
                    break
            if 15 in found:
                break

    return {
        'jornada': jornada,
        'matches': [found[n] for n in range(1, 16) if n in found],
        'found_numbers': sorted(found),
        'source': source_url,
        'sourceTitle': 'SELAE – Boleto oficial de La Quiniela',
        'updated': datetime.now().astimezone().isoformat(timespec='minutes'),
        'page_title': soup.title.get_text(strip=True) if soup.title else '',
    }


def get_official_quiniela(force=False):
    if not force:
        hit = cache_get('selae-official')
        if hit:
            return hit
    try:
        response = session.get(SELAE_URL, timeout=30)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f'No se pudo acceder al boleto oficial de SELAE: {exc}') from exc

    parsed = parse_selae(response.text, response.url)
    numbers = parsed['found_numbers']
    # La página indexada de SELAE muestra los 14 partidos principales. El Pleno
    # solo se da por válido si también se encuentra explícitamente en la página.
    if not all(number in numbers for number in range(1, 15)):
        raise RuntimeError(
            'SELAE respondió, pero no se pudieron identificar los 14 partidos. '
            f'Números detectados: {numbers or "ninguno"}. '
            'No se han inventado ni completado encuentros.'
        )
    if 15 not in numbers:
        raise RuntimeError(
            f'SELAE ha devuelto los 14 partidos de la jornada {parsed["jornada"] or "actual"}, '
            'pero el Pleno al 15 no aparece en los datos accesibles de esta página. '
            'No se puede cargar un boleto completo de 15 partidos hasta localizar ese encuentro.'
        )
    if len(parsed['matches']) != 15:
        raise RuntimeError('La respuesta de SELAE no contiene exactamente 15 partidos distintos.')
    return cache_set('selae-official', parsed)


def ninjas_get(endpoint, params):
    if not API_KEY:
        raise RuntimeError('Falta API_NINJAS_KEY en las variables de entorno de Render.')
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


def ninjas_season(league):
    key = ('ninjas-matches', league, 2026)
    hit = cache_get(key, 1800)
    if hit is not None:
        return hit
    rows, offset = [], 0
    while offset < 500:
        page = ninjas_get('/soccermatches', {'league': league, 'season': 2026, 'offset': offset})
        rows.extend(page)
        if len(page) < 50:
            break
        offset += 50
    return cache_set(key, rows)


def ninjas_table(league):
    key = ('ninjas-table', league, 2026)
    hit = cache_get(key, 1800)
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
    return cache_set(key, by_id)


def recent_for_team(team_id, games, limit=8):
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
        rows.append((scored, conceded))
    return rows[-limit:]


def poisson(k, rate):
    return math.exp(-rate) * rate ** k / math.factorial(k)


def estimate(home_id, away_id, games, table):
    home_rows, away_rows = recent_for_team(home_id, games), recent_for_team(away_id, games)
    if not home_rows or not away_rows:
        return [33.3, 33.3, 33.4], 's/d', 's/d', False

    def means(rows):
        return (sum(x[0] for x in rows) / len(rows), sum(x[1] for x in rows) / len(rows))

    hg, hc = means(home_rows)
    ag, ac = means(away_rows)
    hr, ar = table.get(home_id, {}), table.get(away_id, {})
    hp = hr.get('points', 0) / max(1, hr.get('played', 1))
    ap = ar.get('points', 0) / max(1, ar.get('played', 1))
    strength = hp - ap
    lh = max(.25, min(3.5, (hg + ac) / 2 + .20 + strength * .10))
    la = max(.20, min(3.3, (ag + hc) / 2 - strength * .10))
    probs = [0.0, 0.0, 0.0]
    for i in range(9):
        for j in range(9):
            value = poisson(i, lh) * poisson(j, la)
            probs[0 if i > j else 1 if i == j else 2] += value
    total = sum(probs) or 1
    return [round(100 * value / total, 1) for value in probs], f'{len(home_rows)} partidos', f'{len(away_rows)} partidos', True


def enrich_with_stats(official_matches):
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
                team_id, name = team.get('team_id'), team.get('name', '')
                if team_id and name:
                    teams.setdefault(normalize(name), []).append((team_id, league, games, table))

    aliases = {
        'atletico madrid': 'atletico de madrid', 'at madrid': 'atletico de madrid',
        'atletico': 'atletico de madrid', 'racing santander': 'racing de santander',
        'athletic club': 'athletic bilbao', 'r valladolid': 'real valladolid',
        'real oviedo': 'oviedo', 'celta': 'celta vigo', 'betis': 'real betis',
        'alaves': 'deportivo alaves', 'r sociedad': 'real sociedad',
        'r madrid': 'real madrid', 'rayo': 'rayo vallecano',
    }
    output = []
    for item in official_matches:
        home_key = aliases.get(normalize(item['home']), normalize(item['home']))
        away_key = aliases.get(normalize(item['away']), normalize(item['away']))
        home_entry = teams.get(home_key, [None])[0]
        away_entry = teams.get(away_key, [None])[0]
        probs, home_form, away_form = [33.3, 33.3, 33.4], 's/d', 's/d'
        home_rank = away_rank = 's/d'
        available = False
        if home_entry and away_entry and home_entry[1] == away_entry[1]:
            _, league, games, table = home_entry
            probs, home_form, away_form, available = estimate(home_entry[0], away_entry[0], games, table)
            home_rank = table.get(home_entry[0], {}).get('rank') or 's/d'
            away_rank = table.get(away_entry[0], {}).get('rank') or 's/d'
        output.append({**item, 'date': '', 'venue': '', 'p': probs, 'homeForm': home_form,
                       'awayForm': away_form, 'homeRank': home_rank, 'awayRank': away_rank,
                       'h2h': 's/d', 'statsAvailable': available})
    return output


@app.route('/')
def home():
    return send_from_directory('.', 'index.html')


@app.route('/api/quiniela')
def quiniela():
    official = get_official_quiniela(force=True)
    matches = enrich_with_stats(official['matches'])
    return jsonify({'jornada': official['jornada'], 'matches': matches, 'source': official['source'],
                    'sourceTitle': official['sourceTitle'], 'updated': official['updated'],
                    'statsNote': 'Las estadísticas se muestran solo cuando API Ninjas identifica a ambos equipos.'})


@app.route('/api/source-check')
def source_check():
    """Diagnóstico temporal para confirmar qué puede leer Render de la página oficial."""
    try:
        response = session.get(SELAE_URL, timeout=30)
        response.raise_for_status()
        parsed = parse_selae(response.text, response.url)
        return jsonify({'ok': True, 'http_status': response.status_code, 'page_title': parsed['page_title'],
                        'jornada': parsed['jornada'], 'numbers_detected': parsed['found_numbers'],
                        'matches_detected': len(parsed['matches']), 'source': response.url,
                        'note': 'El endpoint de diagnóstico no completa partidos ausentes.'})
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
    rows.sort(key=lambda row: (row['league'], row.get('rank') or 999))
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
