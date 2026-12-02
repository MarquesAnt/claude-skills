#!/usr/bin/env python3
"""Outils déterministes du cycle de vie des tickets (méthode d'Antoine).

Stdlib seulement. Quatre commandes :

  fetch-linear --team INF            > issues.json   (clé LINEAR_API_KEY, lecture)
  fetch-github --repo OWNER/REPO     > prs.json      (CLI `gh` authentifiée, REST)
  triage-lot issues.json [--project P] [--limit 10]
  revue issues.json [prs.json] [--now ISO] [--wip 3]

issues.json accepte trois formes, pour qu'un agent sans clé Linear puisse
enregistrer telles quelles les réponses du connecteur Linear (list_issues) :
une liste de tickets, un objet {"issues": [...]}, ou une liste de tels objets.
Seuls les tickets ouverts comptent (Done, Canceled, Duplicate sont ignorés).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone

# États du cycle de vie, dans l'ordre (Méthode v2, section 5).
STATES = ["Triage", "À spécifier", "À planifier", "Todo", "In Progress",
          "In Review", "Approuvé"]
CLOSED = {"done", "canceled", "cancelled", "duplicate"}
ACTIVE = ["In Progress", "In Review", "Approuvé"]
VOIE = re.compile(r"^voie:[SML]$")
TICKET = re.compile(r"\b([A-Z]{2,6}-\d+)\b")


# ---------------------------------------------------------------- utilitaires
def _name(v):
    if isinstance(v, dict):
        return v.get("name") or v.get("identifier")
    return v


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def _dt(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _hours(now, s):
    d = _dt(s)
    return None if d is None else (now - d).total_seconds() / 3600


def _short(t, n=60):
    t = t or ""
    return t if len(t) <= n else t[: n - 1] + "…"


def normalize(raw: dict) -> dict:
    labels = raw.get("labels") or []
    if isinstance(labels, dict):
        labels = labels.get("nodes", [])
    ident = raw.get("identifier") or raw.get("id")
    return {
        "id": ident,
        "title": raw.get("title", ""),
        "state": _name(raw.get("status") or raw.get("state")) or "",
        "labels": [_name(x) for x in labels],
        "project": _name(raw.get("project")),
        "assignee": _name(raw.get("assignee")),
        "creator": _name(raw.get("createdBy") or raw.get("creator")),
        "priority": _name(raw.get("priority")),
        "created": raw.get("createdAt"),
        "updated": raw.get("updatedAt"),
        "started": raw.get("startedAt"),
        "due": raw.get("dueDate"),
        "parent": _name(raw.get("parentId") or raw.get("parent")),
        "branch": raw.get("gitBranchName") or raw.get("branchName"),
        "url": raw.get("url"),
    }


def load_issues(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    pages = data if isinstance(data, list) else [data]
    out, seen = [], set()
    for p in pages:
        items = p.get("issues", [p]) if isinstance(p, dict) else []
        for raw in items:
            i = normalize(raw)
            if i["id"] in seen or _fold(i["state"]) in CLOSED:
                continue
            seen.add(i["id"])
            out.append(i)
    return out


def table(headers, rows):
    if not rows:
        return "_aucun_"
    lines = ["| " + " | ".join(headers) + " |",
             "|" + "---|" * len(headers)]
    for r in rows:
        lines.append("| " + " | ".join(str(c).replace("|", "/") for c in r) + " |")
    return "\n".join(lines)


def _age(h):
    if h is None:
        return "?"
    return f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} j"


# ------------------------------------------------------------------ fetchers
LINEAR_QUERY = """
query($team: String!, $after: String) {
  issues(first: 100, after: $after, filter: {
    team: { key: { eq: $team } },
    state: { type: { nin: ["completed", "canceled", "duplicate"] } }
  }) {
    nodes {
      identifier title url priority createdAt updatedAt startedAt dueDate
      branchName state { name } labels { nodes { name } }
      project { name } assignee { name } creator { name } parent { identifier }
    }
    pageInfo { hasNextPage endCursor }
  }
}"""


def fetch_linear(team: str) -> list[dict]:
    key = os.environ.get("LINEAR_API_KEY")
    if not key:
        sys.exit("LINEAR_API_KEY absente : utiliser le connecteur Linear et "
                 "enregistrer ses réponses dans issues.json.")
    out, after = [], None
    while True:
        body = json.dumps({"query": LINEAR_QUERY,
                           "variables": {"team": team, "after": after}}).encode()
        req = urllib.request.Request(
            "https://api.linear.app/graphql", data=body,
            headers={"Authorization": key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = json.load(r)
        if payload.get("errors"):
            sys.exit(f"Erreur Linear : {payload['errors']}")
        page = payload["data"]["issues"]
        out.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return out
        after = page["pageInfo"]["endCursor"]


def _gh(path: str):
    res = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if res.returncode != 0:
        sys.exit(f"gh api {path} : {res.stderr.strip()}")
    return json.loads(res.stdout)


def _ci(repo, sha):
    runs = _gh(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")["check_runs"]
    if not runs:
        return "aucune"
    concl = [r.get("conclusion") for r in runs]
    if any(c in ("failure", "timed_out", "cancelled", "action_required") for c in concl):
        return "rouge"
    if any(c is None for c in concl):
        return "en cours"
    return "verte"


def _review(repo, number):
    verdict = None
    for c in _gh(f"repos/{repo}/issues/{number}/comments?per_page=100"):
        m = re.search(r"REVIEW:\s*(APPROVE|CHANGES REQUESTED)", c.get("body") or "")
        if m:
            verdict = m.group(1)
    return verdict


def _tickets(*texts):
    found = []
    for t in texts:
        for m in TICKET.findall((t or "").upper()):
            if m not in found:
                found.append(m)
    return found


def _primary(p):
    """Tickets portés par la PR : la branche d'abord, sinon le titre, sinon le corps."""
    for t in (p["head"]["ref"], p["title"], p.get("body")):
        found = _tickets(t)
        if found:
            return found
    return []


