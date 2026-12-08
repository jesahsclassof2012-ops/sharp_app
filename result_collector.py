"""Read-only ESPN scoreboard discovery, parsing, and deterministic matching."""
from __future__ import annotations
import argparse
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Iterable
import requests
from history_store import HistoryStore, normalize_utc

SCOREBOARD_BASE = "https://site.web.api.espn.com/apis/site/v2/sports"
# ESPN scoreboards are organized by sport family and league.  Groups are
# explicit for college boards because the default response can be curated.
SPORT_CONFIG = {
    "NFL": {"sport_path": "football", "league_path": "nfl", "groups": ()},
    "NCAAF": {"sport_path": "football", "league_path": "college-football", "groups": ("80", "81")},
    "NBA": {"sport_path": "basketball", "league_path": "nba", "groups": ()},
    "NCAAB": {"sport_path": "basketball", "league_path": "mens-college-basketball", "groups": ("50",)},
    "MLB": {"sport_path": "baseball", "league_path": "mlb", "groups": ()},
    "NHL": {"sport_path": "hockey", "league_path": "nhl", "groups": ()},
}
SUPPORTED_SPORTS = tuple(SPORT_CONFIG)
ROUTINE_LOOKBACK_DAYS = 14
TOLERANCE_SECONDS = 12 * 60 * 60
HTTP_HEADERS = {"User-Agent": "SharpSignal/2.0"}
_RUN_FETCH_CACHE: dict[str, dict[str, Any]] = {}
# Sport-scoped whole-team aliases only. Never map generic "miami".
ALIASES = {
    "NFL": {"arizonacardinals":"ari","atlantafalcons":"atl","baltimoreravens":"bal","buffalobills":"buf","carolinapanthers":"car","chicagobears":"chi","cincinnatibengals":"cin","clevelandbrowns":"cle","dallascowboys":"dal","denverbroncos":"den","detroitlions":"det","greenbaypackers":"gb","houstontexans":"hou","indianapoliscolts":"ind","jacksonvillejaguars":"jax","kansascitychiefs":"kc","lasvegasraiders":"lv","losangeleschargers":"lac","losangelesrams":"lar","miamidolphins":"mia","minnesotavikings":"min","newenglandpatriots":"ne","neworleanssaints":"no","newyorkgiants":"nyg","newyorkjets":"nyj","philadelphiaeagles":"phi","pittsburghsteelers":"pit","sanfrancisco49ers":"sf","seattleseahawks":"sea","tampabaybuccaneers":"tb","tennesseetitans":"ten","washingtoncommanders":"was"},
    "NCAAF": {"miamifl":"miamifl","miamihurricanes":"miamifl","miamioh":"miamioh","miamiohredhawks":"miamioh"},
    # Observed ScoresAndOdds codes versus ESPN scoreboard abbreviations.
    "NBA": {"gsw":"gs", "nop":"no", "nyk":"ny", "sas":"sa", "uta":"utah", "was":"wsh"},
    "NCAAB": {
        "ac":"acu", "camp":"cam", "chs":"chst", "csb":"csub", "ind":"iu",
        "lil":"luc", "mcns":"mcn", "mizz":"miz", "mtu":"mtsu", "murr":"mur",
        "neom":"oma", "peay":"apsu", "sbon":"sbu", "scus":"upst", "txam":"tam",
        "det":"detm", "tarl":"tar", "jac":"jax", "hp":"hpu",
        "okla":"ou", "lsuno":"nola", "massl":"uml",
    },
    "MLB": {"cws":"chw"},
    "NHL": {"uta":"utah"},
}

def _identifier(value: Any) -> str: return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())
def normalize_team(sport: str, value: Any) -> str:
    if sport not in SPORT_CONFIG: raise ValueError(f"Unsupported sport: {sport}")
    key = _identifier(value); return ALIASES[sport].get(key, key)
def _ref(value: Any) -> str | None: return value.get("$ref") if isinstance(value, dict) else None

def fetch_json(url: str) -> dict[str, Any]:
    key=url.replace("http:","https:",1)
    if key in _RUN_FETCH_CACHE: return _RUN_FETCH_CACHE[key]
    response = requests.get(key, timeout=30, headers=HTTP_HEADERS); response.raise_for_status(); payload = response.json()
    if not isinstance(payload, dict): raise ValueError("ESPN payload is not an object")
    _RUN_FETCH_CACHE[key]=payload
    return payload

