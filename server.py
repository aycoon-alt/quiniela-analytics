import os
import math
import time
from datetime import datetime, date, timedelta
from flask import Flask, request, jsonify, send_from_directory
import requests

app = Flask(__name__, static_folder='.')
API_KEY = os.getenv('API_NINJAS_KEY', '').strip()
BASE = 'https://api.api-ninjas.com/v1'
LEAGUES = {'140': 'laliga', '141': 'laliga2', 'laliga': 'laliga', 'laliga2': 'laliga2'}
CACHE_TTL = 30 * 60
_cache = {}


def api_get(endpoint, params):
    if not API_KEY:
        raise RuntimeError('Falta API_NINJAS_KEY. Configúrala en Environment de Render.')
    try:
        response = requests.get(
            BASE + endpoint,
            headers={'X-Api-Key': API_KEY},
            params=params,
            timeout=30,
        )
        if response.status_code == 401:
            raise RuntimeError('API Ninjas rechazó la clave. Comprueba API_NINJAS_KEY en Render.')
        if response.status_code == 403:
            raise RuntimeError('Tu plan de API Ninjas no permite consultar esos datos o esa temporada.')
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and data.get('error'):
            raise RuntimeError(str(data['error']))
        if not isinstance(data, list):
            raise RuntimeError('Respuesta inesperada de API Ninjas.')
        return data
    except requests.RequestException as exc:
        raise RuntimeError(f'No se pudo conectar con API Ninjas: {exc}') from exc


def league_code(value):
    code = LEAGUES.get(str(value))
    if not code:
        raise ValueError('Competición no válida.')
    return code


def season_matches(league, season):
    """Descarga la temporada completa (50 por página) y la conserva 30 minutos."""
    key = ('matches', league, int(season))
    now = time.time()
    cached = _cache.get(key)
    if cached and now - cached['time'] < CACHE_TTL:
        return cached['data']

    all_matches = []
    offset = 0
    # La API devuelve 50 por página en el plan gratuito; limit es premium.
    while True:
        page = api_get('/soccermatches', {
            'league': league,
            'season': int(season),
            'offset': offset,
        })
        all_matches.extend(page)
        if len(page) < 50:
            break
        offset += 50
        if offset >= 1000:
            break
    all_matches.sort(key=lambda m: (m.get('date') or '9999-99-99', m.get('start_time') or ''))
    _cache[key] = {'time': now, 'data': all_matches}
    return all_matches


def get_standings(league, season):
    key = ('standings', league, int(season))
    now = time.time()
    cached = _cache.get(key)
    if cached and now - cached['time'] < CACHE_TTL:
        return cached['data']
    rows = api_get('/soccerstandings', {'league': league, 'season': int(season)})
    out = {}
    for row in rows:
        team = row.get('team') or {}
        team_id = team.get('team_id')
        if not team_id:
            continue
        out[team_id] = {
            'rank': row.get('league_rank'),
            'points': row.get('points') or 0,
            'played': row.get('games_played') or 0,
            'gf': row.get('goals_for') or 0,
            'ga': row.get('goals_against') or 0,
            'gd': row.get('goal_difference') or 0,
            'team': team.get('name') or 'Desconocido',
        }
    _cache[key] = {'time': now, 'data': out}
    return out


def team_recent(team_id, games, limit=8):
    rows = []
    for game in games:
        home = game.get('home_team') or {}
        away = game.get('away_team') or {}
        if game.get('status') != 'final' or game.get('home_score') is None or game.get('away_score') is None:
            continue
        if team_id == home.get('team_id'):
            scored, conceded = game['home_score'], game['away_score']
        elif team_id == away.get('team_id'):
            scored, conceded = game['away_score'], game['home_score']
        else:
            continue
        points = 3 if scored > conceded else 1 if scored == conceded else 0
        rows.append((scored, conceded, points))
    return rows[-limit:]


