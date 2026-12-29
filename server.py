import os
import re
import math
import time
import unicodedata
from datetime import datetime

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, send_from_directory

app = Flask(__name__, static_folder='.')
API_KEY = os.getenv('API_NINJAS_KEY', '').strip()
NINJAS_BASE = 'https://api.api-ninjas.com/v1'
LOSILLA_PAGES = [
    # Esta es la página del boleto sencillo que muestra el listado de partidos.
    'https://www.eduardolosilla.es/quiniela/boletos/sencillas',
    # Página general de boletos como alternativa.
    'https://www.eduardolosilla.es/quiniela/boletos',
]
CACHE_SECONDS = 300
_cache = {}
session = requests.Session()
session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
})


def cached(key, ttl=CACHE_SECONDS):
    item = _cache.get(key)
    if item and time.time() - item['time'] < ttl:
        return item['data']
    return None


def save_cache(key, data):
    _cache[key] = {'time': time.time(), 'data': data}
    return data


def normalize(text):
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', ' ', text.lower()).strip()


def clean_team(value):
    value = re.sub(r'\s+', ' ', value or '').strip(' .\t-–—')
    value = re.sub(r'\s+(?:LUN|MAR|MIE|MIÉ|JUE|VIE|SAB|SÁB|DOM)\b.*$', '', value, flags=re.I)
    value = re.sub(r'\s+\d{1,2}:\d{2}.*$', '', value)
    value = re.sub(r'\s+[01X2M](?:\s+[01X2M]){1,4}\s*$', '', value)
    return value.strip(' .\t-–—')


def parse_jornada_page(html, source_url):
    soup = BeautifulSoup(html, 'html.parser')
    # Mantiene saltos entre elementos para separar los dos equipos del Pleno al 15.
    raw_lines = [re.sub(r'\s+', ' ', x).strip() for x in soup.get_text('\n').replace('\xa0', ' ').splitlines()]
    lines = [x for x in raw_lines if x]
    heading_indexes = []
    for i, line in enumerate(lines):
        m = re.search(r'\bJORNADA\s+(\d{1,3})\b', line, re.I)
        if m:
            heading_indexes.append((i, int(m.group(1)), line))

    for pos, (start, jornada, heading) in enumerate(heading_indexes):
        end = heading_indexes[pos + 1][0] if pos + 1 < len(heading_indexes) else len(lines)
        section = lines[start + 1:end]
        found = {}
        pending15 = None
        for i, line in enumerate(section):
            # Filas habituales: "1 RAYO - AT.MADRID SAB 14:00".
            m = re.match(r'^\s*(\d{1,2})\s*[.)]?\s+(.+?)\s+(?:-|–|—)\s+(.+?)\s*$', line)
            if m:
                n = int(m.group(1))
                if 1 <= n <= 15 and n not in found:
                    home, away = clean_team(m.group(2)), clean_team(m.group(3))
                    if len(home) >= 2 and len(away) >= 2:
                        found[n] = {'number': n, 'home': home, 'away': away}
                continue

            # En algunas páginas el Pleno al 15 aparece en dos líneas: "15 ESPANYOL" / "BARCELONA".
            m15 = re.match(r'^\s*15\s*[.)]?\s+(.+?)\s*$', line)
            if m15 and 15 not in found:
                home = clean_team(m15.group(1))
                if i + 1 < len(section):
                    away = clean_team(section[i + 1])
                    away = re.sub(r'^(?:0|1|2|M|X)\s+', '', away)
                    if len(home) >= 2 and len(away) >= 2 and not re.match(r'^(?:[01X2M]|LUN|MAR|MIE|MIÉ|JUE|VIE|SAB|SÁB|DOM)\b', away, re.I):
                        found[15] = {'number': 15, 'home': home, 'away': away}

        if len(found) == 15 and all(n in found for n in range(1, 16)):
            return {
                'jornada': jornada,
                'matches': [found[n] for n in range(1, 16)],
                'source': source_url,
                'sourceTitle': 'Eduardo Losilla – Próximas Quinielas',
                'updated': datetime.now().astimezone().isoformat(timespec='minutes'),
            }
    return None


def get_official_quiniela():
    hit = cached('losilla-quiniela')
    if hit:
        return hit

    errors = []
    for url in LOSILLA_PAGES:
        try:
            response = session.get(url, timeout=25)
            response.raise_for_status()
            parsed = parse_jornada_page(response.text, url)
            if parsed:
                return save_cache('losilla-quiniela', parsed)
            errors.append(f'{url}: la página respondió, pero no pude identificar 15 partidos en una misma jornada')
        except requests.RequestException as exc:
            errors.append(f'{url}: {exc}')

    raise RuntimeError('No se pudo extraer una jornada completa (14 partidos + Pleno al 15) de la página del boleto de Eduardo Losilla. ' + ' | '.join(errors))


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

    hg, hc = means(hf)
    ag, ac = means(af)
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
        'r madrid': 'real madrid', 'rayo': 'rayo vallecano', 'at club': 'athletic bilbao',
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
