"""Buscador de ofertas de arte 3D para videojuegos (JobSpy + portales de videojuegos + APIs de empleo + webs de estudios).

Uso: python buscador.py
Claves (variables de entorno, opcionales):
  ADZUNA_APP_ID, ADZUNA_APP_KEY, JOOBLE_KEY (solo si están activados en config)
  NTFY_TOPIC (para recibir avisos en el móvil con la app ntfy)
Salida:
  datos/ofertas.json   todas las ofertas vistas (histórico, sin repetir)
  datos/nuevas.json    las que aparecieron en esta ejecución
  OFERTAS.md           tabla legible de las ofertas vigentes
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

RAIZ = Path(__file__).parent
DATOS = RAIZ / "datos"
HOY = datetime.now(timezone.utc).date()
UA = {"User-Agent": "buscador-ofertas/1.0"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def sha_id(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:20]


def norm_empresa(n: str) -> str:
    n = re.sub(r"\(.*?\)", " ", (n or "").lower())
    n = re.sub(r"\b(studios?|games?|entertainment|interactive|s\.?a\.?|s\.?l\.?|sp\.? z o\.?o\.?|ltd|inc|gmbh|ab|bv)\b", " ", n)
    return re.sub(r"[^a-z0-9]+", "", n)


def fecha_iso(v) -> str | None:
    if v is None or v != v:  # None o NaN
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v / (1000 if v > 1e11 else 1), timezone.utc).date().isoformat()
        if isinstance(v, (date, datetime)):
            return v.isoformat()[:10]
        s = str(v)
        m = re.match(r"\d{4}-\d{2}-\d{2}", s)
        return m.group(0) if m else None
    except Exception:
        return None


def oferta(**k) -> dict:
    base = dict(empresa=None, puesto=None, url=None, fuente=None, pais=None,
                ubicacion=None, remoto=False, publicada=None, descripcion="", salario=None)
    base.update(k)
    base["descripcion"] = (base["descripcion"] or "")[:4000]
    return base


# ---------------------------------------------------------------- fuentes
def buscar_jobspy(cfg) -> list[dict]:
    try:
        from jobspy import scrape_jobs
    except ImportError:
        log("JobSpy no instalado; se omite")
        return []
    c = cfg["jobspy"]
    horas = cfg["dias_max"] * 24
    out = []
    limite = time.time() + 60 * c.get("minutos_max", 15)  # que JobSpy nunca se coma todo el tiempo del workflow
    for ub in c["ubicaciones"]:
        for termino in cfg["busquedas"]:
            if time.time() > limite:
                log("JobSpy: tiempo máximo alcanzado, sigo con el resto de fuentes")
                return out
            try:
                # Indeed no admite hours_old junto con is_remote: en las búsquedas en remoto
                # no se pasa hours_old y la antigüedad se filtra después en evaluar().
                extra = {"is_remote": True} if ub.get("remoto") else {"hours_old": horas}
                df = scrape_jobs(
                    site_name=c["sitios"], search_term=termino, location=ub["location"],
                    country_indeed=ub.get("country", "spain"),
                    results_wanted=c["resultados_por_busqueda"],
                    linkedin_fetch_description=True, description_format="markdown", verbose=0,
                    **extra,
                )
            except Exception as e:
                log(f"JobSpy error {termino}/{ub['location']}: {e}")
                continue
            df = df.astype(object).where(df.notna(), None)
            for r in df.to_dict("records"):
                url = r.get("job_url") or r.get("job_url_direct")
                if not url:
                    continue
                out.append(oferta(
                    empresa=r.get("company"), puesto=r.get("title"), url=r.get("job_url") or url,
                    candidatura_url=r.get("job_url_direct"),
                    fuente=str(r.get("site", "jobspy")).capitalize(), ubicacion=r.get("location"),
                    pais=ub["location"], remoto=bool(r.get("is_remote")) or ub.get("remoto", False),
                    publicada=fecha_iso(r.get("date_posted")), descripcion=r.get("description") or "",
                ))
            time.sleep(2)
    log(f"JobSpy: {len(out)}")
    return out


def buscar_adzuna(cfg) -> list[dict]:
    if not (cfg.get("fuentes") or {}).get("adzuna", True):
        log("Adzuna desactivado en config")
        return []
    app_id, app_key = os.getenv("ADZUNA_APP_ID"), os.getenv("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        log("Adzuna sin claves; se omite")
        return []
    out = []
    for pais in cfg["adzuna"]["paises"]:
        for termino in cfg["busquedas"]:
            url = f"https://api.adzuna.com/v1/api/jobs/{pais}/search/1"
            params = dict(app_id=app_id, app_key=app_key, what_phrase=termino,
                          max_days_old=cfg["dias_max"], results_per_page=50, sort_by="date")
            try:
                r = requests.get(url, params=params, headers=UA, timeout=30)
                r.raise_for_status()
                res = r.json().get("results", [])
            except Exception as e:
                log(f"Adzuna error {pais}/{termino}: {e}")
                continue
            for j in res:
                out.append(oferta(
                    empresa=(j.get("company") or {}).get("display_name"), puesto=j.get("title"),
                    url=j.get("redirect_url"), fuente="Adzuna", pais=pais.upper(),
                    ubicacion=(j.get("location") or {}).get("display_name"),
                    publicada=fecha_iso(j.get("created")), descripcion=j.get("description", ""),
                    salario=j.get("salary_min"),
                ))
            time.sleep(1)
    log(f"Adzuna: {len(out)}")
    return out


def buscar_jooble(cfg) -> list[dict]:
    if not (cfg.get("fuentes") or {}).get("jooble", True):
        log("Jooble desactivado en config")
        return []
    key = os.getenv("JOOBLE_KEY")
    if not key:
        log("Jooble sin clave; se omite")
        return []
    out = []
    for ub in cfg["jooble"]["ubicaciones"]:
        for termino in cfg["busquedas"]:
            try:
                r = requests.post(f"https://jooble.org/api/{key}", headers=UA, timeout=30,
                                  json={"keywords": termino, "location": ub, "page": "1"})
                r.raise_for_status()
                res = r.json().get("jobs", [])
            except Exception as e:
                log(f"Jooble error {ub}/{termino}: {e}")
                continue
            for j in res:
                out.append(oferta(
                    empresa=j.get("company"), puesto=re.sub("<[^>]+>", "", j.get("title") or ""),
                    url=j.get("link"), fuente="Jooble", pais=ub, ubicacion=j.get("location"),
                    remoto=ub.lower() == "remote" or "remote" in (j.get("type") or "").lower(),
                    publicada=fecha_iso(j.get("updated")),
                    descripcion=re.sub("<[^>]+>", "", j.get("snippet") or ""),
                    salario=j.get("salary") or None,
                ))
            time.sleep(1)
    log(f"Jooble: {len(out)}")
    return out


# ---------------------------------------------------------------- portales de empleo de videojuegos
UA_WEB = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def _get(url, **kw):
    r = requests.get(url, headers=UA_WEB, timeout=30, **kw)
    r.raise_for_status()
    return r.text


def _txt(h: str) -> str:
    h = re.sub(r"<[^>]+>", " ", h or "")
    for a, b in (("&amp;", "&"), ("&#43;", "+"), ("&#38;", "&"), ("&#039;", "'"), ("&quot;", '"'), ("&lt;", "<"), ("&gt;", ">"), ("&nbsp;", " ")):
        h = h.replace(a, b)
    return re.sub(r"\s+", " ", h).strip()


def _rss_fecha(s: str) -> str | None:
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except Exception:
            pass
    return None


def _hace(s: str) -> str | None:
    """'15 days ago', '<1d', '3d', '2 weeks ago' -> fecha ISO aproximada."""
    s = (s or "").lower()
    if "<1d" in s or "today" in s or "hour" in s or "minute" in s:
        return HOY.isoformat()
    m = re.search(r"(\d+)\s*(d|day|w|week|mo|month)", s)
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2)
    dias = n * (30 if u.startswith("mo") else 7 if u.startswith("w") else 1)
    return (HOY - timedelta(days=dias)).isoformat()


def buscar_portales(cfg) -> list[dict]:
    activos = cfg.get("portales") or {}
    out = []

    if activos.get("remotegamejobs", True):  # RSS con las últimas ofertas en remoto
        try:
            x = _get("https://remotegamejobs.com/feed.rss")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                t = _txt((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
                m = re.match(r"(.+?) is hiring (.+?)(?: \(Remote Job\))?$", t)
                link = (re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1].strip()
                if not (m and link):
                    continue
                out.append(oferta(empresa=m.group(1), puesto=m.group(2), url=link, fuente="RemoteGameJobs",
                                  pais="Remoto", ubicacion="Remoto", remoto=True,
                                  publicada=_rss_fecha((re.search(r"<pubDate>(.*?)</pubDate>", it) or [None, ""])[1]),
                                  descripcion=_txt((re.search(r"<description>(.*?)</description>", it, re.S) or [None, ""])[1])))
        except Exception as e:
            log(f"RemoteGameJobs error: {e}")

    if activos.get("workwithindies", True):  # RSS de Work With Indies (indies, mucho remoto y freelance)
        try:
            x = _get("https://www.workwithindies.com/careers/rss.xml")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                t = _txt((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
                m = re.match(r"(.+?) is hiring an? (.+?) to work from (.+)$", t)
                link = (re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1].strip()
                if not (m and link):
                    continue
                lugar = m.group(3).strip()
                rem = lugar.lower() in ("anywhere", "remote", "worldwide")
                out.append(oferta(empresa=m.group(1), puesto=m.group(2), url=link, fuente="Work With Indies",
                                  pais="Remoto" if rem else lugar, ubicacion=lugar, remoto=rem,
                                  publicada=_rss_fecha((re.search(r"<pubDate>(.*?)</pubDate>", it) or [None, ""])[1]),
                                  descripcion=_txt((re.search(r"<description>(.*?)</description>", it, re.S) or [None, ""])[1])))
        except Exception as e:
            log(f"Work With Indies error: {e}")

    if activos.get("stratos", True):  # RSS de ofertas de Stratos (España)
        try:
            x = _get("https://stratos-ad.com/rss?source=jobs")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                t = _txt((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
                m = re.match(r"(.+?) busca (.+)$", t)
                link = (re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1].strip()
                if not (m and link):
                    continue
                desc = _txt(re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(r"<description>(.*?)</description>", it, re.S) or [None, ""])[1]))
                loc = re.search(r"(?:Localizaci[oó]n|Ubicaci[oó]n|Ciudad)\s*:\s*([^.<]{2,60})", desc)
                out.append(oferta(empresa=m.group(1), puesto=m.group(2).strip(), url=link, fuente="Stratos",
                                  pais="España", ubicacion=loc.group(1).strip() if loc else "España",
                                  remoto="remoto" in desc.lower() or "teletrabajo" in desc.lower(),
                                  publicada=_rss_fecha((re.search(r"<pubDate>(.*?)</pubDate>", it) or [None, ""])[1]),
                                  descripcion=desc))
        except Exception as e:
            log(f"Stratos error: {e}")

    if activos.get("gamejobs_co", True):  # buscador de gamejobs.co
        vistos = set()
        for termino in cfg["busquedas"]:
            try:
                x = _get("https://gamejobs.co/search", params={"q": termino})
            except Exception as e:
                log(f"gamejobs.co error {termino}: {e}")
                continue
            for b in re.findall(r'<div class="job">(.*?)</form>', x, re.S):
                a = re.search(r'<a class="title" href="([^"]+)">(.*?)</a>', b, re.S)
                if not a or a.group(1) in vistos:
                    continue
                vistos.add(a.group(1))
                emp = re.search(r'class="c">(.*?)</a>', b, re.S)
                ubi = re.search(r'class="w">(.*?)</a>', b, re.S)
                cuando = re.search(r"·\s*([^·<]*ago)", b)
                out.append(oferta(empresa=_txt(emp.group(1)) if emp else None, puesto=_txt(a.group(2)),
                                  url="https://gamejobs.co" + a.group(1), fuente="GameJobs.co",
                                  ubicacion=_txt(ubi.group(1)) if ubi else None, pais=_txt(ubi.group(1)) if ubi else None,
                                  remoto="remote" in (_txt(ubi.group(1)) if ubi else "").lower(),
                                  publicada=_hace(cuando.group(1)) if cuando else None))
            time.sleep(1)

    if activos.get("gamesindustry", True):  # jobs.gamesindustry.biz
        vistos = set()
        for termino in cfg["busquedas"]:
            try:
                x = _get("https://jobs.gamesindustry.biz/jobs", params={"keywords": termino})
            except Exception as e:
                log(f"GamesIndustry error {termino}: {e}")
                continue
            for art in re.findall(r'<article id="node-\d+".*?</article>', x, re.S):
                a = re.search(r'<h2 class="node__title">\s*<a href="([^"]+)"[^>]*>(.*?)</a>', art, re.S)
                if not a or a.group(1) in vistos:
                    continue
                vistos.add(a.group(1))
                emp = re.search(r'job-organization"><a[^>]*>(.*?)</a>', art, re.S)
                ubi = re.search(r'<div class="location">\s*<span>(.*?)</span>', art, re.S)
                fec = re.search(r'<span class="date">\s*([^,<]+)', art)
                pub = None
                if fec:
                    try:
                        pub = datetime.strptime(fec.group(1).strip(), "%d %b %Y").date().isoformat()
                    except Exception:
                        pass
                u = _txt(ubi.group(1)) if ubi else None
                out.append(oferta(empresa=_txt(emp.group(1)) if emp else None, puesto=_txt(a.group(2)), url=a.group(1),
                                  fuente="GamesIndustry.biz", ubicacion=u, pais=u, remoto="remote" in (u or "").lower(),
                                  publicada=pub))
            time.sleep(1)

    if activos.get("grackle", True):  # últimas ofertas de Grackle (agrega webs de estudios)
        try:
            x = _get("https://gracklehq.com/jobs")
            for a, t, eu, cuando in re.findall(r'<a href="(/rd/\d+)"[^>]*>(.*?)</a>\s*<div>(.*?)</div>\s*<div class="bottomright">(.*?)</div>', x, re.S):
                eu = _txt(eu)
                emp, _, ubi = eu.partition(" - ")
                out.append(oferta(empresa=emp, puesto=_txt(t), url="https://gracklehq.com" + a, fuente="Grackle",
                                  ubicacion=ubi or None, pais=ubi or None, remoto="remote" in eu.lower(),
                                  publicada=_hace(_txt(cuando))))
        except Exception as e:
            log(f"Grackle error: {e}")

    log(f"Portales: {len(out)}")
    return out


# ---------------------------------------------------------------- webs de empleo de estudios concretos
def buscar_estudios(cfg) -> list[dict]:
    """Lee directamente las ofertas de los estudios de 'estudios_vigilados' (APIs públicas de sus plataformas de empleo)."""
    out = []
    for e in cfg.get("estudios_vigilados") or []:
        nombre, ats, slug = e.get("nombre"), (e.get("plataforma") or "").lower(), e.get("id")
        try:
            if ats == "workable":
                d = requests.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", headers=UA_WEB, timeout=30).json()
                for j in d.get("jobs") or []:
                    lugar = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
                    out.append(oferta(empresa=nombre, puesto=j.get("title"), url=j.get("url") or j.get("shortlink"),
                                      fuente=f"Web de {nombre}", pais=j.get("country") or "", ubicacion=lugar,
                                      remoto=bool(j.get("telecommuting")), publicada=fecha_iso(j.get("published_on"))))
            elif ats == "smartrecruiters":
                cont, off = [], 0
                while off < 600:
                    d = requests.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={off}", headers=UA, timeout=30).json()
                    cont += d.get("content") or []
                    off += 100
                    if off >= (d.get("totalFound") or 0):
                        break
                for j in cont:
                    loc = j.get("location") or {}
                    out.append(oferta(empresa=nombre, puesto=j.get("name"),
                                      url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
                                      fuente=f"Web de {nombre}", pais=(loc.get("country") or "").upper(),
                                      ubicacion=loc.get("fullLocation") or loc.get("city") or "",
                                      remoto=bool(loc.get("remote")), publicada=fecha_iso(j.get("releasedDate"))))
            elif ats == "greenhouse":
                r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", headers=UA, timeout=30)
                if r.status_code == 404:  # algunos estudios europeos están en el host de la UE
                    r = requests.get(f"https://boards-api.eu.greenhouse.io/v1/boards/{slug}/jobs", headers=UA, timeout=30)
                d = r.json()
                for j in d.get("jobs") or []:
                    lugar = (j.get("location") or {}).get("name") or ""
                    out.append(oferta(empresa=nombre, puesto=j.get("title"), url=j.get("absolute_url"),
                                      fuente=f"Web de {nombre}", pais=lugar, ubicacion=lugar,
                                      remoto="remote" in lugar.lower(), publicada=fecha_iso(j.get("updated_at"))))
            elif ats == "lever":
                r = requests.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", headers=UA, timeout=30)
                if r.status_code == 404 or r.text.strip() in ("[]", ""):  # host de la UE
                    r2 = requests.get(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json", headers=UA, timeout=30)
                    if r2.ok:
                        r = r2
                d = r.json() if r.ok else []
                for j in d or []:
                    lugar = (j.get("categories") or {}).get("location") or ""
                    out.append(oferta(empresa=nombre, puesto=j.get("text"), url=j.get("hostedUrl"),
                                      fuente=f"Web de {nombre}", pais=lugar, ubicacion=lugar,
                                      remoto=(j.get("workplaceType") == "remote"), publicada=fecha_iso(j.get("createdAt")),
                                      descripcion=j.get("descriptionPlain") or ""))
            elif ats == "ashby":
                d = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", headers=UA, timeout=30).json()
                for j in d.get("jobs") or []:
                    lugar = j.get("location") or ""
                    out.append(oferta(empresa=nombre, puesto=j.get("title"), url=j.get("jobUrl"),
                                      fuente=f"Web de {nombre}", pais=lugar, ubicacion=lugar,
                                      remoto=bool(j.get("isRemote")), publicada=fecha_iso(j.get("publishedAt")),
                                      descripcion=j.get("descriptionPlain") or ""))
            elif ats == "personio":
                x = _get(f"https://{slug}.jobs.personio.de/xml")
                for it in re.findall(r"<position>(.*?)</position>", x, re.S):
                    def g(t, it=it):
                        return _txt((re.search(rf"<{t}>(.*?)</{t}>", it, re.S) or [None, ""])[1])
                    out.append(oferta(empresa=nombre, puesto=g("name"),
                                      url=f"https://{slug}.jobs.personio.de/job/{g('id')}",
                                      fuente=f"Web de {nombre}", pais=g("office"), ubicacion=g("office"),
                                      publicada=fecha_iso(g("createdAt")), descripcion=g("value")))
            elif ats == "teamtailor":
                x = _get(f"https://{slug}/jobs.rss" if "." in slug else f"https://{slug}.teamtailor.com/jobs.rss")
                for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                    def g(t, it=it):
                        return _txt((re.search(rf"<{t}>(.*?)</{t}>", it, re.S) or [None, ""])[1])
                    lugar = ", ".join(v for v in (g("tt:city"), g("tt:country")) if v)
                    rs = g("remoteStatus").lower()
                    out.append(oferta(empresa=nombre, puesto=g("title"), url=g("link"),
                                      fuente=f"Web de {nombre}", pais=g("tt:country"), ubicacion=lugar,
                                      remoto=rs in ("fully", "hybrid"), publicada=_rss_fecha(g("pubDate")),
                                      descripcion=g("description")))
            elif ats == "breezy":
                d = requests.get(f"https://{slug}.breezy.hr/json", headers=UA_WEB, timeout=30).json()
                for j in d or []:
                    loc = j.get("location") or {}
                    pais = (loc.get("country") or {}).get("name") or ""
                    out.append(oferta(empresa=nombre, puesto=j.get("name"), url=j.get("url"),
                                      fuente=f"Web de {nombre}", pais=pais, ubicacion=loc.get("name") or pais,
                                      remoto=bool(loc.get("is_remote")), publicada=fecha_iso(j.get("published_date"))))
            elif ats == "recruitee":
                d = requests.get(f"https://{slug}.recruitee.com/api/offers/", headers=UA, timeout=30).json()
                for j in d.get("offers") or []:
                    lugar = ", ".join(v for v in (j.get("city"), j.get("country")) if v)
                    out.append(oferta(empresa=nombre, puesto=j.get("title"), url=j.get("careers_url"),
                                      fuente=f"Web de {nombre}", pais=j.get("country") or "", ubicacion=lugar,
                                      remoto=bool(j.get("remote")), publicada=fecha_iso(j.get("published_at")),
                                      descripcion=_txt(j.get("description") or "") + " " + _txt(j.get("requirements") or "")))
            elif ats == "bamboohr":
                d = requests.get(f"https://{slug}.bamboohr.com/careers/list", headers=UA_WEB, timeout=30).json()
                for j in d.get("result") or []:
                    loc = j.get("location") or {}
                    lugar = ", ".join(v for v in (loc.get("city"), loc.get("state")) if v)
                    out.append(oferta(empresa=nombre, puesto=j.get("jobOpeningName"),
                                      url=f"https://{slug}.bamboohr.com/careers/{j.get('id')}",
                                      fuente=f"Web de {nombre}", pais=lugar, ubicacion=lugar,
                                      remoto=bool(j.get("isRemote"))))
            elif ats == "wp_talent":  # Room 8: API de WordPress con sus vacantes
                d = requests.get(f"https://{slug}/wp-json/wp/v2/talent?per_page=100", headers=UA_WEB, timeout=30).json()
                for j in d or []:
                    tit = _txt((j.get("title") or {}).get("rendered") or "")
                    cont = _txt((j.get("content") or {}).get("rendered") or "")
                    out.append(oferta(empresa=nombre, puesto=tit, url=j.get("link"), fuente=f"Web de {nombre}",
                                      pais="Remoto (países limitados)", ubicacion="Remoto (países limitados)", remoto=True,
                                      publicada=fecha_iso(j.get("date")), descripcion=cont))
            else:
                log(f"Plataforma desconocida para {nombre}: {ats}")
                continue
            time.sleep(3 if ats == "workable" else 1)
        except Exception as ex:
            log(f"{nombre} ({ats}) error: {ex}")
    log(f"Estudios vigilados: {len(out)} ofertas")
    return out


# ---------------------------------------------------------------- más portales y APIs gratis
def buscar_mas_portales(cfg) -> list[dict]:
    activos = cfg.get("portales") or {}
    out = []

    if activos.get("skillshot", True):  # Skillshot.pl: el portal de empleo de videojuegos de Polonia
        try:
            x = _get("https://www.skillshot.pl/jobs/feed/all/")
            for it in re.findall(r"<entry>(.*?)</entry>", x, re.S):
                t = _txt((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
                link = (re.search(r'<link[^>]*href="([^"]+)"', it) or [None, ""])[1]
                puesto, _, emp = t.rpartition(" dla ")
                if not puesto:
                    puesto, _, emp = t.rpartition(" at ")
                desc = _txt(re.sub(r"&lt;", "<", re.sub(r"&gt;", ">", (re.search(r"<content[^>]*>(.*?)</content>", it, re.S) or [None, ""])[1])))
                out.append(oferta(empresa=emp or None, puesto=puesto or t, url=link, fuente="Skillshot",
                                  pais="Poland", ubicacion="Polonia", remoto="zdaln" in desc.lower() or "remote" in desc.lower(),
                                  publicada=fecha_iso((re.search(r"<published>(.*?)</published>", it) or [None, ""])[1]),
                                  descripcion=desc))
        except Exception as e:
            log(f"Skillshot error: {e}")

    if activos.get("workplays", True):  # WorkPlays: portal polaco de gamedev
        try:
            x = _get("https://workplays.it/api/rss.xml")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                it = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", it, flags=re.S)
                def g(t, it=it):
                    return _txt((re.search(rf"<{t}>(.*?)</{t}>", it, re.S) or [None, ""])[1])
                lugar = ", ".join(v for v in (g("city"), g("country")) if v)
                out.append(oferta(empresa=g("companyName"), puesto=g("title"), url=g("link"), fuente="WorkPlays",
                                  pais=g("country") or "PL", ubicacion=lugar or "Polonia", remoto=g("remote") == "true",
                                  publicada=_rss_fecha(g("pubDate")), descripcion=g("description")))
        except Exception as e:
            log(f"WorkPlays error: {e}")

    if activos.get("afjv", True):  # AFJV: el mayor portal de empleo de videojuegos de Francia
        try:
            x = _get("https://emploi.afjv.com/rss.xml")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                it = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", it, flags=re.S)
                def g(t, it=it):
                    return _txt((re.search(rf"<{t}>(.*?)</{t}>", it, re.S) or [None, ""])[1])
                cats = [_txt(c) for c in re.findall(r"<category>(.*?)</category>", it, re.S)]
                lugar = next((c for c in cats if c not in ("CDI", "CDD", "Stage", "Alternance", "Freelance", "Infographie", "Programmation", "Game design", "Production", "Marketing", "Son", "Test", "Divers")), "France")
                out.append(oferta(empresa=None, puesto=g("title"), url=g("link"), fuente="AFJV", pais=lugar, ubicacion=lugar,
                                  remoto="télétravail" in g("description").lower(), publicada=_rss_fecha(g("pubDate")),
                                  descripcion=" ".join(cats) + " " + g("description")))
        except Exception as e:
            log(f"AFJV error: {e}")

    if activos.get("games_career", True):  # Games-Career: portal de empleo de videojuegos de Alemania (categoría de arte)
        try:
            x = _get("https://www.games-career.com/Joboffer/Art_and_Layout_and_Illustration")
            vistos = set()
            for link in re.findall(r'href="(https://www\.games-career\.com/Joboffer/(\d+)_[^"]+)"', x):
                url, _id = link
                if _id in vistos:
                    continue
                vistos.add(_id)
                slug = url.rsplit("/", 1)[1].split("_", 1)[1]
                puesto, _, emp = slug.rpartition("_")
                out.append(oferta(empresa=emp.replace("-", " "), puesto=puesto.replace("--", " - ").replace("-", " "), url=url,
                                  fuente="Games-Career", pais="Germany", ubicacion="Alemania"))
        except Exception as e:
            log(f"Games-Career error: {e}")

    if activos.get("dutch_games", True):  # Bolsa de empleo de la industria del videojuego de Países Bajos
        try:
            x = _get("https://www.dutchgamesindustry.nl/jobs")
            for bloque in x.split("company-name-heading")[1:]:
                emp = _txt((re.search(r">(.*?)</h3>", bloque, re.S) or [None, ""])[1])
                for href, tit, loc in re.findall(r"<a href='(/job/[^']+)' class='job-subitem'\s+data-title='([^']*)'\s+data-location='([^']*)'", bloque):
                    t = _txt((re.search(re.escape(href) + r".*?job-subitem-title'>(.*?)</div>", bloque, re.S) or [None, tit])[1])
                    out.append(oferta(empresa=emp, puesto=t, url="https://www.dutchgamesindustry.nl" + href, fuente="Dutch Games Industry",
                                      pais="Netherlands", ubicacion=(loc or "Países Bajos").title(), remoto="remote" in bloque[:2000].lower()))
        except Exception as e:
            log(f"Dutch Games Industry error: {e}")

    if activos.get("belgian_games", True):  # Bolsa de empleo de la industria del videojuego de Bélgica (API pública)
        try:
            pag = 1
            while pag <= 5:
                d = requests.get("https://gameindustry.be/api/jobs", params={"page": pag, "per_page": 50}, headers=UA_WEB, timeout=30).json()
                for j in d.get("data") or []:
                    dt = (j.get("descriptionTranslations") or {}).get("en") or j.get("description") or ""
                    rq = (j.get("requirementsTranslations") or {}).get("en") or ""
                    out.append(oferta(empresa=j.get("companyName"), puesto=j.get("title"),
                                      url=f"https://gameindustry.be/jobs/{j.get('slug')}", candidatura_url=j.get("applyUrl"),
                                      fuente="Belgian Games Industry", pais="Belgium", ubicacion=j.get("city") or "Bélgica",
                                      remoto=j.get("remotePolicy") == "remote", publicada=fecha_iso(j.get("publishedAt")),
                                      descripcion=_txt(dt + " " + rq)))
                if not (d.get("pagination") or {}).get("has_next"):
                    break
                pag += 1
        except Exception as e:
            log(f"Belgian Games Industry error: {e}")

    for clave, nombre, url, pais in (("serbia_sga", "Serbian Games Association", "https://sga.rs/?feed=job_feed", "Serbia"),
                                     ("suiza_sgda", "Swiss Game Developers Association", "https://www.sgda.ch/?feed=job_feed", "Switzerland")):
        if not activos.get(clave, True):
            continue
        try:  # bolsas de empleo de asociaciones (WordPress Job Manager)
            x = _get(url)
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                it = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", it, flags=re.S)
                def g(t, it=it):
                    return _txt((re.search(rf"<{t}>(.*?)</{t}>", it, re.S) or [None, ""])[1])
                lugar = g("job_listing:location") or pais
                out.append(oferta(empresa=g("job_listing:company") or None, puesto=g("title"), url=g("link"), fuente=nombre,
                                  pais=pais, ubicacion=lugar, remoto="remote" in (lugar + g("job_listing:job_type")).lower(),
                                  publicada=_rss_fecha(g("pubDate")), descripcion=g("description")))
        except Exception as e:
            log(f"{nombre} error: {e}")

    if activos.get("gamejobs_work", True):  # Game Artist Jobs (gamejobs.work): solo puestos de arte de videojuegos
        try:
            x = _get("https://gamejobs.work/jobs.rss")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                t = _txt((re.search(r"<title>(.*?)</title>", it, re.S) or [None, ""])[1])
                link = _txt((re.search(r"<link>(.*?)</link>", it, re.S) or [None, ""])[1])
                partes = [p.strip() for p in t.split(" - ")]
                puesto = partes[0]
                lugar = partes[-1] if len(partes) >= 3 else ""
                emp = " - ".join(partes[1:-1]) if len(partes) >= 3 else (partes[1] if len(partes) == 2 else None)
                out.append(oferta(empresa=emp, puesto=puesto, url=link, fuente="Game Artist Jobs", pais=lugar, ubicacion=lugar,
                                  remoto="remote" in lugar.lower(), publicada=_rss_fecha((re.search(r"<pubDate>(.*?)</pubDate>", it) or [None, ""])[1]),
                                  descripcion=_txt((re.search(r"<description>(.*?)</description>", it, re.S) or [None, ""])[1])))
        except Exception as e:
            log(f"Game Artist Jobs error: {e}")

    if activos.get("artstation", True):  # ArtStation Jobs (API JSON pública; casi todo arte)
        try:
            for pag in range(1, 4):
                d = requests.get("https://www.artstation.com/api/v2/jobs/public/jobs.json",
                                 params={"page": pag, "per_page": 50}, headers=dict(UA_WEB, Accept="application/json"), timeout=30).json()
                for j in d.get("data") or []:
                    locs = [((l.get("locality") or {}).get("formatted_name") or "") for l in (j.get("recruitment_localities") or [])]
                    lugar = "; ".join(x for x in locs if x) or ("Remoto" if j.get("work_remotely") else "")
                    out.append(oferta(empresa=j.get("company_name"), puesto=j.get("title"),
                                      url=f"https://www.artstation.com/jobs/{j.get('hash_id')}", fuente="ArtStation",
                                      pais=lugar, ubicacion=lugar, remoto=bool(j.get("work_remotely")),
                                      publicada=fecha_iso(j.get("created_at")),
                                      descripcion=f"{j.get('level') or ''} {_txt(j.get('description') or '')} {_txt(j.get('skills') or '')}"))
                if pag * 50 >= (d.get("total_count") or 0):
                    break
                time.sleep(1)
        except Exception as e:
            log(f"ArtStation error: {e}")

    if activos.get("notodoanimacion", True):  # notodoanimacion.es: ofertas de 3D y videojuegos en español
        try:
            x = _get("https://www.notodoanimacion.es/feed/?post_type=job_listing")
            for it in re.findall(r"<item>(.*?)</item>", x, re.S):
                it = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", it, flags=re.S)
                def g(t, it=it):
                    return _txt((re.search(rf"<{t}>(.*?)</{t}>", it, re.S) or [None, ""])[1])
                desc = g("description") + " " + g("content:encoded")
                out.append(oferta(empresa=None, puesto=g("title"), url=g("link"), fuente="notodoanimacion", pais="",
                                  ubicacion="", remoto="remot" in desc.lower(), publicada=_rss_fecha(g("pubDate")), descripcion=desc))
        except Exception as e:
            log(f"notodoanimacion error: {e}")

    if activos.get("ploger_alemania", True):  # Hoja de Tim Plöger con ofertas de estudios alemanes (CSV)
        try:
            import csv, io
            x = _get("https://docs.google.com/spreadsheets/d/1MvqHXAtXP_6ogtfrLM0g_RzGdJQyx5Q8mhPX4lZECkI/export?format=csv&gid=0")
            filas = list(csv.reader(io.StringIO(x)))
            cab = next((i for i, f in enumerate(filas) if f and f[0].strip() == "Company"), None)
            for f in filas[(cab or 0) + 1:]:
                if len(f) < 10 or not f[3].strip():
                    continue
                emp, _, cat, puesto, tipo, _, ciudad, rem, link, fecha = [c.strip() for c in f[:10]]
                pub = None
                m = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", fecha)
                if m:
                    pub = f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
                out.append(oferta(empresa=emp, puesto=puesto, url=link or f"https://docs.google.com/spreadsheets/d/1MvqHXAtXP_6ogtfrLM0g_RzGdJQyx5Q8mhPX4lZECkI#{emp}",
                                  fuente="Lista de Plöger (Alemania)", pais="Germany", ubicacion=ciudad or "Alemania",
                                  remoto=rem.lower().startswith(("y", "j")), publicada=pub, descripcion=f"{cat} {tipo}"))
        except Exception as e:
            log(f"Lista de Plöger error: {e}")

    if activos.get("rgda", True):  # RGDA: ofertas de los estudios de Rumanía en una página
        try:
            x = _get("https://rgda.ro/jobs/")
            for c in x.split('class="rgda-job-card"')[1:]:
                def a(n, c=c):
                    return html.unescape((re.search(rf'data-{n}="([^"]*)"', c) or [None, ""])[1])
                tit = _txt((re.search(r'rgda-job-title">(.*?)</h3>', c, re.S) or [None, a("title")])[1])
                emp = _txt((re.search(r'rgda-job-studio">(.*?)</div>', c, re.S) or [None, a("studio")])[1])
                link = (re.search(r'href="([^"]+)"[^>]*>\s*View Job', c) or [None, "https://rgda.ro/jobs/"])[1]
                lugar = a("location")
                out.append(oferta(empresa=emp, puesto=tit, url=link, fuente="RGDA (Rumanía)", pais=lugar or "Romania",
                                  ubicacion=lugar, remoto=a("work-type") == "remote", descripcion=f"{a('seniority')} {a('discipline')}"))
        except Exception as e:
            log(f"RGDA error: {e}")

    if activos.get("justjoin", True):  # justjoin.it categoría game (Polonia): título sacado de la dirección
        try:
            x = _get("https://justjoin.it/job-offers/all-locations/game")
            for slug in dict.fromkeys(re.findall(r'job-offer/([a-z0-9-]{10,160})', x)):
                tit = re.sub(r"-game(-[0-9a-f]{6,})?$", "", slug).replace("--", " · ").replace("-", " ")
                out.append(oferta(empresa=None, puesto=tit, url=f"https://justjoin.it/job-offer/{slug}", fuente="justjoin.it",
                                  pais="Poland", ubicacion="Polonia"))
        except Exception as e:
            log(f"justjoin.it error: {e}")

    if activos.get("ingamejob", True):  # InGameJob: muchas ofertas de Europa del Este y remoto
        for pag in range(1, 7):
            try:
                x = _get("https://ingamejob.com/en/jobs", params={"page": pag})
            except Exception as e:
                log(f"InGameJob error pág {pag}: {e}")
                break
            for b in x.split('employer-job-listing-single')[1:]:
                a = re.search(r'<h5>\s*<a href="([^"]+)">(.*?)</a>', b, re.S)
                if not a:
                    continue
                emp = re.search(r'la-building-o"></i>(.*?)</strong>', b, re.S)
                ubi = re.search(r'la-map-marker"></i>(.*?)</p>', b, re.S)
                cuando = re.search(r'la-clock-o"></i>\s*Posted (.*?)</p>', b, re.S)
                u = _txt(ubi.group(1)) if ubi else ""
                out.append(oferta(empresa=_txt(emp.group(1)) if emp else None, puesto=_txt(a.group(2)), url=a.group(1),
                                  fuente="InGameJob", pais=u, ubicacion=u, remoto="remote" in u.lower(),
                                  publicada=_hace(_txt(cuando.group(1))) if cuando else None))
            time.sleep(1)

    if activos.get("80lv", True):  # 80 Level Jobs (API pública)
        for pag in range(1, 9):
            try:
                d = requests.get("https://80.lv/api/jobs", params={"page": pag}, headers=UA_WEB, timeout=30).json()["jobs"]
            except Exception as e:
                log(f"80 Level error pág {pag}: {e}")
                break
            for j in d.get("items") or []:
                lugar = ", ".join(v for v in (j.get("city"), j.get("country")) if v)
                pub = None
                try:
                    pub = datetime.strptime(j.get("date") or "", "%b %d, %Y").date().isoformat()
                except Exception:
                    pass
                out.append(oferta(empresa=(j.get("company") or {}).get("title"), puesto=(j.get("title") or "").strip(),
                                  url=f"https://80.lv/jobs/{j.get('slug')}", fuente="80 Level", pais=j.get("country"),
                                  ubicacion=lugar, remoto="remote" in f"{lugar} {j.get('job_type')}".lower(),
                                  publicada=pub, descripcion=_txt(j.get("description") or "")))
            if not d.get("items"):
                break
            time.sleep(1)

    if activos.get("arbeitnow", True):  # Arbeitnow: Alemania y UE, API sin clave
        for pag in range(1, 6):
            try:
                d = requests.get("https://www.arbeitnow.com/api/job-board-api", params={"page": pag}, headers=UA, timeout=30).json()
            except Exception as e:
                log(f"Arbeitnow error pág {pag}: {e}")
                break
            for j in d.get("data") or []:
                out.append(oferta(empresa=j.get("company_name"), puesto=j.get("title"), url=j.get("url"),
                                  fuente="Arbeitnow", pais=j.get("location"), ubicacion=j.get("location"),
                                  remoto=bool(j.get("remote")), publicada=fecha_iso(j.get("created_at")),
                                  descripcion=_txt(j.get("description") or "")))
            time.sleep(1)

    if activos.get("remoto_apis", True):  # APIs de empleo en remoto: Himalayas, Remotive, Jobicy y Remote OK
        for termino in cfg["busquedas"]:
            try:
                d = requests.get("https://himalayas.app/jobs/api/search", params={"q": termino}, headers=UA, timeout=30).json()
                for j in d.get("jobs") or []:
                    lugar = ", ".join(j.get("locationRestrictions") or []) or "Remoto"
                    out.append(oferta(empresa=j.get("companyName"), puesto=j.get("title"), url=j.get("applicationLink"),
                                      fuente="Himalayas", pais=lugar, ubicacion=lugar, remoto=True,
                                      publicada=fecha_iso(j.get("pubDate")), descripcion=_txt(j.get("description") or "")))
            except Exception as e:
                log(f"Himalayas error {termino}: {e}")
            try:
                d = requests.get("https://remotive.com/api/remote-jobs", params={"search": termino}, headers=UA, timeout=30).json()
                for j in d.get("jobs") or []:
                    lugar = j.get("candidate_required_location") or "Remoto"
                    out.append(oferta(empresa=j.get("company_name"), puesto=j.get("title"), url=j.get("url"),
                                      fuente="Remotive", pais=lugar, ubicacion=lugar, remoto=True,
                                      publicada=fecha_iso(j.get("publication_date")), descripcion=_txt(j.get("description") or "")))
            except Exception as e:
                log(f"Remotive error {termino}: {e}")
            time.sleep(1)
        try:
            d = requests.get("https://jobicy.com/api/v2/remote-jobs", params={"count": 50, "tag": "3d"}, headers=UA, timeout=30).json()
            for j in d.get("jobs") or []:
                lugar = j.get("jobGeo") or "Remoto"
                out.append(oferta(empresa=j.get("companyName"), puesto=_txt(j.get("jobTitle")), url=j.get("url"),
                                  fuente="Jobicy", pais=lugar, ubicacion=lugar, remoto=True,
                                  publicada=fecha_iso(j.get("pubDate")), descripcion=_txt(j.get("jobDescription") or "")))
        except Exception as e:
            log(f"Jobicy error: {e}")
        try:
            d = requests.get("https://remoteok.com/api", headers=UA_WEB, timeout=30).json()
            for j in d[1:]:
                lugar = j.get("location") or "Remoto"
                out.append(oferta(empresa=j.get("company"), puesto=j.get("position"), url=j.get("url"),
                                  fuente="Remote OK", pais=lugar, ubicacion=lugar, remoto=True,
                                  publicada=fecha_iso(j.get("date")), descripcion=_txt(j.get("description") or "")))
        except Exception as e:
            log(f"Remote OK error: {e}")

    log(f"Más portales: {len(out)}")
    return out


# ---------------------------------------------------------------- avisos al móvil
def avisar(nuevas: list[dict], cfg):
    """Manda un aviso al móvil con ntfy (https://ntfy.sh) si hay ofertas nuevas buenas."""
    topic = os.getenv("NTFY_TOPIC")
    if not topic:
        return
    minimo = (cfg.get("avisos") or {}).get("encaje_minimo", 4)
    buenas = [o for o in nuevas if o["encaje"] >= minimo]
    if not buenas:
        return
    for o in buenas[:15]:
        lugar = (o.get("ubicacion") or o.get("pais") or "") + (" (remoto)" if o.get("remoto") else "")
        try:
            requests.post(f"https://ntfy.sh/{topic}", timeout=20,
                          data=f"{o['empresa'] or '?'} · {lugar}\n{o['fuente']}".encode("utf-8"),
                          headers={"Title": f"{'★' * o['encaje']} {o['puesto']}".encode("utf-8"),
                                   "Click": o["url"], "Tags": "video_game"})
        except Exception as e:
            log(f"ntfy error: {e}")
    if len(buenas) > 15:
        try:
            requests.post(f"https://ntfy.sh/{topic}", timeout=20,
                          data=f"Y {len(buenas) - 15} más en OFERTAS.md".encode("utf-8"),
                          headers={"Title": "Más ofertas nuevas"})
        except Exception:
            pass


# ---------------------------------------------------------------- filtros
def contiene(texto: str, palabras) -> str | None:
    t = f" {texto.lower()} "
    for p in palabras:
        if re.search(r"(?<![a-z0-9])" + re.escape(p.lower()), t):
            return p
    return None


def anios_pedidos(desc: str) -> int | None:
    m = re.findall(r"(\d{1,2})\s*\+?\s*(?:-\s*\d+\s*)?(?:years|yrs|year|años|lat)", desc.lower())
    nums = [int(x) for x in m if 0 < int(x) < 20]
    return min(nums) if nums else None


def evaluar(o: dict, cfg) -> tuple[bool, str]:
    f = cfg["filtros"]
    titulo = (o["puesto"] or "")
    if not contiene(titulo, f["titulo_incluye"]):
        return False, "título no es de arte 3D"
    if (p := contiene(titulo, f["titulo_excluye"])) and not (p.strip() == "concept" and "3d" in titulo.lower()):
        return False, f"título excluido ({p.strip()})"
    texto = f"{o['empresa'] or ''} {o['descripcion']}"
    if (p := contiene(texto, f["sector_excluye"])):
        return False, f"sector excluido ({p})"
    lugar = f"{o.get('ubicacion') or ''} {o.get('pais') or ''}"
    for p in f.get("lugares_excluye") or []:
        if re.search(r"(?<![a-z])" + re.escape(p.lower()) + r"(?![a-z])", lugar.lower()):
            return False, f"lugar excluido ({p})"
    if re.search(r",\s*(ca|ny|tx|wa|fl|nc|oh|al|ks|ma|il|ga|az|ut|mi|pa|nj|va|md|mn|co|or)\s*$", (o.get("ubicacion") or "").lower()):
        return False, "lugar excluido (EEUU)"
    for idioma in f.get("idiomas_excluyen") or []:  # idiomas que piden como requisito y Guille no habla
        i = re.escape(idioma.lower())
        req = r"(?:b2|c1|c2|native|fluent|fluency|required|mandatory|proficien|level|nivel)"
        d = o["descripcion"].lower()
        if re.search(i + r"[^.\n]{0,25}" + req, d) or re.search(req + r"[^.\n]{0,25}" + i, d):
            return False, f"pide {idioma}"
    if (p := contiene(f"{o['descripcion']} {lugar}", f.get("restringido_excluye") or [])):
        return False, f"solo para otro país ({p})"
    a = anios_pedidos(o["descripcion"])
    if a and a >= f["anios_max"]:
        return False, f"pide {a}+ años"
    if o["publicada"]:
        if date.fromisoformat(o["publicada"]) < HOY - timedelta(days=cfg["dias_max"]):
            return False, "antigua"
    return True, ""


def encaje(o: dict, cfg) -> int:
    t = (o["puesto"] or "").lower()
    d = o["descripcion"].lower()
    s = 3
    if any(k in t for k in ("hard surface", "hard-surface", "vehicle", "prop", "environment", "weapon")):
        s += 1
    if "junior" in t or "jr" in t:
        s += 1
    if any(k in d for k in ("unreal", "ue5", "substance", "realistic", "hard surface", "modular")):
        s += 1
    if contiene(d, cfg["filtros"]["idiomas_penalizan"]):
        s -= 1
    if any(k in d for k in ("stylized", "stylised", "cartoon")) and "realistic" not in d:
        s -= 1
    if (o["pais"] or "").lower() in ("poland", "pl"):
        s += 1
    return max(1, min(5, s))


# ---------------------------------------------------------------- principal
def main():
    cfg = yaml.safe_load((RAIZ / "config.yaml").read_text(encoding="utf-8"))
    DATOS.mkdir(exist_ok=True)
    ruta_hist = DATOS / "ofertas.json"
    historico: dict = json.loads(ruta_hist.read_text()) if ruta_hist.exists() else {}
    vistas_clave = {f"{norm_empresa(v['empresa'])}|{(v['puesto'] or '').lower().strip()}" for v in historico.values()}
    en_lista = {norm_empresa(e) for e in cfg.get("empresas_en_lista") or []}

    brutas = buscar_jobspy(cfg) + buscar_adzuna(cfg) + buscar_jooble(cfg) + buscar_portales(cfg) + buscar_mas_portales(cfg) + buscar_estudios(cfg)
    log(f"Total bruto: {len(brutas)}")

    nuevas, descartes = [], {}
    for o in brutas:
        if not o["url"] or not o["puesto"]:
            continue
        oid = sha_id(o["url"])
        clave = f"{norm_empresa(o['empresa'])}|{o['puesto'].lower().strip()}"
        if oid in historico or clave in vistas_clave:
            continue
        o["en_lista"] = norm_empresa(o["empresa"]) in en_lista
        if o["en_lista"] and cfg.get("ocultar_empresas_en_lista"):
            descartes["empresa ya en tu lista"] = descartes.get("empresa ya en tu lista", 0) + 1
            continue
        ok, motivo = evaluar(o, cfg)
        if not ok:
            descartes[motivo] = descartes.get(motivo, 0) + 1
            continue
        o["id"] = oid
        o["encaje"] = encaje(o, cfg)
        o["encontrada"] = HOY.isoformat()
        o["anios"] = anios_pedidos(o["descripcion"])
        vistas_clave.add(clave)
        historico[oid] = o
        nuevas.append(o)

    nuevas.sort(key=lambda x: (-x["encaje"], x["publicada"] or ""), reverse=False)
    ruta_hist.write_text(json.dumps(historico, ensure_ascii=False, indent=1))
    (DATOS / "nuevas.json").write_text(json.dumps(
        {"fecha": HOY.isoformat(), "brutas": len(brutas), "nuevas": nuevas, "descartes": descartes},
        ensure_ascii=False, indent=1))
    escribir_md(historico, cfg)
    avisar(nuevas, cfg)
    log(f"Nuevas: {len(nuevas)} | Descartes: {descartes}")


def escribir_md(historico: dict, cfg):
    limite = (HOY - timedelta(days=cfg["dias_max"])).isoformat()
    vigentes = [o for o in historico.values() if (o["publicada"] or o["encontrada"]) >= limite]
    vigentes.sort(key=lambda o: (-o["encaje"], o["encontrada"]), reverse=False)
    filas = ["| Encaje | Puesto | Empresa | Lugar | Publicada | Encontrada | Fuente |",
             "|---|---|---|---|---|---|---|"]
    for o in vigentes:
        esc = lambda s: str(s or "").replace("|", "/")
        filas.append(f"| {'★' * o['encaje']} | [{esc(o['puesto'])}]({o['url']}) | {esc(o['empresa'])}{' (en tu lista)' if o.get('en_lista') else ''} | "
                     f"{esc(o['ubicacion'] or o['pais'])}{' (remoto)' if o['remoto'] else ''} | "
                     f"{o['publicada'] or '?'} | {o['encontrada']} | {o['fuente']} |")
    (RAIZ / "OFERTAS.md").write_text(
        f"# Ofertas vigentes\n\nActualizado: {HOY.isoformat()} · {len(vigentes)} ofertas de los últimos "
        f"{cfg['dias_max']} días.\n\n" + "\n".join(filas) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