def clear_run_fetch_cache() -> None: _RUN_FETCH_CACHE.clear()

def _resolved(value: Any) -> dict[str, Any]:
    url = _ref(value)
    return fetch_json(url.replace("http:", "https:", 1)) if url else (value if isinstance(value, dict) else {})

def parse_status(status: Any) -> str:
    status = _resolved(status); kind = status.get("type") if isinstance(status.get("type"), dict) else {}
    text = " ".join(str(kind.get(key, "")) for key in ("name","state","description","detail")).lower()
    if any(word in text for word in ("postponed","postpone")): return "postponed"
    if any(word in text for word in ("cancelled","canceled","cancel")): return "cancelled"
    if "suspend" in text: return "suspended"
    if kind.get("completed") is True and ("final" in text or kind.get("state") == "post"): return "final"
    if "halftime" in text or kind.get("state") in {"in","in_progress"} or "live" in text: return "in_progress"
    if kind.get("state") in {"pre","scheduled"} or any(word in text for word in ("scheduled","preview")): return "scheduled"
    return "unknown"

def _score(value: Any) -> int:
    value = _resolved(value) if isinstance(value,dict) else value; raw = value.get("value") if isinstance(value, dict) else value
    if isinstance(raw,bool): raise ValueError("final event has an invalid score")
    if isinstance(raw,float):
        if not raw.is_integer() or raw < 0: raise ValueError("final event has an invalid score")
        return int(raw)
    if not isinstance(raw,(int,str)) or not re.fullmatch(r"\d+",str(raw).strip()): raise ValueError("final event has an invalid score")
    return int(raw)

def _team_payload(value: Any) -> dict[str, Any]: return _resolved(value)
def provider_team_keys(sport: str, team: dict[str, Any]) -> set[str]:
    """Use explicit identity fields; deliberately exclude mascot-only `name`."""
    return {normalize_team(sport, team[field]) for field in ("id","abbreviation","displayName","shortDisplayName","location") if team.get(field) not in (None, "")}

def _parse_competitor(item: Any, sport: str, final: bool) -> tuple[str, dict[str,Any], int | None]:
    competitor = _resolved(item); side = competitor.get("homeAway")
    if side not in {"away","home"}: raise ValueError("event competitor is missing homeAway")
    team = _team_payload(competitor.get("team"))
    if not provider_team_keys(sport,team): raise ValueError("event competitor is missing team identity")
    return side, team, _score(competitor.get("score")) if final else None

def parse_event(payload: dict[str,Any], sport: str) -> dict[str,Any]:
    if sport not in SPORT_CONFIG or not isinstance(payload,dict): raise ValueError("invalid ESPN event")
    if payload.get("id") in (None,"") or not payload.get("date"): raise ValueError("event is missing id or kickoff")
    start = normalize_utc(payload["date"]); competitions = payload.get("competitions")
    if not isinstance(competitions,list) or len(competitions)!=1: raise ValueError("event must have one competition")
    competition = _resolved(competitions[0]); category = parse_status(competition.get("status")); competitors = competition.get("competitors")
    if not isinstance(competitors,list): raise ValueError("event is missing competitors")
    teams, scores = {}, {}
    for raw in competitors:
        side, team, score = _parse_competitor(raw,sport,category=="final")
        if side in teams: raise ValueError(f"event has duplicate {side} competitor")
        teams[side]=team
        if score is not None: scores[side]=score
    if set(teams)!={"away","home"}: raise ValueError("event must have exactly one away and one home competitor")
    if category=="final" and set(scores)!={"away","home"}: raise ValueError("final event is missing scores")
    return {"sport":sport,"external_event_id":str(payload["id"]),"event_start_utc":start,
            "neutral_site":competition.get("neutralSite") is True,
            "status":category,"source_status":category,"away":teams["away"],"home":teams["home"],"away_score":scores.get("away"),"home_score":scores.get("home")}

def scoreboard_url(sport: str, date: Any, group: str | None = None) -> str:
    """Build the explicit ESPN scoreboard URL for one supported sport/date."""
    if sport not in SPORT_CONFIG: raise ValueError(f"Unsupported sport: {sport}")
    config=SPORT_CONFIG[sport]
    url=(f"{SCOREBOARD_BASE}/{config['sport_path']}/{config['league_path']}"
         f"/scoreboard?dates={date}&limit=500")
    return f"{url}&groups={group}" if group else url

