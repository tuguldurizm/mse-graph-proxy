"""The state registry's own open data (opendata.burtgel.gov.mn) as the registry source.

The General Authority for State Registration (Улсын бүртгэлийн ерөнхий газар, УБЕГ) publishes
the legal-entity register as open data: a JSON API in the Beneficial Ownership Data Standard
(BODS 0.4), licensed CC BY 4.0, imported from the register every day. Open Data Lab
(opendatalab.py) mirrors the same register as HTML pages; this is the register itself, with
more in it:

* `GET /api/v1/entity?id=<register no>`: the entity (name, numbers, legal form, founding and
  dissolution dates, status), its activities, addresses, branches, bans, reorganisations, and
  every relationship: founders, shareholders and members, the governing body (board), the
  executive and the beneficial-owner chain, each with its party (a person's pseudonymous id,
  or an entity's register number), status and start / end dates. Ended relationships stay
  (`recordStatus: closed`). `holdings` lists what the entity itself owns. No percentages.
* `GET /api/v1/person?id=mn-person-<pseudonymId>`: a person (the register number is replaced
  by a stable hash, `pseudonymId`) and every entity they are linked to. One request gives all
  of a person's holdings, and namesakes are told apart: holder_search.py's name search is no
  longer needed for people the register has given an id.

Each read company is a complete snapshot of its registry owners, officers and beneficial
owners (like an Open Data Lab page), sourced `https://opendata.burtgel.gov.mn/entity?id=<reg>`,
the page a person opens. `graph.registry_handover` then hands the company's edges that an Open
Data Lab page still owns over to it (or closes, quietly, the ones it no longer shows), so the
register has one voice in the graph. Open Data Lab is still read for what only its pages have:
officials' declarations, licences and tenders (officials.py; `opendatalab.registry_dataset(...,
lists_only=True)`).

Requests: one at a time, BURTGEL_DELAY (1.5 s) apart: the anonymous tier allows about 60 a minute. A 429 waits a minute (Retry-After) and
tries again; a 402 means the anonymous tier refused and an API key is needed (BURTGEL_API_KEY,
sent as X-Api-Key, granted only by the portal's admin). Credit: Улсын бүртгэлийн ерөнхий газар,
opendata.burtgel.gov.mn, CC BY 4.0.

    python -m mse_graph.cli odl-enrich --source burtgel      (README, section 3)
"""
from __future__ import annotations

import logging
import os
import re
import time

from .models import BeneficialOwner, CompanyFacts, Dataset, Position, Shareholding
from .normalize import clean, is_aggregate

log = logging.getLogger(__name__)

HOST = "opendata.burtgel.gov.mn"
SOURCE_FAMILY = "burtgel.gov.mn"          # graph.fact_source / provenance: the registry, as the state publishes it
LICENSE = "CC BY 4.0"
CREDIT = "Улсын бүртгэлийн ерөнхий газар (opendata.burtgel.gov.mn), CC BY 4.0"
PERSON_PREFIX = "mn-person-"
ENTITY_PREFIX = "mn-le-"

ACTIVE = "Идэвхтэй"
SHAREHOLDER, FOUNDER, BOARD, EXECUTIVE, BENEFICIAL = (
    "shareholderOrMember", "founder", "governingBody", "executive", "beneficialOwner")
_STATE_NAMES = {"өмч төр", "төр өмч", "төр", "төрийн өмч"}
_PUBLIC_RE = re.compile(r"(?<!\w)олон\s+нийт(?!\w)", re.I)        # "Хувьцаа Олон Нийт": the free float
_LEADING_JUNK_RE = re.compile(r"^[\s.,;:/\\-]+")
_BOARD_TITLE_RE = re.compile(r"туз|төлөөлөн\s+удирдах|удирдах\s+зөвлөл|хяналтын\s+зөвлөл", re.I)
_CLOSED_STATUS_RE = re.compile(r"хасагдсан|татан\s+буу|татан\s+буулга|нэгдсэн|нийлсэн|хуваагдсан|тусгаарласан", re.I)
REGISTER_NO_RE = re.compile(r"^\d{6,8}$")


def base_url() -> str:
    return (os.getenv("BURTGEL_BASE_URL") or "https://" + HOST).rstrip("/")


def entity_url(reg_no: str) -> str:
    """The register's page of an entity: the `source` of everything read from it."""
    return f"{base_url()}/entity?id={re.sub(r'[^0-9]', '', reg_no or '')}"


