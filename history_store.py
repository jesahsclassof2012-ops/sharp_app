"""Leakage-safe persistent storage and baseline analytics for Sharp Signal."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional


def normalize_utc(value: Any) -> str:
    if not value:
        raise ValueError("event_start_utc is required")
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("event_start_utc must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _key(*parts: str) -> str:
    return hashlib.sha256("|".join(part.strip().lower() for part in parts).encode()).hexdigest()


def game_key(sport: str, matchup: str, event_start_utc: Any) -> str:
    return _key(str(sport), str(matchup), normalize_utc(event_start_utc))


def signal_key(game: str, market: str, selection: str) -> str:
    return _key(game, str(market), str(selection))


def event_key(sport: str, matchup: str, event_start_utc: Any, market: str, selection: str) -> str:
    """Backward-compatible alias for the deterministic signal identity."""
    return signal_key(game_key(sport, matchup, event_start_utc), market, selection)


def line_value(value: Optional[str]) -> Optional[float]:
    if not value or value == "N/A":
        return None
    text = str(value).upper().replace("PICK'EM", "0").replace("PICK", "0").replace("PK", "0")
    found = re.search(r"(?:[OU])?([+-]?\d+(?:\.\d+)?)", text)
    return float(found.group(1)) if found else None


def implied_probability(odds: Optional[int]) -> Optional[float]:
    return None if odds in (None, 0) else 100 / (odds + 100) if odds > 0 else abs(odds) / (abs(odds) + 100)


def american_profit(odds: int, stake: float = 1.0) -> float:
    return stake * odds / 100 if odds > 0 else stake * 100 / abs(odds)


def settle_selection(market: str, side: str, line: Optional[float], away_score: int, home_score: int) -> str:
    side = side.lower()
    if market == "Moneyline":
        if side not in {"away", "home"}: raise ValueError("Moneyline settlement requires away or home side")
        value = away_score - home_score if side == "away" else home_score - away_score
    elif market == "Spread":
        if line is None: raise ValueError("Spread settlement requires captured line")
        if side not in {"away", "home"}: raise ValueError("Spread settlement requires away or home side")
        value = away_score - home_score + line if side == "away" else home_score - away_score + line
    elif market == "Total":
        if line is None: raise ValueError("Total settlement requires captured line")
        if side not in {"over", "under"}: raise ValueError("Total settlement requires over or under side")
        value = away_score + home_score - line if side == "over" else line - away_score - home_score
    else: raise ValueError(f"Unsupported market: {market}")
    return "win" if value > 0 else "loss" if value < 0 else "push"


def calculate_clv(market: str, side: str, entry_line: Optional[float], closing_line: Optional[float], entry_price: Optional[int], closing_price: Optional[int]) -> Optional[float]:
    """Positive means entry was better for the bettor than the pregame close."""
    if market == "Moneyline":
        entry, close = implied_probability(entry_price), implied_probability(closing_price)
        return None if entry is None or close is None else close - entry
    if entry_line is None or closing_line is None: return None
    if market == "Spread": return entry_line - closing_line
    if market == "Total" and side.lower() == "over": return closing_line - entry_line
    if market == "Total" and side.lower() == "under": return entry_line - closing_line
    return None


def gap_bucket(value: Optional[float]) -> str:
    if value is None: return "missing"
    for low, high, label in ((0,5,"0-5"),(5,10,"5-10"),(10,15,"10-15"),(15,20,"15-20"),(20,30,"20-30")):
        if low <= value < high: return label
    return "30+" if value >= 30 else "negative"


def ticket_bucket(value: Optional[float]) -> str:
    if value is None: return "missing"
    return "0-25" if value < 25 else "25-50" if value < 50 else "50-75" if value < 75 else "75-100"


def price_bucket(value: Optional[int]) -> str:
    if value is None: return "missing"
    return "plus-money" if value > 0 else "-110 to -100" if value >= -110 else "-150 to -111" if value >= -150 else "-151 or shorter"


def is_valid_pregame(row: dict[str, Any], at: Optional[datetime] = None) -> bool:
    try:
        observed = datetime.fromisoformat(str(row["observed_at_utc"]).replace("Z", "+00:00"))
        start = datetime.fromisoformat(normalize_utc(row["event_start_utc"]).replace("Z", "+00:00"))
        return observed < start and (at is None or observed <= at)
    except (KeyError, ValueError, TypeError): return False


def baseline_eligible(row: dict[str, Any]) -> bool:
    if not executable_pregame(row): return False
    if row.get("money_minus_bets_gap") is None or row["money_minus_bets_gap"] <= 0: return False
    return True


def executable_pregame(row: dict[str, Any]) -> bool:
    """A quote eligible to serve as a genuine pregame entry or closing quote."""
    if not is_valid_pregame(row) or row.get("data_quality") != "OK" or row.get("best_price") is None: return False
    return row.get("market") == "Moneyline" or line_value(row.get("best_line")) is not None


class HistoryStore:
    # SQLite has a conservative bound on SQL parameters.  Chunking exact keys
    # retains bounded query behavior without falling back to one query/signal.
    SIGNAL_QUERY_CHUNK_SIZE = 500

    def __init__(self, database_url: Optional[str] = None, production: bool = False):
        self.database_url = database_url or os.getenv("DATABASE_URL")
        self.is_postgres = bool(self.database_url and self.database_url.startswith(("postgres://", "postgresql://")))
        if production and not self.database_url: raise RuntimeError("DATABASE_URL is required for production history")
        if production and not self.is_postgres: raise RuntimeError("Production history requires a PostgreSQL DATABASE_URL")
        if self.is_postgres:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as exc: raise RuntimeError("DATABASE_URL requires psycopg") from exc
            self.connection = psycopg.connect(self.database_url, row_factory=dict_row)
        else:
            path = self.database_url.removeprefix("sqlite:///") if self.database_url and self.database_url.startswith("sqlite:///") else "sharp_signal_history.db"
            if path != ":memory:": Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(path); self.connection.row_factory = sqlite3.Row
            # SQLite equivalent of PostgreSQL's single-match regexp_replace.
            self.connection.create_function(
                "regexp_replace", 3,
                lambda value, pattern, replacement: re.sub(pattern, replacement, value, count=1),
            )
        self.initialize()

    @property
    def p(self) -> str: return "%s" if self.is_postgres else "?"
    def execute(self, sql: str, values: Iterable[Any] = ()): return self.connection.execute(sql.replace("?", "%s") if self.is_postgres else sql, tuple(values))
    def rows(self, cursor) -> list[dict[str, Any]]: return [dict(row) for row in cursor.fetchall()]

    def result_columns(self) -> set[str]:
        if self.is_postgres:
            return {row["column_name"] for row in self.rows(self.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='results'"))}
        return {row["name"] for row in self.rows(self.execute("PRAGMA table_info(results)"))}

    def ensure_result_provenance_columns(self) -> None:
        """Idempotently add only missing columns; real ALTER failures propagate."""
        existing = self.result_columns()
        for column, definition in (("result_source","TEXT"),("external_event_id","TEXT"),("source_status","TEXT"),("result_fetched_at_utc","TEXT")):
            if column not in existing:
                self.execute(f"ALTER TABLE results ADD COLUMN {column} {definition}")
                existing.add(column)

    def initialize(self) -> None:
        ident = "BIGSERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        self.execute(f"CREATE TABLE IF NOT EXISTS snapshots (id {ident}, game_key TEXT NOT NULL, signal_key TEXT NOT NULL, observed_at_utc TEXT NOT NULL, sport TEXT NOT NULL, matchup TEXT NOT NULL, event_start_utc TEXT NOT NULL, market TEXT NOT NULL, selection TEXT NOT NULL, selection_side TEXT, split_line TEXT, bets_pct REAL, money_pct REAL, money_minus_bets_gap REAL, best_line TEXT, best_price INTEGER, break_even_pct REAL, data_quality TEXT, line_vs_split TEXT, UNIQUE(signal_key,observed_at_utc))")
        # UNIQUE(signal_key, observed_at_utc) also indexes the live movement lookup.
        self.execute(f"CREATE TABLE IF NOT EXISTS results (id {ident}, game_key TEXT NOT NULL UNIQUE, sport TEXT NOT NULL, matchup TEXT NOT NULL, event_start_utc TEXT NOT NULL, away_score INTEGER NOT NULL, home_score INTEGER NOT NULL, settled_at_utc TEXT NOT NULL)")
        self.ensure_result_provenance_columns()
        self.connection.commit()

    def insert_snapshot(self, item: dict[str, Any]) -> bool:
        if not is_valid_pregame(item): return False
        start = normalize_utc(item["event_start_utc"]); game = game_key(item["sport"], item["matchup"], start); signal = signal_key(game,item["market"],item["selection"])
        fields = "game_key,signal_key,observed_at_utc,sport,matchup,event_start_utc,market,selection,selection_side,split_line,bets_pct,money_pct,money_minus_bets_gap,best_line,best_price,break_even_pct,data_quality,line_vs_split".split(",")
        values = [game,signal,item["observed_at_utc"],item["sport"],item["matchup"],start] + [item.get(name) for name in fields[6:]]
        cur=self.execute(f"INSERT INTO snapshots ({','.join(fields)}) VALUES ({','.join([self.p]*len(fields))}) ON CONFLICT(signal_key,observed_at_utc) DO NOTHING",values); self.connection.commit(); return cur.rowcount > 0
    def insert_snapshots(self, items: Iterable[dict[str, Any]]) -> int:
        """Commit snapshots independently and retain safe context if one fails."""
        inserted = 0
        for item in items:
            try:
                inserted += self.insert_snapshot(item)
            except Exception as exc:
                numeric_types = {
                    field: type(item.get(field)).__name__
                    for field in ("bets_pct", "money_pct", "money_minus_bets_gap", "best_price", "break_even_pct")
                    if item.get(field) is not None
                }
                raise RuntimeError(
                    "Snapshot insert failed "
                    f"sport={item.get('sport')} matchup={item.get('matchup')} "
                    f"market={item.get('market')} selection={item.get('selection')} "
                    f"numeric_types={numeric_types}"
                ) from exc
        return inserted
    def record_game_result(self, sport:str, matchup:str, event_start_utc:Any, away_score:int, home_score:int, settled_at_utc:Optional[str]=None, result_source=None, external_event_id=None, source_status=None) -> None:
        start=normalize_utc(event_start_utc); game=game_key(sport,matchup,start)
        fetched_at=normalize_utc(datetime.now(timezone.utc)); settled=normalize_utc(settled_at_utc or fetched_at)
        self.execute(f"INSERT INTO results (game_key,sport,matchup,event_start_utc,away_score,home_score,settled_at_utc,result_source,external_event_id,source_status,result_fetched_at_utc) VALUES ({','.join([self.p]*11)}) ON CONFLICT(game_key) DO UPDATE SET away_score=excluded.away_score,home_score=excluded.home_score,result_source=COALESCE(excluded.result_source,results.result_source),external_event_id=COALESCE(excluded.external_event_id,results.external_event_id),source_status=COALESCE(excluded.source_status,results.source_status),result_fetched_at_utc=excluded.result_fetched_at_utc",(game,sport,matchup,start,away_score,home_score,settled,result_source,external_event_id,source_status,fetched_at)); self.connection.commit()
    def snapshots(self, sport: Optional[str] = None) -> list[dict[str,Any]]:
        """Return snapshots for exports and legacy callers, optionally sport-scoped."""
        if sport is None:
            return self.rows(self.execute("SELECT * FROM snapshots ORDER BY observed_at_utc"))
        return self.rows(self.execute(f"SELECT * FROM snapshots WHERE sport={self.p} ORDER BY observed_at_utc", (sport,)))

    def results(self) -> list[dict[str,Any]]: return self.rows(self.execute("SELECT * FROM results"))

    def snapshot_count(self, sport: Optional[str] = None) -> int:
        """Count stored observations without materializing snapshot export rows."""
        if sport is None:
            row = self.rows(self.execute("SELECT COUNT(*) AS snapshot_count FROM snapshots"))[0]
        else:
            row = self.rows(self.execute(f"SELECT COUNT(*) AS snapshot_count FROM snapshots WHERE sport={self.p}", (sport,)))[0]
        return int(row["snapshot_count"])

    def history_sports(self) -> list[str]:
        """Return stored sport values without reading the whole snapshots table."""
        return [row["sport"] for row in self.rows(self.execute("SELECT DISTINCT sport FROM snapshots WHERE sport IS NOT NULL ORDER BY sport"))]

    def _rows_for_exact_keys(self, table: str, key_column: str, keys: Iterable[str], columns: str, where: str = "", values: Iterable[Any] = ()) -> list[dict[str, Any]]:
        """Read exact-key rows in safe batches for both SQLite and PostgreSQL."""
        unique_keys = tuple(dict.fromkeys(keys))
        if not unique_keys:
            return []
        output: list[dict[str, Any]] = []
        for offset in range(0, len(unique_keys), self.SIGNAL_QUERY_CHUNK_SIZE):
            chunk = unique_keys[offset:offset + self.SIGNAL_QUERY_CHUNK_SIZE]
            conditions = [f"{key_column} IN ({','.join([self.p] * len(chunk))})"]
            if where:
                conditions.append(where)
            sql = f"SELECT {columns} FROM {table} WHERE {' AND '.join(conditions)}"
            output.extend(self.rows(self.execute(sql, (*chunk, *values))))
        return output

    def _baseline_candidates(self) -> list[dict[str, Any]]:
        """Fetch only unambiguous baseline candidates; Python keeps line validation exact."""
        observed = self._timestamp_sql("observed_at_utc")
        start = self._timestamp_sql("event_start_utc")
        sql = f"""SELECT * FROM snapshots
            WHERE {observed} < {start}
              AND data_quality='OK'
              AND best_price IS NOT NULL
              AND money_minus_bets_gap > 0
            ORDER BY observed_at_utc, signal_key"""
        return self.rows(self.execute(sql))

    def _closing_candidates(self, signal_keys: Iterable[str]) -> list[dict[str, Any]]:
        """Fetch narrowed closing candidates for many exact baseline signals at once."""
        observed = self._timestamp_sql("observed_at_utc")
        start = self._timestamp_sql("event_start_utc")
        rows = self._rows_for_exact_keys(
            "snapshots", "signal_key", signal_keys,
            "signal_key,observed_at_utc,event_start_utc,market,data_quality,best_line,best_price",
            f"{observed} < {start} AND data_quality='OK' AND best_price IS NOT NULL",
        )
        return sorted(rows, key=lambda row: (str(row["signal_key"]), str(row["observed_at_utc"])))

    def _results_for_games(self, game_keys: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Return result evidence for the exact games represented by baseline entries."""
        rows = self._rows_for_exact_keys(
            "results", "game_key", game_keys,
            "game_key,away_score,home_score,result_source,external_event_id,source_status,settled_at_utc,result_fetched_at_utc",
        )
        return {row["game_key"]: row for row in rows}

    def movement_snapshots(self, signal_keys: Iterable[str], lower_bound: Any, upper_bound: Any) -> list[dict[str, Any]]:
        """Return bounded, pregame split candidates for many exact signals.

        Callers choose the final row per live signal.  Keeping this to one
        parameterized query avoids both full-table history reads and N+1 calls.
        """
        keys = tuple(dict.fromkeys(signal_keys))
        if not keys:
            return []
        lower, upper = normalize_utc(lower_bound), normalize_utc(upper_bound)
        observed = self._timestamp_sql("observed_at_utc")
        start = self._timestamp_sql("event_start_utc")
        sql = f"""SELECT signal_key, observed_at_utc, event_start_utc, money_minus_bets_gap
            FROM snapshots
            WHERE signal_key IN ({','.join([self.p] * len(keys))})
              AND {observed} >= {self._timestamp_sql(self.p)}
              AND {observed} <= {self._timestamp_sql(self.p)}
              AND {observed} < {start}
            ORDER BY signal_key, observed_at_utc"""
        return self.rows(self.execute(sql, (*keys, lower, upper)))

    def first_seen_for_signals(self, signal_keys: Iterable[str]) -> dict[str, Any]:
        """Return the earliest stored pregame observation for each exact signal."""
        keys = tuple(dict.fromkeys(signal_keys))
        if not keys:
            return {}
        observed = self._timestamp_sql("observed_at_utc")
        start = self._timestamp_sql("event_start_utc")
        sql = f"""SELECT signal_key, MIN({observed}) AS first_seen_utc
            FROM snapshots
            WHERE signal_key IN ({','.join([self.p] * len(keys))})
              AND {observed} < {start}
            GROUP BY signal_key"""
        return {row["signal_key"]: row["first_seen_utc"] for row in self.rows(self.execute(sql, keys))}
    def unresolved_games(self, now=None, sports: Optional[Iterable[str]]=None, lookback_days: Optional[int]=None) -> list[dict[str,Any]]:
        boundary=normalize_utc(now or datetime.now(timezone.utc)); values=[]; conditions=["r.game_key IS NULL",f"{self._timestamp_sql('s.event_start_utc')} < {self._timestamp_sql(self.p)}"]
        values.append(boundary)
        if lookback_days is not None:
            if lookback_days < 0: raise ValueError("lookback_days must be non-negative")
            values.append(normalize_utc((now or datetime.now(timezone.utc))-timedelta(days=lookback_days)))
            conditions.append(f"{self._timestamp_sql('s.event_start_utc')} >= {self._timestamp_sql(self.p)}")
        if sports is not None:
            sports=tuple(sports)
            if not sports: return []
            conditions.append(f"s.sport IN ({','.join([self.p]*len(sports))})"); values.extend(sports)
        sql = self._game_identity_query(f"""
            SELECT DISTINCT s.game_key, s.sport, s.matchup, s.event_start_utc
            FROM snapshots s LEFT JOIN results r ON r.game_key = s.game_key
            WHERE {" AND ".join(conditions)}
        """)
        return self.rows(self.execute(sql,values))
    def recently_settled_games(self, now=None, correction_hours=48, sports: Optional[Iterable[str]]=None) -> list[dict[str,Any]]:
        reference=now or datetime.now(timezone.utc); cutoff=normalize_utc(reference-timedelta(hours=correction_hours)); values=[cutoff]
        conditions=[f"{self._timestamp_sql('r.settled_at_utc')} >= {self._timestamp_sql(self.p)}"]
        if sports is not None:
            sports=tuple(sports)
            if not sports: return []
            conditions.append(f"r.sport IN ({','.join([self.p]*len(sports))})"); values.extend(sports)
        sql = self._game_identity_query(f"""
            SELECT r.* FROM results r WHERE {" AND ".join(conditions)}
        """)
        return self.rows(self.execute(sql,values))

    def result_event_owners(self, sport: str, event_ids: Iterable[str]) -> dict[str, set[str]]:
        """Check every existing binding, including results outside the correction window."""
        owners: dict[str, set[str]] = {}
        for row in self._rows_for_exact_keys(
            "results", "external_event_id", event_ids, "game_key,external_event_id",
            f"sport={self.p}", (sport,),
        ):
            owners.setdefault(row["external_event_id"], set()).add(row["game_key"])
        return owners

    def _timestamp_sql(self, expression: str) -> str:
        """Portable UTC TEXT comparison, including existing Z/+00:00 records."""
        return f"({expression})::timestamptz" if self.is_postgres else f"datetime({expression})"

    def _game_identity_query(self, candidates_sql: str) -> str:
        """Restrict aggregation by eligible key, retaining all historical identity conflicts."""
        # The signed spread may be on a separate line. Keep school qualifiers like (OH).
        # Use {0,1} instead of '?' (the portable SQL parameter marker).
        line_suffix = r"\s+[(][+-][0-9]+([.][0-9]+){0,1}[)]\s*$"
        return f"""WITH candidates AS ({candidates_sql}), labels AS (
            SELECT game_key, selection_side,
                   CASE WHEN market='Total' THEN NULL
                        WHEN sport='NCAAB' AND selection IS NOT NULL
                        THEN regexp_replace(selection, '{line_suffix}', '')
                        ELSE selection END AS team
            FROM snapshots
            WHERE game_key IN (SELECT game_key FROM candidates)
        ), team_identity AS (
            SELECT game_key,
              CASE WHEN COUNT(DISTINCT CASE WHEN selection_side='away' THEN team END)=1
                   THEN MIN(CASE WHEN selection_side='away' THEN team END) END AS away_team,
              CASE WHEN COUNT(DISTINCT CASE WHEN selection_side='home' THEN team END)=1
                   THEN MIN(CASE WHEN selection_side='home' THEN team END) END AS home_team
            FROM labels
            GROUP BY game_key
        )
        SELECT c.*, i.away_team, i.home_team
        FROM candidates c JOIN team_identity i ON i.game_key = c.game_key"""
    def signal_snapshots(self, signal:str) -> list[dict[str,Any]]: return [x for x in self.snapshots() if x["signal_key"]==signal and is_valid_pregame(x)]
    def first_current_close(self, signal:str, at:Optional[datetime]=None) -> dict[str,Optional[dict[str,Any]]]:
        rows=self.signal_snapshots(signal); current=[x for x in rows if is_valid_pregame(x,at)]; quotes=[x for x in rows if executable_pregame(x)]
        return {"first": min(rows,key=lambda x:x["observed_at_utc"]) if rows else None,"current":max(current,key=lambda x:x["observed_at_utc"]) if current else None,"close":max(quotes,key=lambda x:x["observed_at_utc"]) if quotes else None}
    def baseline_entries(self) -> list[dict[str,Any]]:
        groups={}
        for row in self.snapshots():
            if baseline_eligible(row): groups.setdefault(row["signal_key"],[]).append(row)
        return [min(rows,key=lambda x:x["observed_at_utc"]) for rows in groups.values()]
    def analytics_rows(self) -> list[dict[str,Any]]:
        # The legacy helpers above intentionally remain available to callers,
        # but analytics uses bounded, batched reads: candidates, results, and
        # exact-signal closing candidates.  It must never rescan snapshots per
        # settled entry.
        grouped: dict[str, dict[str, Any]] = {}
        for candidate in self._baseline_candidates():
            if baseline_eligible(candidate):
                grouped.setdefault(candidate["signal_key"], candidate)
        entries = list(grouped.values())
        scores = self._results_for_games(entry["game_key"] for entry in entries)
        entries = [entry for entry in entries if entry["game_key"] in scores]
        close_candidates: dict[str, list[dict[str, Any]]] = {}
        for candidate in self._closing_candidates(entry["signal_key"] for entry in entries):
            if executable_pregame(candidate):
                close_candidates.setdefault(candidate["signal_key"], []).append(candidate)
        closes = {
            signal: max(candidates, key=lambda candidate: candidate["observed_at_utc"])
            for signal, candidates in close_candidates.items()
        }
        output=[]
        for entry in entries:
            result=scores.get(entry["game_key"])
            close=closes.get(entry["signal_key"])
            row=dict(entry)
            row.update({key: result.get(key) for key in (
                "away_score", "home_score", "result_source", "external_event_id",
                "source_status", "settled_at_utc", "result_fetched_at_utc",
            )})
            try:
                row["bet_result"]=settle_selection(row["market"],row.get("selection_side") or "",line_value(row.get("best_line")),result["away_score"],result["home_score"])
            except ValueError as exc:
                # A malformed historical row remains inspectable but cannot affect
                # settled counts, units, ROI, or CLV.
                row["bet_result"] = "invalid"
                row["settlement_error"] = str(exc)
            if close and close["observed_at_utc"] > entry["observed_at_utc"]:
                row.update({
                    "closing_line": close.get("best_line"),
                    "closing_price": close.get("best_price"),
                    "closing_observed_at_utc": close.get("observed_at_utc"),
                })
                row["clv"]=calculate_clv(row["market"],row.get("selection_side") or "",line_value(row.get("best_line")),line_value(close.get("best_line")),row.get("best_price"),close.get("best_price")) if row["bet_result"] != "invalid" else None
            else:
                row.update({"closing_line": None, "closing_price": None, "closing_observed_at_utc": None, "clv": None})
            output.append(row)
        return output