def fetch_github(repo: str, hours: int = 24) -> dict:
    now = datetime.now(timezone.utc)
    open_prs = []
    for p in _gh(f"repos/{repo}/pulls?state=open&per_page=100"):
        open_prs.append({
            "number": p["number"], "title": p["title"], "draft": p["draft"],
            "branch": p["head"]["ref"], "url": p["html_url"],
            "updated": p["updated_at"],
            "tickets": _primary(p),
            "mentions": _tickets(p.get("body")),
            "ci": _ci(repo, p["head"]["sha"]),
            "review": _review(repo, p["number"]),
        })
    merged = []
    closed = _gh(f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=50")
    for p in closed:
        m = _dt(p.get("merged_at"))
        if m and now - m <= timedelta(hours=hours):
            merged.append({"number": p["number"], "title": p["title"],
                           "merged": p["merged_at"],
                           "tickets": _primary(p)})
    return {"generated_at": now.isoformat(), "repo": repo,
            "open": open_prs, "merged_recent": merged}


# --------------------------------------------------------------- triage-lot
def triage_lot(issues, now, project=None, limit=10) -> str:
    tri = [i for i in issues if i["state"] == "Triage"]
    if project:
        tri = [i for i in tri if _fold(i["project"] or "") == _fold(project)]
    tri.sort(key=lambda i: i["created"] or "")
    today = now.date().isoformat()
    parked = [i for i in tri if i["due"] and i["due"] > today]
    todo = [i for i in tri if i not in parked]

    by_proj, by_label = {}, {}
    for i in tri:
        by_proj[i["project"] or "(sans projet)"] = by_proj.get(i["project"] or "(sans projet)", 0) + 1
        for lab in i["labels"] or ["(sans label)"]:
            by_label[lab] = by_label.get(lab, 0) + 1

    out = [f"# Triage · {len(tri)} tickets "
           f"({len(todo)} à trier, {len(parked)} laissés avec une date future)", ""]
    out.append("Par projet : " + ", ".join(f"{k} {v}" for k, v in sorted(by_proj.items(), key=lambda x: -x[1])))
    out.append("Par label : " + ", ".join(f"{k} {v}" for k, v in sorted(by_label.items(), key=lambda x: -x[1])))
    out += ["", f"## Lot proposé ({min(limit, len(todo))} plus anciens)", ""]
    rows = []
    for i in todo[:limit]:
        note = "revoyure passée" if i["due"] else ""
        rows.append([i["id"], _short(i["title"], 70), _age(_hours(now, i["created"])),
                     i["project"] or "", ", ".join(i["labels"]), i["creator"] or "",
                     i["parent"] or "", note])
    out.append(table(["Ticket", "Titre", "Âge", "Projet", "Labels", "Créé par",
                      "Parent", "Note"], rows))
    return "\n".join(out)


# --------------------------------------------------------------------- revue
def revue(issues, prs, now, wip=3) -> str:
    by_state = {s: [] for s in STATES}
    other = []
    for i in issues:
        (by_state[i["state"]] if i["state"] in by_state else other).append(i)
    open_ids = {i["id"] for i in issues}
    pr_by_ticket = {}
    for p in (prs or {}).get("open", []):
        for t in p["tickets"]:
            pr_by_ticket.setdefault(t, p)

    def pr_txt(i):
        p = pr_by_ticket.get(i["id"])
        if not p:
            return "pas de PR"
        rv = f", revue {p['review']}" if p.get("review") else ""
        return f"#{p['number']} CI {p['ci']}{rv}"

    # Ce qui attend Antoine
    attend = []
    for i in issues:
        if any("decision" in _fold(l) for l in i["labels"]):
            attend.append(("1 décision", i, "trancher la décision"))
    for i in by_state["Approuvé"]:
        attend.append(("3 merge", i, f"merger ({pr_txt(i)})"))
    for i in by_state["À spécifier"]:
        attend.append(("2 spec", i, "spec à faire ou à valider"))
    attend.sort(key=lambda x: x[0])
    rows_attend = [[k[2:], i["id"], _short(i["title"]), geste] for k, i, geste in attend]
    tri = by_state["Triage"]
    oldest = max((_hours(now, i["created"]) or 0 for i in tri), default=0)

    # Ce qui tourne
    rows_run = []
    for s in ACTIVE:
        for i in by_state[s]:
            rows_run.append([i["id"], _short(i["title"]), s,
                             _age(_hours(now, i["updated"])), pr_txt(i)])

    # Écarts
    def ids(xs):
        return ", ".join(x["id"] for x in xs) or "—"
    no_voie = [i for i in by_state["Todo"] if not any(VOIE.match(l or "") for l in i["labels"])]
    no_pr = [i for i in by_state["In Progress"]
             if i["id"] not in pr_by_ticket and (_hours(now, i["started"] or i["updated"]) or 0) > 24]
    stale = [i for s in ACTIVE for i in by_state[s] if (_hours(now, i["updated"]) or 0) > 24]
    merged_open = [t for p in (prs or {}).get("merged_recent", []) for t in p["tickets"] if t in open_ids]
    old_tri = [i for i in tri if (_hours(now, i["created"]) or 0) > 24 * 7]
    checks = [
        ("Todo sans label de voie", no_voie),
        ("In Progress sans PR après 24 h", no_pr),
        ("Ticket actif sans mouvement depuis 24 h", stale),
        ("Triage depuis plus de 7 jours", old_tri),
    ]
    rows_chk = [[name, "OK" if not xs else f"{len(xs)} : {ids(xs)}"] for name, xs in checks]
    rows_chk.append(["PR mergée (24 h) dont le ticket n'est pas terminé",
                     "OK" if not merged_open else ", ".join(sorted(set(merged_open)))])
    n_wip = len(by_state["In Progress"])
    rows_chk.append([f"Plus de {wip} tickets en In Progress",
                     "OK" if n_wip <= wip else f"{n_wip} en cours"])
    if prs is None:
        rows_chk.append(["Données GitHub", "absentes : contrôles PR incomplets"])
    n_ecarts = sum(1 for r in rows_chk if r[1] != "OK")

    out = ["# Revue du matin", ""]
    out.append(f"Verdict : {len(attend)} points t'attendent, {len(rows_run)} tickets actifs, "
               f"{n_ecarts} écart(s), {len(tri)} en Triage.")
    out += ["", "## Ce qui t'attend", table(["Type", "Ticket", "Titre", "Geste"], rows_attend)]
    if tri:
        out.append(f"\nTriage : {len(tri)} tickets, le plus ancien a {_age(oldest)} → `/triage`.")
    out += ["", "## Ce qui tourne", table(["Ticket", "Titre", "État", "Dernier mouvement", "PR"], rows_run)]
    out += ["", "## Écarts", table(["Contrôle", "Résultat"], rows_chk)]
    counts = " · ".join(f"{s} {len(by_state[s])}" for s in STATES)
    if other:
        counts += f" · autres états {len(other)}"
    out += ["", "## Compteurs", counts]
    return "\n".join(out)


# ----------------------------------------------------------------------- cli
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("fetch-linear"); a.add_argument("--team", default="INF")
    a = sub.add_parser("fetch-github"); a.add_argument("--repo", required=True)
    a.add_argument("--hours", type=int, default=24)
    a = sub.add_parser("triage-lot"); a.add_argument("issues")
    a.add_argument("--project"); a.add_argument("--limit", type=int, default=10)
    a.add_argument("--now")
    a = sub.add_parser("revue"); a.add_argument("issues"); a.add_argument("prs", nargs="?")
    a.add_argument("--now"); a.add_argument("--wip", type=int, default=3)
    args = ap.parse_args(argv)

    if args.cmd == "fetch-linear":
        json.dump(fetch_linear(args.team), sys.stdout, ensure_ascii=False, indent=1)
        return
    if args.cmd == "fetch-github":
        json.dump(fetch_github(args.repo, args.hours), sys.stdout, ensure_ascii=False, indent=1)
        return
    now = _dt(args.now) if args.now else datetime.now(timezone.utc)
    issues = load_issues(args.issues)
    if args.cmd == "triage-lot":
        print(triage_lot(issues, now, args.project, args.limit))
    else:
        prs = None
        if args.prs:
            with open(args.prs, encoding="utf-8") as f:
                prs = json.load(f)
        print(revue(issues, prs, now, args.wip))


if __name__ == "__main__":
    main()