def fetch_events_for_date(sport: str, date: Any) -> list[dict[str,Any]]:
    if sport not in SPORT_CONFIG: raise ValueError(f"Unsupported sport: {sport}")
    if isinstance(date,datetime): date=date.astimezone(timezone.utc).strftime("%Y%m%d")
    elif hasattr(date,"strftime"): date=date.strftime("%Y%m%d")
    elif not re.fullmatch(r"\d{8}",str(date)): raise ValueError("date must be YYYYMMDD")
    groups=SPORT_CONFIG[sport]["groups"] or (None,)
    parsed=[]
    for group in groups:
        listing=fetch_json(scoreboard_url(sport,date,group)); events=listing.get("events")
        if not isinstance(events,list): raise ValueError("ESPN scoreboard is missing events")
        if any(not isinstance(event,dict) for event in events): raise ValueError("ESPN scoreboard has malformed event")
        parsed.extend(parse_event(event,sport) for event in events)
    return parsed

def provider_dates_for_games(games: Iterable[dict[str,Any]]) -> list[str]:
    dates=set()
    for game in games:
        start=datetime.fromisoformat(normalize_utc(game["event_start_utc"]).replace("Z","+00:00")); dates.update((start+timedelta(days=offset)).strftime("%Y%m%d") for offset in (-1,0,1))
    return sorted(dates)
def _kickoff(value: Any) -> datetime: return datetime.fromisoformat(normalize_utc(value).replace("Z","+00:00"))

def _event_signature(event: dict[str,Any]) -> tuple[Any,...]:
    return (event["event_start_utc"],event["status"],event.get("away_score"),event.get("home_score"),
            event["sport"] == "NCAAB" and event.get("neutral_site") is True,
            tuple(sorted(provider_team_keys(event["sport"],event["away"]))),tuple(sorted(provider_team_keys(event["sport"],event["home"]))))

def deduplicate_provider_events(events: Iterable[dict[str,Any]]) -> list[dict[str,Any]]:
    """Collapse repeat date-window copies, rejecting materially conflicting ones."""
    unique: dict[tuple[str,str],dict[str,Any]]={}
    for event in events:
        key=(event["sport"],str(event["external_event_id"]))
        if key in unique and _event_signature(unique[key]) != _event_signature(event):
            raise ValueError(f"conflicting duplicate ESPN event: {key[0]} {key[1]}")
        unique[key]=event
    return list(unique.values())

def match_stored_game(game: dict[str,Any], provider_events: Iterable[dict[str,Any]]) -> dict[str,Any]:
    if not game.get("away_team") or not game.get("home_team"): return {"status":"incomplete_identity","event":None}
    try:
        start = _kickoff(game["event_start_utc"])
        sport = game["sport"]
        away = normalize_team(sport, game["away_team"])
        home = normalize_team(sport, game["home_team"])
    except (KeyError,TypeError,ValueError): return {"status":"unmatched","event":None}
    existing=str(game["external_event_id"]) if game.get("external_event_id") not in (None,"") else None; candidates=[]
    for event in provider_events:
        try:
            if event.get("sport")!=game.get("sport") or (existing and str(event.get("external_event_id"))!=existing): continue
            away_keys = provider_team_keys(sport, event["away"])
            neutral = sport == "NCAAB" and event.get("neutral_site") is True
            if away not in away_keys and not (neutral and home in away_keys): continue
            home_keys = provider_team_keys(sport, event["home"])
            if abs((_kickoff(event["event_start_utc"])-start).total_seconds()) > TOLERANCE_SECONDS: continue
            if away in away_keys and home in home_keys:
                candidates.append(event)
            if neutral and away in home_keys and home in away_keys:
                # Keep the provider event immutable. Both orientations count toward
                # ambiguity, and both new results and corrections use stored sides.
                candidates.append(dict(event, away=event["home"], home=event["away"],
                                       away_score=event["home_score"], home_score=event["away_score"]))
        except (KeyError,TypeError,ValueError): continue
    if len(candidates)==1: return {"status":"matched","event":candidates[0]}
    if not candidates: return {"status":"unmatched","event":None}
    if sport == "NCAAB":
        # Ambiguity prevents grading but does not release claims on other keys' finals.
        return {"status":"ambiguous", "event":None,
                "possible_finals":{e["external_event_id"] for e in candidates if e["status"] == "final"}}
    # Only MLB needs a doubleheader exception to the established fail-closed
    # cardinality rule. NFL/NCAAF and the other leagues retain their original
    # behavior: more than one exact candidate is ambiguous.
    if game.get("sport") != "MLB": return {"status":"ambiguous","event":None}
    # Same-team MLB doubleheaders can share the normal 12-hour tolerance. A
    # uniquely nearest start is deterministic; an equal nearest time fails
    # closed rather than depending on ESPN response order.
    distances=[abs((_kickoff(event["event_start_utc"])-start).total_seconds()) for event in candidates]
    closest=min(distances)
    nearest=[event for event,distance in zip(candidates,distances) if distance==closest]
    return {"status":"matched","event":nearest[0]} if len(nearest)==1 else {"status":"ambiguous","event":None}