def person_url(pseudonym_id: str) -> str:
    return f"{base_url()}/person?id={PERSON_PREFIX}{pseudonym_id_of(pseudonym_id)}"


def pseudonym_id_of(party: str | None) -> str:
    """"mn-person-<hash>" or "<hash>" -> "<hash>"; "" for anything else."""
    p = (party or "").strip()
    p = p[len(PERSON_PREFIX):] if p.startswith(PERSON_PREFIX) else p
    return p if re.fullmatch(r"[0-9a-f]{16,128}", p) else ""


def is_burtgel(source: str | None) -> bool:
    return SOURCE_FAMILY in (source or "")


# ---- the client -------------------------------------------------------------------------------

class Client:
    """JSON requests to the portal, one at a time and `delay` seconds apart. `get(path, params)`
    returns the decoded answer or None; `last_status` / `last_error` say why not. Never logs or
    returns the API key."""

    def __init__(self, delay: float | None = None, api_key: str | None = None, timeout: float = 60,
                 max_429: int = 3, session=None, sleep=time.sleep, clock=time.monotonic):
        import httpx

        self.delay = float(os.getenv("BURTGEL_DELAY", "1.5")) if delay is None else delay
        self.timeout, self.max_429 = timeout, max_429
        # httpx honours HTTPS_PROXY (a cloud session's agent proxy) and verifies TLS
        self.session = session or httpx.Client(follow_redirects=True)
        self.session.headers.update({"Accept": "application/json", "User-Agent": "mse-graph open-data client"})
        key = os.getenv("BURTGEL_API_KEY", "") if api_key is None else api_key
        if key:
            self.session.headers["X-Api-Key"] = key
        self.keyed = bool(key)
        self._sleep, self._clock = sleep, clock
        self._last = float("-inf")
        self.requests = 0
        self.last_status: int | None = None
        self.last_error = ""
        self.quota: dict = {}

    def _wait(self) -> None:
        gap = self._clock() - self._last
        if gap < self.delay:
            self._sleep(self.delay - gap)
        self._last = self._clock()

    def get(self, path: str, params: dict | None = None):
        url = base_url() + path
        self.last_error, self.last_status = "", None
        for attempt in range(self.max_429 + 2):
            self._wait()
            self.requests += 1
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
            except Exception as exc:              # a reset connection, a timeout: once more, then give up
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                if attempt == 0:
                    self._sleep(5)
                    continue
                return None
            self.last_status = r.status_code
            used, limit = r.headers.get("X-Quota-Used"), r.headers.get("X-Quota-Limit")
            if used or limit:
                self.quota = {"used": used, "limit": limit}
            if r.status_code == 429 and attempt < self.max_429:
                wait = _retry_after(r.headers.get("Retry-After"))
                log.warning("BURTGEL %s: 429 too many requests, waiting %d s", path, wait)
                self._sleep(wait)
                continue
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    self.last_error = f"HTTP 200 but not JSON ({r.headers.get('content-type', '?')})"
                    return None
            self.last_error = {402: "HTTP 402: the anonymous tier refused; an API key (BURTGEL_API_KEY) is needed",
                               401: "HTTP 401: the API key was refused",
                               404: "HTTP 404: not found",
                               429: "HTTP 429: rate limit or monthly quota used up"}.get(
                r.status_code, f"HTTP {r.status_code}")
            return None
        return None


def _retry_after(value: str | None) -> int:
    try:
        return max(5, min(300, int(value or 60)))
    except ValueError:
        return 60


def reachable(client: Client | None = None) -> tuple[bool, str]:
    """Whether the portal answers (`/api/v1/stats`): (ok, what it said or why not)."""
    client = client or Client(delay=0)
    data = client.get("/api/v1/stats")
    if not isinstance(data, dict) or "counts" not in data:
        return False, client.last_error or "no answer"
    return True, f"data of {data.get('importedAt', '?')}, {data['counts'].get('entities', '?')} entities"


# ---- one entity ---------------------------------------------------------------------------------

def _digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def _date(s) -> str:
    s = clean(s)
    return s[:10] if re.match(r"\d{4}-\d{2}-\d{2}", s) else ""


def _name(s) -> str:
    """A party's name as the register spells it, without stray leading dots (". Shintani Taro")."""
    return clean(_LEADING_JUNK_RE.sub("", clean(s)))


def is_dissolved(status: str, dissolution_date: str = "") -> bool:
    return bool(dissolution_date) or bool(_CLOSED_STATUS_RE.search(status or ""))