def performance(rows: Iterable[dict[str,Any]]) -> dict[str,Any]:
    source = [row for row in rows if row.get("best_price") is not None]
    data = [row for row in source if row.get("bet_result") in {"win", "loss", "push"}]
    invalid_results = len(source) - len(data)
    wins=sum(x["bet_result"]=="win" for x in data); losses=sum(x["bet_result"]=="loss" for x in data); pushes=sum(x["bet_result"]=="push" for x in data)
    units=sum(american_profit(x["best_price"]) if x["bet_result"]=="win" else -1 if x["bet_result"]=="loss" else 0 for x in data)
    graded=wins+losses; clv=[x["clv"] for x in data if x.get("clv") is not None]; bre=[x["break_even_pct"] for x in data if x.get("break_even_pct") is not None]
    # Composition is determined from every valid settled row, even when a
    # particular signal lacks a later closing quote and therefore has no CLV.
    clv_markets={x.get("market") for x in data}
    return {"settled":len(data),"invalid_results":invalid_results,"wins":wins,"losses":losses,"pushes":pushes,"win_rate":wins/graded if graded else None,"units":units,"roi":units/len(data) if data else None,"average_break_even_pct":sum(bre)/len(bre) if bre else None,"average_clv":sum(clv)/len(clv) if clv and len(clv_markets)==1 else None,"clv_market":next(iter(clv_markets)) if len(clv_markets)==1 else None,"positive_clv_rate":sum(x>0 for x in clv)/len(clv) if clv else None}


def bucket_performance(rows: Iterable[dict[str,Any]], field:str="money_minus_bets_gap") -> dict[str,dict[str,Any]]:
    groups={}
    for row in rows:
        key=gap_bucket(row.get(field)) if field=="money_minus_bets_gap" else ticket_bucket(row.get(field)) if field=="bets_pct" else price_bucket(row.get(field)) if field=="best_price" else line_vs_split_bucket(row.get(field)) if field=="line_vs_split" else str(row.get(field,"missing")); groups.setdefault(key,[]).append(row)
    return {key:performance(value) for key,value in groups.items()}


def line_vs_split_bucket(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("better"): return "bettor-favorable"
    if text.startswith("worse"): return "bettor-unfavorable"
    if text.startswith("same") or text.startswith("no material movement"): return "same"
    return "not-applicable"