SUMMARY_COUNTERS = (
    "unresolved_checked", "recent_rechecked", "provider_events_fetched",
    "matched_finals", "new_results_recorded", "corrected_results_updated",
    "not_final_skipped", "unmatched_skipped", "ambiguous_skipped",
    "incomplete_identity_skipped", "collision_skipped",
)

def _empty_sport_summary() -> dict[str, dict[str, int]]:
    """Return stable zero-filled instrumentation for every supported sport."""
    return {sport: {counter: 0 for counter in SUMMARY_COUNTERS} for sport in SUPPORTED_SPORTS}

def _check_window_edge(store, claims, finals, cutoff):
    """An earlier duplicate aging out of the routine window cannot select a winner."""
    near_edge = [event for game, recent, event in finals
                 if game["sport"] == "NCAAB" and not recent
                 and _kickoff(event["event_start_utc"]) < cutoff + timedelta(seconds=TOLERANCE_SECONDS)]
    if not near_edge:
        return
    # Two starts matching one final can be at most 24h apart. This bounded
    # lookup is veto-only: older rows never enter the write or fetch lists.
    for game in store.unresolved_games(cutoff, sports=("NCAAB",), lookback_days=1):
        for event in near_edge:
            if match_stored_game(game, [event])["status"] in {"matched", "ambiguous"}:
                claims[event["external_event_id"]].add(game["game_key"])


def collect_results(store: HistoryStore, fetcher=fetch_events_for_date, now: datetime | None = None, unresolved_lookback_days: int | None = ROUTINE_LOOKBACK_DAYS) -> dict[str,Any]:
    """Perform one fail-closed settlement run; provider errors intentionally escape."""
    now = now or datetime.now(timezone.utc)
    unresolved=store.unresolved_games(now,sports=SUPPORTED_SPORTS,lookback_days=unresolved_lookback_days)
    recent=store.recently_settled_games(now,correction_hours=48,sports=SUPPORTED_SPORTS)
    # Defensive guard for non-HistoryStore implementations used by callers/tests.
    unresolved=[game for game in unresolved if game.get("sport") in SPORT_CONFIG]
    recent=[game for game in recent if game.get("sport") in SPORT_CONFIG]
    planned=unresolved+recent; raw_events=[]
    for sport in SUPPORTED_SPORTS:
        sport_games=[game for game in planned if game.get("sport")==sport]
        for date in provider_dates_for_games(sport_games): raw_events.extend(fetcher(sport,date))
    events=deduplicate_provider_events(raw_events)
    summary = dict.fromkeys(SUMMARY_COUNTERS, 0)
    summary.update(unresolved_checked=len(unresolved), recent_rechecked=len(recent),
                   provider_events_fetched=len(events), by_sport=_empty_sport_summary(), collisions={})
    by_sport=summary["by_sport"]
    for game in unresolved: by_sport[game["sport"]]["unresolved_checked"]+=1
    for game in recent: by_sport[game["sport"]]["recent_rechecked"]+=1
    for event in events: by_sport[event["sport"]]["provider_events_fetched"]+=1
    finals = []
    claims: dict[str, set[str]] = {}
    for game, is_recent in [(game,False) for game in unresolved]+[(game,True) for game in recent]:
        match=match_stored_game(game,events); state=match["status"]
        if state!="matched":
            for event_id in match.get("possible_finals", ()):
                claims.setdefault(event_id, set()).add(game["game_key"])
            summary[f"{state}_skipped"]+=1
            by_sport[game["sport"]][f"{state}_skipped"]+=1
            continue
        event=match["event"]
        if event["status"]!="final":
            summary["not_final_skipped"]+=1
            by_sport[game["sport"]]["not_final_skipped"]+=1
            continue
        finals.append((game, is_recent, event))
        if game["sport"] == "NCAAB":
            claims.setdefault(event["external_event_id"], set()).add(game["game_key"])

    # Resolve all claims before the first write. Neither kickoff proximity nor
    # iteration order establishes ownership of a shared ESPN final.
    if claims and unresolved_lookback_days is not None:
        _check_window_edge(store, claims, finals, now - timedelta(days=unresolved_lookback_days))
    owners = store.result_event_owners("NCAAB", claims) if claims else {}
    for event_id, keys in claims.items():
        existing = owners.get(event_id, set())
        if len(keys | existing) > 1:
            summary["collisions"][event_id] = {"candidates": sorted(keys), "owners": sorted(existing)}

    for game, is_recent, event in finals:
        event_id = event["external_event_id"]
        if (game["sport"] == "NCAAB" and event_id in summary["collisions"]
                and owners.get(event_id) != {game["game_key"]}):
            summary["collision_skipped"] += 1
            by_sport["NCAAB"]["collision_skipped"] += 1
            continue
        summary["matched_finals"]+=1
        by_sport[game["sport"]]["matched_finals"]+=1
        changed=is_recent and (game["away_score"]!=event["away_score"] or game["home_score"]!=event["home_score"])
        store.record_game_result(game["sport"],game["matchup"],game["event_start_utc"],event["away_score"],event["home_score"],result_source="espn_scoreboard",external_event_id=event["external_event_id"],source_status=event["source_status"])
        if is_recent:
            if changed:
                summary["corrected_results_updated"]+=1
                by_sport[game["sport"]]["corrected_results_updated"]+=1
        else: summary["new_results_recorded"]+=1
        if not is_recent: by_sport[game["sport"]]["new_results_recorded"]+=1
    return summary