def _info(data: dict) -> dict:
    e = data.get("entity") or {}
    full, short = clean(e.get("companyTypeFullName")), clean(e.get("companyTypeName") or e.get("entityTypeDetails"))
    form = full if not short or short.lower() in full.lower() else f"{full} ({short})"
    return {"name": _name(e.get("name")), "reg_no": _digits(e.get("registerNumber")),
            "state_reg_no": _digits(e.get("stateRegNumber")), "legal_form": form or short,
            "founded": _date(e.get("foundingDate")), "dissolved": _date(e.get("dissolutionDate")),
            "address": clean(e.get("registeredAddress")), "status": clean(e.get("status")),
            "updated": _date(e.get("statementDate")), "ownership": clean(e.get("ownershipType"))}


def fetch_entity(reg_no: str, client: Client) -> tuple[str, dict | None, str]:
    """(status, page, url) for one entity, like opendatalab.fetch_entity: "ok", "not found" (a 404,
    or the record of another number) or "fetch failed". The page is {"info": {...}, "data": the
    answer}; discovery reads `info["name"]` and `info["legal_form"]`."""
    reg = _digits(reg_no)
    url = entity_url(reg)
    data = client.get("/api/v1/entity", {"id": reg})
    if data is None:
        return ("not found" if client.last_status in (404, 410) else "fetch failed"), None, url
    info = _info(data) if isinstance(data, dict) else {}
    if info.get("reg_no") == reg:
        return "ok", {"info": info, "data": data}, url
    if info.get("reg_no"):
        log.info("BURTGEL %s: the register answered with %s", reg, info["reg_no"])
        return "not found", None, url
    client.last_error = "HTTP 200 without an entity in it"
    return "fetch failed", None, url


def _current(rel: dict) -> bool:
    """A relationship the register holds as in force: not closed, not marked inactive, no end date."""
    if rel.get("recordStatus") == "closed" or (rel.get("status") and rel["status"] != ACTIVE):
        return False
    return not any(_date(i.get("endDate")) for i in rel.get("interests") or [])


def _since(rel: dict) -> str:
    dates = sorted(d for d in (_date(i.get("startDate")) for i in rel.get("interests") or []) if d)
    return dates[0] if dates else ""


def _party(rel: dict, own_reg: str) -> tuple[str, str, str, str]:
    """(name, "person" | "organization", pseudonymId, register no) of a relationship's party.
    The name is "" when it can't be used: hidden, the free float, a total, or the company itself."""
    name = _name(rel.get("partyName"))
    if not name or _PUBLIC_RE.search(name) or is_aggregate(name):
        return "", "", "", ""
    if rel.get("partyType") == "entity":
        reg = _digits(rel.get("partyRegisterNumber") or (rel.get("interestedParty") or "").removeprefix(ENTITY_PREFIX))
        if reg and reg == own_reg:
            return "", "", "", ""
        if name.lower() in _STATE_NAMES:
            return "Төрийн өмч", "organization", "", ""
        return name, "organization", "", reg
    if name.lower() in _STATE_NAMES:          # "Өмч Төр" comes as a citizen in the register too
        return "Төрийн өмч", "organization", "", ""
    return name, "person", pseudonym_id_of(rel.get("interestedParty")), ""


def _org_type(rel: dict, name: str, reg: str) -> str:
    cat = clean(rel.get("category")).lower()
    if name == "Төрийн өмч" or "төр" in cat.split():
        return "state"
    if "гадаад" in cat:
        return "foreign"
    return ""


def registry_activities(data: dict) -> list[str]:
    """Current activities as "<code> - <description>", once per code, the longest-registered first:
    the register gives no main activity (Open Data Lab's order has it first); the founding
    activities usually are. Licence periods in the description ("/2019.04.14 - 2022.04.14/") go."""
    rows = [a for a in data.get("activities") or [] if clean(a.get("status")) in ("", ACTIVE) and clean(a.get("code"))]
    rows.sort(key=lambda a: (_date(a.get("registeredDate")) or "9999", clean(a.get("code"))))
    out, seen = [], set()
    for a in rows:
        code = clean(a["code"])
        if code in seen:
            continue
        seen.add(code)
        label = re.sub(r"\s*/.*", "", clean(a.get("name")))
        out.append(f"{code} - {label}" if label else code)
    return out


