#!/usr/bin/env python3
"""
Clutch Lab L1 零成本云端快照同步管线（方案 A：GitHub Actions + GitHub Pages）
- 零第三方 Python 依赖（仅用标准库）
- 仅请求合法开放源：Valve VRS GitHub 仓库 + PandaScore Free REST API（不从数据中心爬 HLTV）
- 严格守护不可变赛前记账（绝不倒填赛果）与官方赛果优先
"""

import argparse
import datetime as dt
import json
import math
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ALIASES_PATH = ROOT / "team-aliases.json"
DEFAULT_OUT = ROOT / "docs"

UA = "ClutchLab-CloudSync/4.4 (+https://github.com/clutch-lab)"


def build_ssl_context() -> ssl.SSLContext:
    for ca in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem"):
        if os.path.exists(ca):
            return ssl.create_default_context(cafile=ca)
    return ssl.create_default_context()


SSL_CTX = build_ssl_context()


def http_json(url: str, headers: dict | None = None, timeout: int = 20):
    req_headers = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_text(url: str, headers: dict | None = None, timeout: int = 20) -> str:
    req_headers = {"User-Agent": UA}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return resp.read().decode("utf-8")


def load_aliases() -> dict[str, str]:
    if ALIASES_PATH.exists():
        return json.loads(ALIASES_PATH.read_text(encoding="utf-8"))
    return {}


def normalize_team(raw: str, aliases: dict[str, str]) -> str:
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    if not cleaned:
        return ""
    key = cleaned.lower()
    if key in aliases:
        return aliases[key]
    # 去掉常见前缀后缀再试一次
    stripped = re.sub(r"^(team\s+)", "", key)
    stripped = re.sub(r"(\s+(esports|gaming|clan|team))$", "", stripped)
    if stripped in aliases:
        return aliases[stripped]
    return cleaned


def fetch_latest_valve_vrs(aliases: dict[str, str]) -> dict | None:
    """从 ValveSoftware/counter-strike_regional_standings 拉取最新官方全局 VRS 榜单"""
    gh_headers = {}
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        gh_headers["Authorization"] = f"Bearer {gh_token}"

    try:
        years_listing = http_json(
            "https://api.github.com/repos/ValveSoftware/counter-strike_regional_standings/contents/invitation",
            headers=gh_headers,
        )
        year_dirs = sorted(
            [item["name"] for item in years_listing if item.get("type") == "dir" and re.fullmatch(r"20\d\d", item["name"])],
            reverse=True,
        )
        latest_file = None
        for year in year_dirs[:2]:
            files = http_json(
                f"https://api.github.com/repos/ValveSoftware/counter-strike_regional_standings/contents/invitation/{year}",
                headers=gh_headers,
            )
            globals_md = [
                f for f in files
                if f.get("type") == "file" and re.fullmatch(r"standings_global_\d{4}_\d{2}_\d{2}\.md", f.get("name", ""))
            ]
            if globals_md:
                globals_md.sort(key=lambda x: x["name"], reverse=True)
                latest_file = globals_md[0]
                break

        if not latest_file:
            return None

        date_match = re.search(r"(\d{4})_(\d{2})_(\d{2})", latest_file["name"])
        date_str = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}" if date_match else ""
        md_text = http_text(latest_file["download_url"], headers=gh_headers)

        # 获取最新 commit SHA 以便构造官网直链
        commit_sha = "main"
        try:
            commits = http_json(
                f"https://api.github.com/repos/ValveSoftware/counter-strike_regional_standings/commits?path={urllib.parse.quote(latest_file['path'])}&per_page=1",
                headers=gh_headers,
            )
            if isinstance(commits, list) and commits:
                commit_sha = commits[0].get("sha", "main")
        except Exception:
            pass

        points_by_lower: dict[str, int] = {}
        ranks_by_name: dict[str, dict] = {}
        for line in md_text.splitlines():
            if not line.startswith("|"):
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            if len(cols) < 4:
                continue
            if not re.fullmatch(r"\d+", cols[0]) or not re.fullmatch(r"\d+", cols[1]):
                continue
            rank = int(cols[0])
            pts = int(cols[1])
            raw_team = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cols[2]).strip()
            canonical = normalize_team(raw_team, aliases)
            if not canonical:
                continue
            points_by_lower[canonical.lower()] = pts
            points_by_lower[raw_team.lower()] = pts
            ranks_by_name[canonical] = {"rank": rank, "points": pts}

        if not points_by_lower:
            return None

        return {
            "date": date_str,
            "commit": commit_sha,
            "sourceUrl": f"https://github.com/ValveSoftware/counter-strike_regional_standings/blob/{commit_sha}/{latest_file['path']}",
            "points": points_by_lower,
            "teams": ranks_by_name,
            "count": len(ranks_by_name),
        }
    except Exception as exc:
        print(f"[WARN] Valve VRS 拉取失败: {exc}", file=sys.stderr)
        return None