def format_summary(summary: dict[str,Any]) -> str:
    aggregate=(f"Checked {summary['unresolved_checked']} unresolved games.",f"Rechecked {summary['recent_rechecked']} recent results.",f"Fetched {summary['provider_events_fetched']} ESPN events.",f"Matched {summary['matched_finals']} final games.",f"Recorded {summary['new_results_recorded']} new results.",f"Updated {summary['corrected_results_updated']} corrected results.",f"Skipped {summary['not_final_skipped']} not final.",f"Skipped {summary['unmatched_skipped']} unmatched.",f"Skipped {summary['ambiguous_skipped']} ambiguous.",f"Skipped {summary['incomplete_identity_skipped']} incomplete identity.")
    by_sport=summary.get("by_sport",_empty_sport_summary())
    per_sport=["Per-sport settlement:"]
    for sport in SUPPORTED_SPORTS:
        counts=by_sport.get(sport,{counter:0 for counter in SUMMARY_COUNTERS})
        per_sport.append(f"{sport}: unresolved={counts['unresolved_checked']} recent={counts['recent_rechecked']} events={counts['provider_events_fetched']} finals={counts['matched_finals']} new={counts['new_results_recorded']} corrected={counts['corrected_results_updated']} not_final={counts['not_final_skipped']} unmatched={counts['unmatched_skipped']} ambiguous={counts['ambiguous_skipped']} incomplete_identity={counts['incomplete_identity_skipped']}")
    for event_id, keys in sorted(summary.get("collisions", {}).items()):
        per_sport.append(f"NCAAB collision for review: ESPN {event_id} "
                         f"candidate_keys={keys['candidates']} existing_keys={keys['owners']}")
    if summary.get("collision_skipped"):
        per_sport.append(f"Skipped {summary['collision_skipped']} NCAAB event ownership collisions.")
    return "\n".join((*aggregate,*per_sport))

def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser=argparse.ArgumentParser(description="Settle Sharp Signal results for all supported scanner sports.")
    parser.add_argument("--backfill-days",type=int,metavar="DAYS",help="Expand unresolved-game discovery beyond the routine 14-day window.")
    args=parser.parse_args(argv)
    if args.backfill_days is not None and args.backfill_days <= 0: parser.error("--backfill-days must be a positive integer")
    return args

def main(argv: Iterable[str] | None = None) -> None:
    args=parse_args(argv)
    clear_run_fetch_cache()
    lookback=args.backfill_days if args.backfill_days is not None else ROUTINE_LOOKBACK_DAYS
    print(format_summary(collect_results(HistoryStore(production=True),unresolved_lookback_days=lookback)))

if __name__ == "__main__":
    main()
