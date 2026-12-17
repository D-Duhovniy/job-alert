#!/usr/bin/env python3
"""
Job alert: опрашивает API джоб-бордов (Reed, Adzuna) и ATS-доски компаний
(Greenhouse, Lever, Ashby), оценивает релевантность вакансий и шлёт лучшие
новые в Telegram.

Запуск:
    python job_alert.py                 # обычный прогон (шлёт в Telegram)
    python job_alert.py --dry-run       # печатает в консоль, ничего не шлёт и не запоминает
    python job_alert.py --check         # проверяет, что слаги компаний в config.yaml рабочие
    python job_alert.py --test-telegram # шлёт тестовое сообщение в Telegram

Секреты берутся из переменных окружения:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   (обязательно для отправки)
    REED_API_KEY                           (необязательно, без него Reed пропускается)
    ADZUNA_APP_ID, ADZUNA_APP_KEY          (необязательно, без них Adzuna пропускается)
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATE_FILE = DATA_DIR / "state.json"
LOG_FILE = DATA_DIR / "jobs_log.csv"
CONFIG_FILE = BASE_DIR / "config.yaml"

USER_AGENT = "personal-job-alert/1.0 (single user, low frequency)"
TIMEOUT = 30

log = logging.getLogger("job_alert")


# --------------------------------------------------------------------------
# Модель вакансии
# --------------------------------------------------------------------------
@dataclass
class Job:
    source: str
    id: str
    title: str
    company: str
    location: str
    url: str
    description: str = ""
    posted_at: datetime | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_text: str = ""
    salary_predicted: bool = False
    applicants: int | None = None
    date_only: bool = False          # у Reed есть только дата публикации, без времени
    score: int = 0
    matched_skills: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"


# --------------------------------------------------------------------------
# Вспомогательные функции
# --------------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def strip_html(text: str) -> str:
    text = html.unescape(text or "")
    text = TAG_RE.sub(" ", text)
    return WS_RE.sub(" ", html.unescape(text)).strip()


def parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_epoch_ms(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def parse_ddmmyyyy(value) -> datetime | None:
    try:
        return datetime.strptime(value, "%d/%m/%Y").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def to_float(value) -> float | None:
    try:
        f = float(value)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def compile_patterns(patterns: list[str]) -> list[re.Pattern]:
    return [re.compile(p, re.IGNORECASE) for p in patterns or []]


def any_match(patterns: list[re.Pattern], text: str) -> bool:
    return any(p.search(text or "") for p in patterns)


SECRET_ENV = ("TELEGRAM_BOT_TOKEN", "REED_API_KEY", "ADZUNA_APP_ID", "ADZUNA_APP_KEY")


def redact(text: str) -> str:
    """Убирает ключи из текста ошибок (requests кладёт полный URL с app_key в сообщение)."""
    text = re.sub(r"(app_id|app_key)=[^&\s]+", r"\1=***", text)
    for name in SECRET_ENV:
        val = os.environ.get(name)
        if val:
            text = text.replace(val, "***")
    return text


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return s


# --------------------------------------------------------------------------
# Источники
# --------------------------------------------------------------------------
def fetch_greenhouse(session, slug: str, display_name: str | None = None) -> list[Job]:
    r = session.get(
        f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
        params={"content": "true"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        jobs.append(Job(
            source="greenhouse",
            id=f"{slug}-{j.get('id')}",
            title=j.get("title", ""),
            company=display_name or j.get("company_name") or slug,
            location=(j.get("location") or {}).get("name", ""),
            url=j.get("absolute_url", ""),
            description=strip_html(j.get("content", "")),
            posted_at=parse_iso(j.get("first_published") or j.get("updated_at")),
        ))
    return jobs


def fetch_lever(session, slug: str, display_name: str | None = None, eu: bool = False) -> list[Job]:
    host = "api.eu.lever.co" if eu else "api.lever.co"
    r = session.get(f"https://{host}/v0/postings/{slug}", params={"mode": "json"}, timeout=TIMEOUT)
    r.raise_for_status()
    jobs = []
    for j in r.json():
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        if j.get("workplaceType") == "remote" and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        sal = j.get("salaryRange") or {}
        desc = j.get("descriptionPlain") or strip_html(j.get("description", ""))
        for block in j.get("lists") or []:
            desc += " " + strip_html(block.get("content", ""))
        jobs.append(Job(
            source="lever",
            id=f"{slug}-{j.get('id')}",
            title=j.get("text", ""),
            company=display_name or slug,
            location=loc,
            url=j.get("hostedUrl", ""),
            description=desc,
            posted_at=parse_epoch_ms(j.get("createdAt")),
            salary_min=to_float(sal.get("min")) if sal.get("interval", "per-year-salary") == "per-year-salary" else None,
            salary_max=to_float(sal.get("max")) if sal.get("interval", "per-year-salary") == "per-year-salary" else None,
        ))
    return jobs


def fetch_ashby(session, slug: str, display_name: str | None = None) -> list[Job]:
    r = session.get(
        f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
        params={"includeCompensation": "true"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""]
        for sec in j.get("secondaryLocations") or []:
            locs.append(sec.get("location", ""))
        loc = ", ".join(x for x in locs if x)
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        jobs.append(Job(
            source="ashby",
            id=f"{slug}-{j.get('id')}",
            title=j.get("title", ""),
            company=display_name or slug,
            location=loc,
            url=j.get("jobUrl") or j.get("applyUrl", ""),
            description=j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", "")),
            posted_at=parse_iso(j.get("publishedAt")),
            salary_text=comp,
        ))
    return jobs


def fetch_reed(session, cfg: dict, api_key: str, query: str) -> list[Job]:
    jobs = []
    params = {
        "keywords": query,
        "locationName": cfg.get("location", "London"),
        "distanceFromLocation": cfg.get("distance_miles", 15),
        "resultsToTake": cfg.get("results_per_query", 100),
    }
    if cfg.get("minimum_salary"):
        params["minimumSalary"] = cfg["minimum_salary"]
    r = session.get("https://www.reed.co.uk/api/1.0/search", params=params,
                    auth=(api_key, ""), timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json().get("results", []):
        jobs.append(Job(
            source="reed",
            id=str(j.get("jobId")),
            title=j.get("jobTitle", ""),
            company=j.get("employerName", ""),
            location=j.get("locationName", ""),
            url=j.get("jobUrl", ""),
            description=strip_html(j.get("jobDescription", "")),
            posted_at=parse_ddmmyyyy(j.get("date")),
            salary_min=to_float(j.get("minimumSalary")),
            salary_max=to_float(j.get("maximumSalary")),
            applicants=j.get("applications"),
            date_only=True,
        ))
    return jobs


def fetch_adzuna(session, cfg: dict, app_id: str, app_key: str, query: str) -> list[Job]:
    jobs = []
    params = {
        "app_id": app_id,
        "app_key": app_key,
        "what": query,
        "where": cfg.get("location", "London"),
        "max_days_old": cfg.get("max_days_old", 2),
        "sort_by": "date",
        "results_per_page": 50,
        "content-type": "application/json",
    }
    r = session.get("https://api.adzuna.com/v1/api/jobs/gb/search/1", params=params, timeout=TIMEOUT)
    r.raise_for_status()
    for j in r.json().get("results", []):
        jobs.append(Job(
            source="adzuna",
            id=str(j.get("id")),
            title=strip_html(j.get("title", "")),
            company=(j.get("company") or {}).get("display_name", ""),
            location=(j.get("location") or {}).get("display_name", ""),
            url=j.get("redirect_url", ""),
            description=strip_html(j.get("description", "")),
            posted_at=parse_iso(j.get("created")),
            salary_min=to_float(j.get("salary_min")),
            salary_max=to_float(j.get("salary_max")),
            salary_predicted=str(j.get("salary_is_predicted")) == "1",
        ))
    return jobs


# --------------------------------------------------------------------------
# Фильтрация и оценка
# --------------------------------------------------------------------------
class Scorer:
    def __init__(self, cfg: dict):
        f = cfg["filters"]
        s = cfg["scoring"]
        self.title_include = compile_patterns(f["title_include"])
        self.title_exclude = compile_patterns(f["title_exclude"])
        self.location_include = compile_patterns(f["location_include"])
        self.location_exclude = compile_patterns(f["location_exclude"])
        self.company_exclude = compile_patterns(f.get("company_exclude", []))
        self.max_age = timedelta(hours=f.get("max_age_hours", 72))
        self.title_weights = [(re.compile(p, re.I), w) for p, w in s["title_weights"].items()]
        self.seniority_bonus = [(re.compile(p, re.I), w) for p, w in s.get("seniority_bonus", {}).items()]
        self.skills = [(name, re.compile(p, re.I), w) for name, (p, w) in
                       ((k, (v["pattern"], v["weight"])) for k, v in s["skills"].items())]
        self.penalties = [(re.compile(p, re.I), w, label) for label, (p, w) in
                          ((k, (v["pattern"], v["weight"])) for k, v in s.get("description_penalties", {}).items())]
        self.target_salary = s.get("target_min_salary")
        self.min_score = s.get("min_score", 40)

    def passes_filters(self, job: Job, now: datetime) -> tuple[bool, str]:
        if not any_match(self.title_include, job.title):
            return False, "title"
        if any_match(self.title_exclude, job.title):
            return False, "seniority"
        if any_match(self.company_exclude, job.company):
            return False, "company"
        if job.location and any_match(self.location_exclude, job.location) \
                and not re.search(r"london|united kingdom|\buk\b|england", job.location, re.I):
            return False, "location"
        if job.location and not any_match(self.location_include, job.location):
            return False, "location"
        if job.posted_at and now - job.posted_at > self.max_age:
            return False, "too_old"
        return True, ""

    def score(self, job: Job, now: datetime) -> int:
        pts = 0
        title = job.title
        text = f"{job.title} {job.description}"

        pts += max((w for p, w in self.title_weights if p.search(title)), default=0)
        for p, w in self.seniority_bonus:
            if p.search(title):
                pts += w
                job.notes.append("junior/entry")
                break

        for name, p, w in self.skills:
            if p.search(text):
                pts += w
                job.matched_skills.append(name)

        for p, w, label in self.penalties:
            if p.search(job.description):
                pts += w
                job.notes.append(label)

        if self.target_salary and (job.salary_max or job.salary_min):
            top = job.salary_max or job.salary_min
            if top < self.target_salary:
                pts -= 20
                job.notes.append("зарплата ниже цели")
            elif not job.salary_predicted:
                pts += 5

        if job.posted_at and job.date_only:
            if job.posted_at.date() == now.date():
                pts += 5
        elif job.posted_at:
            age = now - job.posted_at
            if age <= timedelta(hours=6):
                pts += 10
            elif age <= timedelta(hours=24):
                pts += 5

        if job.applicants is not None and job.applicants <= 10:
            pts += 5

        job.score = pts
        return pts


# --------------------------------------------------------------------------
# Состояние (что уже видели) и журнал
# --------------------------------------------------------------------------
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"seen": {}, "last_run": {}}


def save_state(state: dict, keep_days: int = 45) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    DATA_DIR.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=0, sort_keys=True), encoding="utf-8")


LOG_FIELDS = ["seen_at", "source", "company", "title", "location", "salary_min", "salary_max",
              "salary_text", "posted_at", "score", "skills", "sent", "url"]


def append_log(rows: list[tuple[Job, bool]]) -> None:
    if not rows:
        return
    DATA_DIR.mkdir(exist_ok=True)
    new_file = not LOG_FILE.exists()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with LOG_FILE.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_FIELDS)
        if new_file:
            w.writeheader()
        for job, sent in rows:
            w.writerow({
                "seen_at": now, "source": job.source, "company": job.company, "title": job.title,
                "location": job.location, "salary_min": job.salary_min or "", "salary_max": job.salary_max or "",
                "salary_text": job.salary_text, "posted_at": job.posted_at.isoformat() if job.posted_at else "",
                "score": job.score, "skills": "|".join(job.matched_skills), "sent": int(sent), "url": job.url,
            })


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------
def human_age(posted: datetime | None, now: datetime, date_only: bool = False) -> str:
    if not posted:
        return "дата неизвестна"
    if date_only:
        days = (now.date() - posted.date()).days
        return "сегодня" if days <= 0 else "вчера" if days == 1 else f"{days} дн назад"
    hours = (now - posted).total_seconds() / 3600
    if hours < 1:
        return "меньше часа назад"
    if hours < 24:
        return f"{int(hours)} ч назад"
    return f"{int(hours // 24)} дн назад"


def fmt_salary(job: Job) -> str:
    if job.salary_text:
        return job.salary_text
    lo, hi = job.salary_min, job.salary_max
    if not lo and not hi:
        return ""
    k = lambda v: f"£{v / 1000:.0f}k"
    s = f"{k(lo)}–{k(hi)}" if lo and hi and lo != hi else k(lo or hi)
    return s + (" (оценка)" if job.salary_predicted else "")


def format_message(job: Job, now: datetime) -> str:
    e = html.escape
    icon = "🔥" if job.score >= 70 else "🟢" if job.score >= 55 else "🟡"
    lines = [f"{icon} <b>{e(job.title)}</b>", f"🏢 {e(job.company)}"]
    meta = [f"📍 {e(job.location or 'локация не указана')}"]
    sal = fmt_salary(job)
    if sal:
        meta.append(f"💷 {e(sal)}")
    lines.append(" · ".join(meta))
    info = [f"🕒 {human_age(job.posted_at, now, job.date_only)}"]
    if job.applicants is not None:
        info.append(f"👥 откликов: {job.applicants}")
    info.append(f"⭐ {job.score}")
    lines.append(" · ".join(info))
    if job.matched_skills:
        lines.append("🧰 " + e(", ".join(job.matched_skills)))
    if "junior/entry" in job.notes:
        lines.append("🎯 junior/entry")
    warnings = [n for n in job.notes if n != "junior/entry"]
    if warnings:
        lines.append("⚠️ " + e(", ".join(warnings)))
    lines.append(f'<a href="{e(job.url, quote=True)}">Открыть вакансию</a> · {e(job.source)}')
    return "\n".join(lines)


def send_telegram(text: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    for attempt in range(3):
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=TIMEOUT,
        )
        if r.status_code == 429:
            time.sleep(int(r.json().get("parameters", {}).get("retry_after", 5)))
            continue
        r.raise_for_status()
        return
    r.raise_for_status()


# --------------------------------------------------------------------------
# Сбор со всех источников
# --------------------------------------------------------------------------
def due(state: dict, source: str, minutes: int, now: datetime) -> bool:
    last = parse_iso(state["last_run"].get(source))
    return last is None or now - last >= timedelta(minutes=minutes)


def collect(cfg: dict, state: dict, now: datetime, session) -> tuple[list[Job], dict, set]:
    jobs: list[Job] = []
    errors: dict[str, str] = {}
    ran: set[str] = set()
    src = cfg.get("sources", {})

    def run(name, fn, *args, **kwargs):
        ran.add(name)
        try:
            got = fn(session, *args, **kwargs)
            log.info("%-30s %4d вакансий", name, len(got))
            jobs.extend(got)
            return True
        except Exception as exc:  # один упавший источник не должен ронять весь прогон
            msg = re.sub(r"\?\S+", "", redact(str(exc)))
            log.warning("%s: ошибка: %s", name, msg)
            errors[name] = msg
            return False

    for company in cfg.get("companies", []) or []:
        ats, slug = company["ats"], company["slug"]
        name = company.get("name")
        if ats == "greenhouse":
            run(f"greenhouse/{slug}", fetch_greenhouse, slug, name)
        elif ats == "lever":
            run(f"lever/{slug}", fetch_lever, slug, name, company.get("eu", False))
        elif ats == "ashby":
            run(f"ashby/{slug}", fetch_ashby, slug, name)
        else:
            ran.add(slug)
            errors[slug] = f"неизвестный ats '{ats}'"
        time.sleep(0.5)

    reed = src.get("reed", {})
    if reed.get("enabled") and os.environ.get("REED_API_KEY"):
        if due(state, "reed", reed.get("min_interval_minutes", 30), now):
            ok = False
            for q in reed.get("queries", []):
                ok |= run(f"reed/{q}", fetch_reed, reed, os.environ["REED_API_KEY"], q)
                time.sleep(1)
            if ok:
                state["last_run"]["reed"] = now.isoformat()
    elif reed.get("enabled"):
        log.info("reed: нет REED_API_KEY, пропускаю")

    adz = src.get("adzuna", {})
    if adz.get("enabled") and os.environ.get("ADZUNA_APP_ID") and os.environ.get("ADZUNA_APP_KEY"):
        if due(state, "adzuna", adz.get("min_interval_minutes", 240), now):
            ok = False
            for q in adz.get("queries", []):
                ok |= run(f"adzuna/{q}", fetch_adzuna, adz, os.environ["ADZUNA_APP_ID"],
                          os.environ["ADZUNA_APP_KEY"], q)
                time.sleep(1)
            if ok:
                state["last_run"]["adzuna"] = now.isoformat()
    elif adz.get("enabled"):
        log.info("adzuna: нет ADZUNA_APP_ID/ADZUNA_APP_KEY, пропускаю")

    return jobs, errors, ran


def signature(job: Job) -> str:
    """Подпись компания+название: одна вакансия часто приходит и из Reed, и из Adzuna."""
    norm = lambda t: re.sub(r"\W+", "", (t or "").lower())
    return f"sig:{norm(job.company)}|{norm(job.title)}"


def dedupe_cross_source(jobs: list[Job]) -> tuple[list[Job], list[Job]]:
    """Возвращает (оставленные, дубликаты). Из дублей оставляем вариант с большим баллом."""
    best: dict[str, Job] = {}
    dropped: list[Job] = []
    for j in jobs:
        k = signature(j)
        if k not in best:
            best[k] = j
        elif j.score > best[k].score:
            dropped.append(best[k])
            best[k] = j
        else:
            dropped.append(j)
    return list(best.values()), dropped


# --------------------------------------------------------------------------
# Команды
# --------------------------------------------------------------------------
def cmd_run(cfg: dict, dry_run: bool) -> int:
    now = datetime.now(timezone.utc)
    state = load_state()
    session = make_session()
    scorer = Scorer(cfg)

    all_jobs, errors, ran = collect(cfg, state, now, session)

    fresh, rejected = [], {}
    for job in all_jobs:
        if job.key in state["seen"] or signature(job) in state["seen"]:
            continue
        ok, reason = scorer.passes_filters(job, now)
        if not ok:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        scorer.score(job, now)
        fresh.append(job)

    fresh, duplicates = dedupe_cross_source(fresh)
    fresh.sort(key=lambda j: j.score, reverse=True)
    to_send = [j for j in fresh if j.score >= scorer.min_score][: cfg["scoring"].get("max_per_run", 10)]

    log.info("Всего: %d, новых после фильтров: %d, к отправке: %d, отсеяно: %s",
             len(all_jobs), len(fresh), len(to_send), rejected)

    if dry_run:
        for job in fresh:
            mark = "SEND" if job in to_send else "skip"
            print(f"[{mark}] {job.score:>3}  {job.title} | {job.company} | {job.location} | "
                  f"{','.join(job.matched_skills)} | {job.url}")
        return 0

    sent_keys = set()
    for job in to_send:
        try:
            send_telegram(format_message(job, now))
            sent_keys.add(job.key)
            time.sleep(1)
        except Exception as exc:
            log.error("Telegram: не удалось отправить %s: %s", job.key, redact(str(exc)))

    # Запоминаем всё, что прошло фильтры: и отправленное, и слабое, чтобы не пересматривать.
    # Неотправленное из-за ошибки Telegram не запоминаем, попробуем в следующий раз.
    # Не прошедшие фильтры не запоминаем: если поменяешь config.yaml, они будут оценены заново.
    stamp = now.isoformat()
    failed = {j.key for j in to_send} - sent_keys
    logged = [j for j in fresh if j.key not in failed]
    for job in logged:
        state["seen"][job.key] = stamp
        state["seen"][signature(job)] = stamp
    for job in duplicates:
        if signature(job) not in {signature(f) for f in to_send if f.key in failed}:
            state["seen"][job.key] = stamp

    append_log([(j, j.key in sent_keys) for j in logged])

    # Об ошибках источников пишем только когда что-то сломалось впервые или починилось,
    # а не каждые 30 минут. Источники, которые в этот прогон не опрашивались, не трогаем.
    old = set(state.get("last_errors", []))
    new_fail = set(errors) - old
    recovered = (old & ran) - set(errors)
    current = (old - ran) | set(errors)
    if (new_fail or recovered) and cfg.get("notify_errors", True):
        parts = []
        if new_fail:
            parts.append("⚠️ Сломались источники:\n" + "\n".join(f"{n}: {errors[n]}" for n in sorted(new_fail)))
        if recovered:
            parts.append("✅ Снова работают: " + ", ".join(sorted(recovered)))
        try:
            send_telegram(html.escape("\n\n".join(parts)))
            state["last_errors"] = sorted(current)
        except Exception as exc:
            log.error("Telegram: не удалось отправить отчёт об ошибках: %s", redact(str(exc)))

    save_state(state, cfg.get("state_keep_days", 45))
    return 0


def cmd_check(cfg: dict) -> int:
    session = make_session()
    bad = 0
    fetchers = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}
    for c in cfg.get("companies", []) or []:
        try:
            fn = fetchers[c["ats"]]
            got = fn(session, c["slug"], c.get("name")) if c["ats"] != "lever" else \
                fn(session, c["slug"], c.get("name"), c.get("eu", False))
            status = "OK" if got else "OK, но 0 вакансий (проверь слаг)"
            print(f"{c['ats']:<11} {c['slug']:<25} {status:<35} {len(got)}")
        except Exception as exc:
            bad += 1
            print(f"{c['ats']:<11} {c['slug']:<25} ОШИБКА: {exc}")
    return 1 if bad else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Job alert → Telegram")
    parser.add_argument("--dry-run", action="store_true", help="печатать результат, ничего не отправлять")
    parser.add_argument("--check", action="store_true", help="проверить слаги компаний")
    parser.add_argument("--test-telegram", action="store_true", help="тестовое сообщение в Telegram")
    parser.add_argument("--config", default=str(CONFIG_FILE))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))

    if args.test_telegram:
        try:
            send_telegram("✅ Job alert подключён. Сюда будут приходить новые вакансии.")
            print("Отправлено.")
            return 0
        except Exception as exc:
            print(f"Ошибка Telegram: {redact(str(exc))}")
            return 1
    if args.check:
        return cmd_check(cfg)
    return cmd_run(cfg, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
