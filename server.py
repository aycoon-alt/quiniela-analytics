import os, math
from datetime import datetime
from flask import Flask, request, jsonify, send_from_directory
import requests

app = Flask(__name__, static_folder=".")
API_KEY = os.getenv("APISPORTS_KEY", "").strip()
BASE = "https://v3.football.api-sports.io"

def api_get(endpoint, params):
    if not API_KEY:
        raise RuntimeError("Falta APISPORTS_KEY. Configúrala como variable de entorno antes de iniciar.")
    r = requests.get(BASE + endpoint, headers={"x-apisports-key": API_KEY}, params=params, timeout=25)
    r.raise_for_status()
    data = r.json()
    if data.get("errors"):
        raise RuntimeError(str(data["errors"]))
    return data.get("response", [])

def recent_team(team_id, league, season, last=8):
    try:
        games = api_get("/fixtures", {"team": team_id, "league": league, "season": season, "last": last, "status": "FT"})
        out=[]
        for g in games:
            f=g["teams"]; goals=g["goals"]
            is_home=f["home"]["id"]==team_id
            scored=goals["home"] if is_home else goals["away"]
            conceded=goals["away"] if is_home else goals["home"]
            out.append((scored or 0, conceded or 0, 3 if scored>conceded else 1 if scored==conceded else 0))
        return out
    except Exception:
        return []

def estimate(home_id, away_id, league, season, standings):
    # Estimación heurística: forma/goles recientes + fuerza de clasificación.
    # No es un modelo xG ni una predicción oficial.
    h=recent_team(home_id,league,season)
    a=recent_team(away_id,league,season)
    def means(rows):
        if not rows: return (1.25,1.25,1.0)
        return (sum(x[0] for x in rows)/len(rows),sum(x[1] for x in rows)/len(rows),sum(x[2] for x in rows)/len(rows)/3)
    hg,hc,hw=means(h); ag,ac,aw=means(a)
    hrow=standings.get(home_id,{}); arow=standings.get(away_id,{})
    hp=hrow.get("points",0)/max(1,hrow.get("played",1)); ap=arow.get("points",0)/max(1,arow.get("played",1))
    # expected goals with modest home advantage and blended attack/defence
    lh=max(.25,min(3.5,(hg+ac)/2+.22+(hp-ap)*.12))
    la=max(.20,min(3.3,(ag+hc)/2-(hp-ap)*.12))
    probs=[0.0,0.0,0.0]
    def pois(k,l): return math.exp(-l)*l**k/math.factorial(k)
    for i in range(8):
        for j in range(8):
            v=pois(i,lh)*pois(j,la)
            probs[0 if i>j else 1 if i==j else 2]+=v
    s=sum(probs)
    return [round(100*x/s,1) for x in probs], ("W-D-L "+str(round(hw*100))+"%" if h else "s/d"), ("W-D-L "+str(round(aw*100))+"%" if a else "s/d")

def get_standings(league,season):
    resp=api_get("/standings",{"league":league,"season":season})
    out={}
    if resp and resp[0].get("league",{}).get("standings"):
        for group in resp[0]["league"]["standings"]:
            for row in group:
                t=row["team"]; allx=row.get("all",{}); goals=allx.get("goals",{})
                out[t["id"]]={"rank":row.get("rank"),"points":row.get("points",0),"played":allx.get("played",0),"gf":goals.get("for",0),"ga":goals.get("against",0),"gd":row.get("goalsDiff",0),"team":t["name"]}
    return out

@app.route("/")
def home(): return send_from_directory(".", "index.html")

@app.route("/api/rounds")
def rounds():
    league=request.args.get("league","140"); season=request.args.get("season","2026")
    rows=api_get("/fixtures/rounds",{"league":league,"season":season,"current":"false"})
    return jsonify(rounds=rows)

@app.route("/api/standings")
def standings():
    league=request.args.get("league","140"); season=request.args.get("season","2026")
    s=get_standings(league,season)
    return jsonify(rows=sorted([{"rank":v["rank"],"team":v["team"],"points":v["points"],"played":v["played"],"gf":v["gf"],"ga":v["ga"],"gd":v["gd"]} for v in s.values()],key=lambda x:x["rank"] or 999))

@app.route("/api/fixtures")
def fixtures():
    league=request.args.get("league","140"); season=request.args.get("season","2026"); rnd=request.args.get("round","")
    fs=api_get("/fixtures",{"league":league,"season":season,"round":rnd})
    s=get_standings(league,season); result=[]
    for f in fs:
        h=f["teams"]["home"]; a=f["teams"]["away"]
        p,hform,aform=estimate(h["id"],a["id"],league,season,s)
        result.append({"home":h["name"],"away":a["name"],"date":f["fixture"]["date"][:10],"venue":(f["fixture"].get("venue") or {}).get("name",""),"p":p,"homeForm":hform,"awayForm":aform,"homeRank":s.get(h["id"],{}).get("rank","s/d"),"awayRank":s.get(a["id"],{}).get("rank","s/d"),"h2h":"No incorporado aún"})
    return jsonify(matches=result)

@app.errorhandler(Exception)
def errors(e):
    return jsonify(error=str(e)), 400

if __name__=="__main__":
    app.run(host="127.0.0.1",port=5000,debug=False)