def registry_dataset(page: dict, ticker: str, url: str) -> Dataset:
    """A read entity as graph records for company `ticker` (opendatalab.registry_dataset's
    counterpart): its current shareholders (founders when it lists no shareholder or member),
    its board and executives, its beneficial-owner chain and its facts. A complete snapshot of
    each, supplementary to mse.mn like every registry source."""
    info, data = page.get("info") or {}, page.get("data") or {}
    own = info.get("reg_no", "")
    ds = Dataset(facts=[CompanyFacts(
        ticker=ticker, reg_no=own, legal_form=info.get("legal_form", ""), founded=info.get("founded", ""),
        address=info.get("address", ""), registry_name=info.get("name", ""), registry_updated=info.get("updated", ""),
        registry_url=url, activities="; ".join(registry_activities(data)),
        status=info.get("status", ""), dissolved=info.get("dissolved", ""))])
    rels = [r for r in data.get("relationships") or [] if _current(r)]

    holders = [r for r in rels if r.get("role") == SHAREHOLDER] or [r for r in rels if r.get("role") == FOUNDER]
    seen: set[tuple] = set()
    for r in holders:
        name, htype, pid, reg = _party(r, own)
        if not name or (name, pid, reg) in seen:
            continue
        seen.add((name, pid, reg))
        ds.shareholdings.append(Shareholding(
            ticker, name, None, None, htype, as_of=_since(r), source=url,
            org_type=_org_type(r, name, reg) if htype == "organization" else "", party_id=pid, holder_reg_no=reg))

    for r in rels:
        if r.get("role") not in (BOARD, EXECUTIVE):
            continue
        name, htype, pid, _ = _party(r, own)
        if not name or htype != "person":
            continue
        title = clean(r.get("positionName")) or clean(next((i.get("details") for i in r.get("interests") or []
                                                            if i.get("details")), "")) or clean(r.get("roleName"))
        low = title.lower()
        if r["role"] == BOARD:
            board = "гүйцэтгэх" not in low
            if board and not _BOARD_TITLE_RE.search(low):
                title = f"ТУЗ-ийн {low}"         # the register's "Гишүүн" / "Дарга" of the board
        else:
            board = bool(_BOARD_TITLE_RE.search(low)) and "гүйцэтгэх" not in low and "удирдах зөвлөл" not in low
        ds.positions.append(Position(ticker, name, title, "board" if board else "executive",
                                     since=_since(r), source=url, party_id=pid))

    seen = set()
    for r in rels:
        if r.get("role") != BENEFICIAL:
            continue
        name, otype, pid, reg = _party(r, own)
        if not name or (name, pid, reg) in seen:
            continue
        seen.add((name, pid, reg))
        ds.beneficial_owners.append(BeneficialOwner(
            ticker, name, otype, _since(r), url, owner_reg_no=reg if REGISTER_NO_RE.match(reg) else "",
            org_type=_org_type(r, name, reg) if otype == "organization" else "", party_id=pid))

    ds.supplementary = True
    for kind in ("shareholdings", "positions", "beneficial_owners"):
        ds.mark_snapshot(kind, ticker, url)
    return ds


def holdings(page: dict) -> list[dict]:
    """What an entity or person holds now, as the register lists it: [{"reg", "name", "role",
    "since", "record", "status"}] for current shareholdings and foundings (no beneficial-owner
    or officer links: those aren't stakes)."""
    out, seen = [], set()
    for h in (page.get("data") or page).get("holdings") or []:
        if h.get("role") not in (SHAREHOLDER, FOUNDER) or not _current(h):
            continue
        reg = _digits(h.get("subjectRegisterNumber") or (h.get("subject") or "").removeprefix(ENTITY_PREFIX))
        if not REGISTER_NO_RE.match(reg) or reg in seen:
            continue
        seen.add(reg)
        out.append({"reg": reg, "name": _name(h.get("subjectName")), "role": h["role"], "since": _since(h) or None,
                    "record": "burtgel:" + clean(h.get("recordId") or reg),
                    "status": clean(h.get("subjectStatus"))})
    return out


def fetch_person(pseudonym_id: str, client: Client) -> tuple[str, dict | None, str]:
    """(status, {"person", "data"}, url) for one person, as fetch_entity."""
    pid = pseudonym_id_of(pseudonym_id)
    url = person_url(pid)
    if not pid:
        return "not found", None, url
    data = client.get("/api/v1/person", {"id": PERSON_PREFIX + pid})
    if data is None:
        return ("not found" if client.last_status in (404, 410) else "fetch failed"), None, url
    person = (data or {}).get("person") or {}
    if pseudonym_id_of(person.get("pseudonymId") or person.get("recordId")) != pid:
        client.last_error = "HTTP 200 without that person in it"
        return "fetch failed", None, url
    return "ok", {"person": person, "data": data}, url