def parse_iso_ms(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return int(parsed.timestamp() * 1000)
    except Exception:
        return None


def detect_phase_and_round(match_obj: dict) -> tuple[int, str, str]:
    """根据 PandaScore 的 tournament/serie/league 名称推断 Major 阶段与轮次"""
    tour_name = (match_obj.get("tournament") or {}).get("name") or ""
    match_name = match_obj.get("name") or ""
    combined = f"{tour_name} {match_name}".lower()

    if any(k in combined for k in ("playoff", "champions", "quarterfinal", "semifinal", "grand final", "final")):
        if "quarter" in combined:
            return 4, "四分之一决赛", match_name
        if "semi" in combined:
            return 4, "半决赛", match_name
        if "3rd" in combined or "third" in combined:
            return 4, "季军赛", match_name
        return 4, "决赛", match_name

    phase = 3
    if "stage 1" in combined or "opening" in combined or "challengers" in combined:
        phase = 1
    elif "stage 2" in combined or "elimination" in combined or "legends" in combined:
        phase = 2
    elif "stage 3" in combined:
        phase = 3

    rm = re.search(r"round\s*(\d)", combined)
    round_str = rm.group(1) if rm else "1"
    return phase, round_str, match_name


def find_latest_major_serie(headers: dict) -> dict | None:
    """自动发现最新一届 CS2 Major（避免 Major 完赛后被日常小比赛挤出 past?per_page=50）"""
    candidates = []
    # 1) 查联赛名含 Major 的最新系列赛（如 PGL Major / BLAST.tv Major / StarLadder Major）
    try:
        leagues = http_json("https://api.pandascore.co/csgo/leagues?search[name]=Major&per_page=30", headers=headers)
        for lg in leagues or []:
            lg_name = lg.get("name") or ""
            if "major" not in lg_name.lower() or "tribo" in lg_name.lower():
                continue
            for s in (lg.get("series") or []):
                fname = s.get("full_name") or s.get("name") or ""
                if any(bad in fname.lower() for bad in ("rmr", "qualifier", "open", "closed")):
                    continue
                if s.get("begin_at"):
                    candidates.append({
                        "id": s["id"],
                        "title": f"{lg_name} {fname}".strip(),
                        "begin_at": s["begin_at"],
                    })
    except Exception as exc:
        print(f"[WARN] Major leagues 查询失败: {exc}", file=sys.stderr)

    # 2) 查系列赛名直接含 Major 的（如 IEM Cologne Major 2026）
    try:
        series = http_json("https://api.pandascore.co/csgo/series?search[name]=Major&sort=-begin_at&per_page=15", headers=headers)
        for s in series or []:
            fname = s.get("full_name") or s.get("name") or ""
            lg_name = (s.get("league") or {}).get("name") or ""
            if any(bad in fname.lower() for bad in ("rmr", "qualifier", "open", "closed")):
                continue
            if s.get("begin_at"):
                candidates.append({
                    "id": s["id"],
                    "title": f"{lg_name} {fname}".strip() if lg_name and lg_name.lower() not in fname.lower() else fname,
                    "begin_at": s["begin_at"],
                })
    except Exception as exc:
        print(f"[WARN] Major series 查询失败: {exc}", file=sys.stderr)

    if not candidates:
        return None

    # 优先选已经开赛或最近结束的一届 Major（不选半年后尚未开打的未来占位）
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    started = [c for c in candidates if c["begin_at"] <= now_iso]
    pool = started if started else candidates
    pool.sort(key=lambda c: c["begin_at"], reverse=True)
    return pool[0]


def convert_ps_match(m: dict, aliases: dict[str, str], event_override: str = "") -> dict | None:
    mid = str(m.get("id") or "")
    opponents = m.get("opponents") or []
    if not mid or len(opponents) < 2:
        return None
    o1 = (opponents[0].get("opponent") or {})
    o2 = (opponents[1].get("opponent") or {})
    team_a = normalize_team(o1.get("name") or "", aliases)
    team_b = normalize_team(o2.get("name") or "", aliases)
    if not team_a or not team_b:
        return None

    raw_status = (m.get("status") or "").lower()
    status = "live" if raw_status == "running" else ("finished" if raw_status == "finished" else "scheduled")

    id1, id2 = o1.get("id"), o2.get("id")
    scores_map = {r.get("team_id"): int(r.get("score") or 0) for r in (m.get("results") or []) if r.get("team_id") is not None}
    s1 = scores_map.get(id1, 0)
    s2 = scores_map.get(id2, 0)

    bo = int(m.get("number_of_games") or 3)
    if bo not in (1, 3, 5):
        bo = 3
    start_ms = parse_iso_ms(m.get("begin_at") or m.get("scheduled_at"))

    league_name = (m.get("league") or {}).get("name") or ""
    serie_name = (m.get("serie") or {}).get("full_name") or (m.get("serie") or {}).get("name") or ""
    event_title = event_override or f"{league_name} {serie_name}".strip()

    phase, round_str, label = detect_phase_and_round(m)
    winner_id = m.get("winner_id")
    winner_name = team_a if winner_id == id1 else (team_b if winner_id == id2 else None)

    return {
        "id": f"ps_{mid}",
        "source": "pandascore",
        "a": team_a,
        "b": team_b,
        "bo": bo,
        "status": status,
        "score": [s1, s2] if status == "finished" else None,
        "maps": [s1, s2] if status == "live" else None,
        "winner": winner_name,
        "start": start_ms,
        "event": event_title,
        "phase": phase,
        "round": round_str,
        "label": label,
    }


def fetch_pandascore_matches(token: str, aliases: dict[str, str]) -> dict | None:
    """拉取 PandaScore Free API：精准锁定最新 Major 全赛段（107 场）+ 全站实时/赛程"""
    headers = {"Authorization": f"Bearer {token}"}
    major_rows = []
    major_title = ""

    # 1. 精准按 serie_id 拉全最新一届 Major 全部场次（Stage 1/2/3 + Playoffs）
    major_serie = find_latest_major_serie(headers)
    if major_serie:
        major_title = major_serie["title"]
        raw_major = []
        for page in (1, 2):
            try:
                chunk = http_json(
                    f"https://api.pandascore.co/csgo/matches?filter[serie_id]={major_serie['id']}&sort=begin_at&per_page=100&page={page}",
                    headers=headers,
                )
                if not chunk:
                    break
                raw_major.extend(chunk)
                if len(chunk) < 100:
                    break
            except Exception as exc:
                print(f"[WARN] Major serie page {page} 拉取失败: {exc}", file=sys.stderr)
                break

        # 按阶段分组，严格赋予瑞士轮 1..5 轮次与淘汰赛顺序
        by_phase: dict[int, list[dict]] = {1: [], 2: [], 3: [], 4: []}
        for m in raw_major:
            row = convert_ps_match(m, aliases, event_override=major_title)
            if row:
                by_phase.setdefault(row["phase"], []).append(row)

        for ph in (1, 2, 3):
            rows_ph = sorted(by_phase[ph], key=lambda x: (x.get("start") or 0, x["id"]))
            for idx, r in enumerate(rows_ph):
                # 标准 16 队瑞士轮 33 场分轮：8 + 8 + 8 + 6 + 3
                if idx < 8:
                    r["round"] = "1"
                elif idx < 16:
                    r["round"] = "2"
                elif idx < 24:
                    r["round"] = "3"
                elif idx < 30:
                    r["round"] = "4"
                else:
                    r["round"] = "5"
                major_rows.append(r)

        # 淘汰赛：严格按 QF #1..#4 -> SF #1..#2 -> 季军赛 -> 决赛 排序
        def playoff_sort_key(r: dict):
            lbl = (r.get("label") or "").lower()
            order = {"四分之一决赛": 1, "半决赛": 2, "季军赛": 3, "决赛": 4}.get(r["round"], 5)
            num_m = re.search(r"(?:quarterfinal|semifinal)\s*#?(\d)", lbl)
            sub = int(num_m.group(1)) if num_m else 9
            return (order, sub, r.get("start") or 0)

        for r in sorted(by_phase[4], key=playoff_sort_key):
            major_rows.append(r)

    # 2. 同时拉全站正在进行的 CS2 比赛（供赛场全站直播展示）
    all_live = []
    try:
        running = http_json("https://api.pandascore.co/csgo/matches/running?per_page=30", headers=headers)
        for m in running or []:
            row = convert_ps_match(m, aliases)
            if row:
                all_live.append(row)
    except Exception as exc:
        print(f"[WARN] PandaScore running 异常: {exc}", file=sys.stderr)

    return {
        "majorTitle": major_title,
        "majorRows": major_rows,
        "allRows": all_live,
        "liveCount": len(all_live),
    }


def vrs_win_prob(team_a: str, team_b: str, bo: int, vrs: dict | None) -> float | None:
    """使用 Valve 官方 VRS 积分差估算赛前胜率（用于在云端无完整 HLTV 历史时的兜底赛前冻结）"""
    if not vrs:
        return None
    pts = vrs.get("points") or {}
    sa = pts.get(team_a.lower())
    sb = pts.get(team_b.lower())
    if sa is None or sb is None:
        return None
    # 沿用 Valve VRS 模型 scale=0.4，BO3/BO5 放大单图优势
    p1 = 1.0 / (1.0 + math.exp(-(sa - sb) / 220.0))
    if bo == 3:
        return p1 * p1 * (3.0 - 2.0 * p1)
    if bo == 5:
        return (p1 ** 3) * (10.0 - 15.0 * p1 + 6.0 * p1 * p1)
    return p1


def update_immutable_ledger(out_dir: Path, ps_data: dict | None, vrs: dict | None) -> dict:
    """
    严格遵守赛前推荐冻结与绝不倒填赛果原则：
    - 仅当 now < start 且尚未记录时，首次冻结写入赛前胜率 p 与 captured；
    - 赛后只补充 winner 与 closed=1，绝不改写已冻结的 p / captured。
    """
    ledger_path = out_dir / "ledger.json"
    existing_entries: dict[str, dict] = {}
    if ledger_path.exists():
        try:
            old = json.loads(ledger_path.read_text(encoding="utf-8"))
            for item in old.get("entries", []):
                if item.get("id"):
                    existing_entries[str(item["id"])] = item
        except Exception:
            pass

    now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    rows = (ps_data or {}).get("majorRows") or []
    for r in rows:
        mid = str(r["id"])
        start_ms = r.get("start")
        rec = existing_entries.get(mid)

        # 仅在开赛前（且距开赛 <= 24 小时）首次冻结预测，绝不倒填
        if rec is None and r["status"] == "scheduled" and start_ms and now_ms < start_ms and (start_ms - now_ms) <= 86_400_000:
            p = vrs_win_prob(r["a"], r["b"], r.get("bo", 3), vrs)
            if p is not None:
                rec = {
                    "id": mid,
                    "event": r.get("event") or "CS2 Major",
                    "a": r["a"],
                    "b": r["b"],
                    "start": start_ms,
                    "captured": now_ms,
                    "p": round(p, 4),
                    "source": "cloud-prematch-vrs",
                    "winner": None,
                    "closed": 0,
                }
                existing_entries[mid] = rec

        # 官方完赛：仅结算 winner，永不篡改已冻结的 p / captured
        if rec is not None and r["status"] == "finished" and r.get("winner") and not rec.get("closed"):
            rec["winner"] = r["winner"]
            rec["closed"] = 1

    entries = sorted(
        existing_entries.values(),
        key=lambda x: (x.get("start") or x.get("captured") or 0, x.get("id") or ""),
        reverse=True,
    )
    return {
        "schema": 1,
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "count": len(entries),
        "entries": entries,
    }


def write_status_page(out_dir: Path, feed: dict, vrs: dict | None, ledger: dict):
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Clutch Lab Cloud Feed</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #000; color: #f5f5f7; max-width: 680px; margin: 40px auto; padding: 0 20px; line-height: 1.6; }}
    .card {{ background: #161618; border: 1px solid rgba(255,255,255,.08); border-radius: 16px; padding: 18px 20px; margin: 14px 0; }}
    code {{ color: #38bdf8; }}
    a {{ color: #0a84ff; text-decoration: none; }}
  </style>
</head>
<body>
  <h1>Clutch Lab · 零成本云端快照源</h1>
  <div class="card">
    <p><strong>更新时间</strong>：{feed["generatedAt"]}</p>
    <p><strong>Valve 官方 VRS 榜单</strong>：{(vrs or {}).get("date") or "暂未拉取"}（{(vrs or {}).get("count", 0)} 支战队）</p>
    <p><strong>PandaScore 实时同步</strong>：{feed["sources"]["schedule"]}（Major 赛程 {len((feed.get("event") or {}).get("rows") or [])} 场 · 全站进行中 {feed.get("liveCount", 0)} 场）</p>
    <p><strong>云端不可变赛前账本</strong>：{ledger["count"]} 条记录</p>
  </div>
  <div class="card">
    <p>JSON 接口地址：</p>
    <ul>
      <li><a href="./feed-lite.json"><code>./feed-lite.json</code></a></li>
      <li><a href="./vrs.json"><code>./vrs.json</code></a></li>
      <li><a href="./ledger.json"><code>./ledger.json</code></a></li>
    </ul>
  </div>
</body>
</html>
"""
    (out_dir / "index.html").write_text(html, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Clutch Lab L1 云端快照同步脚本")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录（默认 pipeline/docs）")
    parser.add_argument("--vrs-only", action="store_true", help="仅拉取公开 Valve VRS（跳过 PandaScore）")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    aliases = load_aliases()

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    vrs = fetch_latest_valve_vrs(aliases)

    ps_token = "" if args.vrs_only else os.environ.get("PANDASCORE_TOKEN", "").strip()
    ps_data = fetch_pandascore_matches(ps_token, aliases) if ps_token else None

    ledger = update_immutable_ledger(out_dir, ps_data, vrs)

    feed_lite = {
        "schema": 3,
        "generatedAt": now_iso,
        "sources": {
            "schedule": "pandascore-free" if ps_data else "vrs-only",
            "vrs": f"valve-github-{vrs['date']}" if vrs else "none",
        },
        "event": {
            "title": (ps_data or {}).get("majorTitle") or "",
            "rows": (ps_data or {}).get("majorRows") or [],
        },
        "allLive": [r for r in ((ps_data or {}).get("allRows") or []) if r["status"] == "live"],
        "liveCount": (ps_data or {}).get("liveCount", 0),
        "vrs": vrs,
    }

    (out_dir / "feed-lite.json").write_text(json.dumps(feed_lite, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    if vrs:
        (out_dir / "vrs.json").write_text(json.dumps(vrs, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (out_dir / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    write_status_page(out_dir, feed_lite, vrs, ledger)

    print(
        f"[OK] Clutch Lab Cloud Feed generated at {out_dir}\n"
        f"  - VRS: {(vrs or {}).get('date', 'N/A')} ({(vrs or {}).get('count', 0)} teams)\n"
        f"  - PandaScore: {feed_lite['sources']['schedule']} (major={len(feed_lite['event']['rows'])}, live={feed_lite['liveCount']})\n"
        f"  - Ledger: {ledger['count']} immutable records"
    )


if __name__ == "__main__":
    main()