def estimate(home_id, away_id, games, standings):
    h = team_recent(home_id, games)
    a = team_recent(away_id, games)

    def means(rows):
        if not rows:
            return 1.25, 1.25, 1.0
        n = len(rows)
        return (sum(x[0] for x in rows) / n,
                sum(x[1] for x in rows) / n,
                sum(x[2] for x in rows) / n)

    hg, hc, hp_recent = means(h)
    ag, ac, ap_recent = means(a)
    hrow = standings.get(home_id, {})
    arow = standings.get(away_id, {})
    hrate = hrow.get('points', 0) / max(1, hrow.get('played', 1))
    arate = arow.get('points', 0) / max(1, arow.get('played', 1))
    strength = hrate - arate

    # Estimación orientativa basada en últimos 8 partidos y clasificación.
    lambda_home = max(0.25, min(3.5, (hg + ac) / 2 + 0.22 + strength * 0.12))
    lambda_away = max(0.20, min(3.3, (ag + hc) / 2 - strength * 0.12))
    probabilities = [0.0, 0.0, 0.0]

    def poisson(k, rate):
        return math.exp(-rate) * rate ** k / math.factorial(k)

    for goals_home in range(9):
        for goals_away in range(9):
            probability = poisson(goals_home, lambda_home) * poisson(goals_away, lambda_away)
            probabilities[0 if goals_home > goals_away else 1 if goals_home == goals_away else 2] += probability
    total = sum(probabilities) or 1
    probabilities = [round(100 * value / total, 1) for value in probabilities]

    def form_text(rows):
        if not rows:
            return 's/d'
        points = sum(x[2] for x in rows)
        return f'{len(rows)} partidos · {points}/{len(rows) * 3} pts'

    return probabilities, form_text(h), form_text(a)


@app.route('/')
def home():
    return send_from_directory('.', 'index.html')


@app.route('/api/rounds')
def rounds():
    league = league_code(request.args.get('league', '140'))
    season = int(request.args.get('season', '2026'))
    games = season_matches(league, season)
    # La API no devuelve jornada oficial para partidos de liga: agrupamos por semana natural.
    weeks = {}
    for game in games:
        raw_date = game.get('date')
        if not raw_date:
            continue
        try:
            match_date = date.fromisoformat(raw_date)
        except ValueError:
            continue
        monday = match_date - timedelta(days=match_date.weekday())
        sunday = monday + timedelta(days=6)
        key = monday.isoformat()
        weeks[key] = {
            'value': f'{monday.isoformat()}|{sunday.isoformat()}',
            'label': f'Semana {monday.strftime("%d/%m")} – {sunday.strftime("%d/%m/%Y")}',
        }
    return jsonify(rounds=list(weeks.values()))


@app.route('/api/standings')
def standings():
    league = league_code(request.args.get('league', '140'))
    season = int(request.args.get('season', '2026'))
    table = get_standings(league, season)
    rows = [
        {'rank': v['rank'], 'team': v['team'], 'points': v['points'],
         'played': v['played'], 'gf': v['gf'], 'ga': v['ga'], 'gd': v['gd']}
        for v in table.values()
    ]
    rows.sort(key=lambda row: row['rank'] if row['rank'] is not None else 999)
    return jsonify(rows=rows)


@app.route('/api/fixtures')
def fixtures():
    league = league_code(request.args.get('league', '140'))
    season = int(request.args.get('season', '2026'))
    period = request.args.get('round', '')
    if '|' not in period:
        raise ValueError('Selecciona una semana de partidos.')
    start, end = period.split('|', 1)
    date.fromisoformat(start)
    date.fromisoformat(end)

    all_games = season_matches(league, season)
    selected = [g for g in all_games if start <= (g.get('date') or '') <= end]
    table = get_standings(league, season)
    result = []
    for game in selected:
        home = game.get('home_team') or {}
        away = game.get('away_team') or {}
        home_id, away_id = home.get('team_id'), away.get('team_id')
        probabilities, home_form, away_form = estimate(home_id, away_id, all_games, table)
        venue = game.get('venue') or {}
        result.append({
            'home': home.get('name', 'Local'),
            'away': away.get('name', 'Visitante'),
            'date': game.get('date', ''),
            'venue': venue.get('name') or '',
            'p': probabilities,
            'homeForm': home_form,
            'awayForm': away_form,
            'homeRank': table.get(home_id, {}).get('rank', 's/d'),
            'awayRank': table.get(away_id, {}).get('rank', 's/d'),
            'h2h': 'No disponible en API gratuita',
            'status': game.get('status', 'scheduled'),
        })
    return jsonify(matches=result, period={'start': start, 'end': end})


@app.errorhandler(Exception)
def errors(error):
    app.logger.exception('Error en la aplicación')
    return jsonify(error=str(error)), 400


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '5000')), debug=False)