# ---- choosing the source, and what follows a load --------------------------------------------

def choose(mode: str | None = None, client: Client | None = None) -> tuple[str, str]:
    """Which source the registry import reads: ("burtgel" | "opendatalab", why).

    REGISTRY_SOURCE (or `mode`): "burtgel", "opendatalab", or "auto" (the default): the state
    register when it answers, else Open Data Lab (e.g. a host that can't reach it)."""
    mode = (mode or os.getenv("REGISTRY_SOURCE") or "auto").strip().lower()
    if mode in ("opendatalab", "odl"):
        return "opendatalab", "REGISTRY_SOURCE=opendatalab"
    ok, said = reachable(client)
    if mode == "burtgel":
        return "burtgel", f"REGISTRY_SOURCE=burtgel ({said})"
    if ok:
        return "burtgel", f"{HOST} answers: {said}"
    return "opendatalab", f"{HOST} doesn't answer ({said}): Open Data Lab instead"


def holding_leads(g, entries: list[dict]) -> list[dict]:
    """HoldingLead rows (Graph.save_holding_leads) for what the read companies own, as the
    register lists it (`entries`: enrich_companies' report rows with "holdings"). Their holder is
    the company; a company the graph doesn't have yet is "new", one step deeper."""
    entries = [e for e in entries if e.get("holdings")]
    if not entries:
        return []
    keys = g.company_keys()
    regs = {v["reg"]: t for t, v in g.company_registers().items() if v["reg"]}
    depth = {r["t"]: r["d"] for r in g.run(
        "UNWIND $t AS t MATCH (c:Company {ticker: t}) RETURN t, coalesce(c.discovery_depth, 0) AS d",
        t=sorted({e["ticker"].upper() for e in entries}))}
    out = []
    for e in entries:
        t = e["ticker"].upper()
        holder_key = keys.get(t) or keys.get(e["ticker"])
        if not holder_key:
            continue
        for h in e["holdings"]:
            ticker = regs.get(h["reg"])
            out.append({"record": h["record"], "model": "burtgel", "company": h["name"],
                        "company_key": "", "reg": h["reg"], "ticker": ticker, "holder_key": holder_key,
                        "holder_name": e.get("name") or t, "role": h["role"], "since": h["since"],
                        "depth": int(depth.get(t, 0)) + 1, "status": "in graph" if ticker else "new",
                        "source": entity_url(e["reg_no"])})
    return out


def _kinds(entry: dict) -> list[str] | None:
    """The edge types a read record listed anything of (None when the entry doesn't say)."""
    counts = {k: entry.get(k) for k in ("shareholders", "officers", "beneficial_owners")}
    if all(v is None for v in counts.values()):
        return None
    rel = {"shareholders": "OWNS", "officers": "HOLDS_POSITION", "beneficial_owners": "BENEFICIAL_OWNER"}
    return [rel[k] for k, v in counts.items() if v]


def after_load(g, report: list[dict], when: str | None = None) -> dict:
    """What follows loading the register's records of companies (the import, discovery): the
    companies' edges an Open Data Lab page still owns are handed over (Graph.registry_handover),
    and what each company owns is kept as holding leads for discovery. Returns the counts."""
    ok = [e for e in report if e.get("status") == "ok"]
    out = g.registry_handover([{"ticker": e["ticker"], "reg": e["reg_no"], "url": entity_url(e["reg_no"]),
                                "kinds": _kinds(e)} for e in ok], when)
    leads = holding_leads(g, ok)
    g.save_holding_leads(leads)
    out["holdings"] = len(leads)
    out["holdings_new"] = sum(1 for x in leads if x["status"] == "new")
    return out


REPORT_FILE = "registry_report.json"


def write_report(path, report: list[dict] | None) -> None:
    """Keep an import's per-company report next to its CSVs, so `cli load` of the directory can
    run after_load; None removes an older one (an Open Data Lab import in the same directory)."""
    import json
    from pathlib import Path

    f = Path(path) / REPORT_FILE
    if report is None:
        f.unlink(missing_ok=True)
        return
    keep = [{k: e.get(k) for k in ("ticker", "reg_no", "status", "holdings", "shareholders", "officers",
                                   "beneficial_owners")} for e in report if e.get("status") == "ok"]
    f.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")


def read_report(path) -> list[dict] | None:
    import json
    from pathlib import Path

    f = Path(path) / REPORT_FILE
    return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
