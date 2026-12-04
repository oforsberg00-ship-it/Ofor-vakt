"""
INSYNSVAKT - pushnotis till mobilen så fort någon i ledningen köper aktier i ett svenskt småbolag.

Körs var femte minut av GitHub Actions. Läser Finansinspektionens insynsregister (offentligt),
hittar nya köp, kollar bolagets storlek hos Yahoo Finance och skickar notis via ntfy.sh.
Varje notis loggas med kursen då, och kursen 1, 5 och 20 handelsdagar senare fylls i efter hand,
så att man kan se om notiserna faktiskt lönar sig.

  python insynsvakt.py           vanlig körning
  python insynsvakt.py --demo    testkörning med påhittad data, inga notiser skickas
"""

import argparse
import csv
import io
import json
import os
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

MAPP = Path(__file__).resolve().parent
DATA = MAPP / "data"
SEDDA = DATA / "sedda.json"
BOLAG = DATA / "bolag.json"
LOGG = DATA / "notiser.json"
KURSER = DATA / "kurser.json"
TICKERS_URL = "https://oforsberg00-ship-it.github.io/Ofor-invest/tickers.json"

INST = {
    "max_borsvarde_sek": 5e9,      # småbolag: högst 5 miljarder kr i börsvärde
    "min_belopp_sek": 50_000,      # minsta köp (summerat per bolag och körning) för att notis ska skickas
    "skicka_om_borsvarde_okant": True,   # t.ex. Spotlight-bolag som Yahoo saknar
    "dagar_bakat": 2,              # hur långt bak i publiceringsdatum vi läser
}
NYCKELROLLER = ("vd", "verkställande", "ordförande", "cfo", "ceo", "finanschef", "ekonomichef")
FI_URL = ("https://marknadssok.fi.se/Publiceringsklient/sv-SE/Search/Search?SearchFunctionType=Insyn"
          "&Utgivare=&PersonILedandeSt%C3%A4llningNamn=&Transaktionsdatum.From=&Transaktionsdatum.To="
          "&Publiceringsdatum.From={fran}&Publiceringsdatum.To={till}&button=export")
FI_BOLAG = "https://marknadssok.fi.se/Publiceringsklient/sv-SE/Search/Search?SearchFunctionType=Insyn&Utgivare={namn}"
AVANZA = "https://www.avanza.se/sok.html?query={namn}"
MANADER = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def logg(text):
    print(f"[{datetime.now():%H:%M:%S}] {text}", flush=True)


def las(fil, standard):
    try:
        return json.loads(Path(fil).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return standard


def skriv(fil, data):
    DATA.mkdir(exist_ok=True)
    Path(fil).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def hamta(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (insynsvakt, privat bruk)",
                                               "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as s:
        return s.read()


def avkoda(data):
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or (len(data) > 1 and data[1] == 0):
        return data.decode("utf-16-le" if data[:2] != b"\xfe\xff" else "utf-16").lstrip("\ufeff")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def tal(t):
    t = (t or "").replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return 0.0


def kr(v):
    return f"{v:,.0f}".replace(",", " ") + " kr"


def kort_datum(t):
    try:
        d = date.fromisoformat(str(t)[:10])
        return f"{d.day} {MANADER[d.month - 1]}"
    except ValueError:
        return str(t)[:10]


# ------------------------------------------------------------------ FI:s insynsregister

def tolka(text):
    """Köp av aktier i SEK (ej aktieprogram, ej korrigerade/makulerade)."""
    ut = []
    for r in csv.DictReader(io.StringIO(text), delimiter=";"):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        if r.get("Status") != "Aktuell" or r.get("Karaktär") != "Förvärv":
            continue
        if r.get("Är kopplad till aktieprogram") == "Ja" or r.get("Volymsenhet") != "Antal" or r.get("Valuta") != "SEK":
            continue
        if r.get("Instrumenttyp") and r.get("Instrumenttyp") != "Aktie":
            continue
        volym, pris = tal(r.get("Volym")), tal(r.get("Pris"))
        if volym <= 0 or pris <= 0:
            continue
        bolag = r.get("Utgivare") or r.get("Emittent") or r.get("Emittentens namn") or r.get("Instrumentnamn") or ""
        trans = r.get("Transaktions datum") or r.get("Transaktionsdatum", "")
        publ = r.get("Publicerings datum") or r.get("Publiceringsdatum", "")
        person = r.get("Person i ledande ställning", "")
        ut.append({"id": "|".join([r.get("ISIN", ""), person, trans[:10], str(volym), str(pris), publ]),
                   "bolag": bolag, "isin": r.get("ISIN", ""), "person": person, "roll": r.get("Befattning", ""),
                   "narstaende": r.get("Närstående", "") == "Ja", "volym": volym, "pris": pris,
                   "belopp": volym * pris, "trans": trans[:10], "publ": publ[:16],
                   "plats": r.get("Handelsplats", "")})
    return ut


def hamta_fi(demo):
    if demo:
        return tolka(DEMO_CSV)
    till = date.today()
    fran = till - timedelta(days=INST["dagar_bakat"])
    return tolka(avkoda(hamta(FI_URL.format(fran=fran.isoformat(), till=till.isoformat()))))


# ------------------------------------------------------------------ Yahoo: symbol, börsvärde, kurs

class Yahoo:
    def __init__(self, demo):
        self.demo = demo
        self.cache = las(BOLAG, {})
        if not demo:
            import yfinance as yf
            self.yf = yf

    def info(self, isin, namn):
        """{'ticker', 'borsvarde_sek'} med cache i en vecka."""
        c = self.cache.get(isin)
        if c and time.time() - c.get("tid", 0) < 7 * 86400:
            return c
        if self.demo:
            import random
            random.seed(isin)
            c = {"ticker": namn.split()[0].upper()[:4] + ".ST", "borsvarde_sek": 10 ** random.uniform(8, 10.3)}
        else:
            c = {"ticker": None, "borsvarde_sek": None}
            for q in (isin, namn):
                try:
                    citat = self.yf.Search(q, max_results=8, news_count=0).quotes
                except Exception:
                    continue
                st = [x for x in citat if str(x.get("symbol", "")).endswith(".ST")]
                if st:
                    c["ticker"] = st[0]["symbol"]
                    break
            if c["ticker"]:
                try:
                    fi = self.yf.Ticker(c["ticker"]).fast_info
                    mc, val = fi.get("marketCap"), fi.get("currency")
                    if mc:
                        c["borsvarde_sek"] = float(mc) * {"EUR": 11.5, "NOK": 0.95, "DKK": 1.55, "USD": 10.5}.get(val, 1)
                except Exception:
                    pass
        c["tid"] = time.time()
        self.cache[isin] = c
        return c

    def kurs_nu(self, ticker):
        if self.demo or not ticker:
            return None
        try:
            return float(self.yf.Ticker(ticker).fast_info.get("lastPrice"))
        except Exception:
            return None

    def stangningar(self, ticker, fran):
        """Stängningskurser från och med dagen efter notisen."""
        if self.demo or not ticker:
            return []
        try:
            h = self.yf.Ticker(ticker).history(start=fran, auto_adjust=False)
        except Exception:
            return []
        if h is None or h.empty:
            return []
        return [(str(i)[:10], float(v)) for i, v in h["Close"].dropna().items() if str(i)[:10] > fran]

    def spara(self):
        if not self.demo:
            skriv(BOLAG, self.cache)


# ------------------------------------------------------------------ notiser

def skicka(titel, text, lank, prio, demo):
    amne = os.environ.get("NTFY_AMNE", "").strip()
    if demo or not amne:
        logg(f"(ingen notis skickad{' i demoläge' if demo else ', NTFY_AMNE saknas'}) {titel}: {text}")
        return False
    m = {"topic": amne, "title": titel, "message": text, "click": lank, "priority": prio,
         "tags": ["chart_with_upwards_trend"],
         "actions": [{"action": "view", "label": "Öppna Avanza", "url": lank}]}
    try:
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(m).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
        return True
    except Exception as e:
        logg(f"Notisen gick inte iväg: {e}")
        return False


def kor(demo):
    sedda = set(las(SEDDA, []))
    forsta_gangen = not sedda and not demo
    try:
        kop = hamta_fi(demo)
    except Exception as e:
        logg(f"FI svarade inte ({e}), försöker igen om 10 sekunder")
        time.sleep(10)
        try:
            kop = hamta_fi(demo)
        except Exception as e2:
            logg(f"FI svarar inte just nu ({e2}). Hoppar över insynskollen den här gången.")
            return
    nya = [k for k in kop if k["id"] not in sedda]
    logg(f"{len(kop)} insynsköp de senaste {INST['dagar_bakat']} dagarna, {len(nya)} nya sedan förra körningen")
    yahoo = Yahoo(demo)
    notiser = las(LOGG, [])

    if forsta_gangen:
        logg("Första körningen: markerar allt som sett utan att skicka notiser")
    else:
        per = defaultdict(list)
        for k in nya:
            per[k["isin"] or k["bolag"]].append(k)
        for lista in per.values():
            summa = sum(k["belopp"] for k in lista)
            if summa < INST["min_belopp_sek"]:
                continue
            b = lista[0]
            info = yahoo.info(b["isin"], b["bolag"])
            bv = info.get("borsvarde_sek")
            if bv and bv > INST["max_borsvarde_sek"]:
                logg(f"  hoppar över {b['bolag']}: för stort ({bv/1e9:.1f} md kr)")
                continue
            if not bv and not INST["skicka_om_borsvarde_okant"]:
                continue
            nyckel = any(r in k["roll"].lower() for k in lista for r in NYCKELROLLER)
            personer = sorted({k["person"] for k in lista})
            roller = sorted({k["roll"] for k in lista if k["roll"]})
            snitt = summa / sum(k["volym"] for k in lista)
            andel = summa / bv * 100 if bv else None
            vem = (roller[0] if len(personer) == 1 and roller else f"{len(personer)} personer")
            titel = f"👔 {b['bolag']}: {vem} köpte för {kr(summa)}"
            rader = [f"Snittkurs {snitt:.2f} kr · köpt {kort_datum(max(k['trans'] for k in lista))}",
                     (f"Börsvärde {bv/1e6:,.0f} Mkr".replace(",", " ") + (f" · köpet = {andel:.2f} % av bolaget" if andel else ""))
                     if bv else "Börsvärde okänt (troligen litet bolag)",
                     "Roller: " + (", ".join(roller)[:120] or "okänd")]
            if any(k["narstaende"] for k in lista):
                rader.append("Köpt via närstående (familj/bolag)")
            prio = 5 if nyckel and summa >= 500_000 else 4 if nyckel or summa >= 250_000 else 3
            lank = AVANZA.format(namn=urllib.parse.quote(b["bolag"]))
            skickad = skicka(titel, "\n".join(rader), lank, prio, demo)
            notiser.append({"tid": datetime.now().strftime("%Y-%m-%d %H:%M"), "bolag": b["bolag"], "isin": b["isin"],
                            "ticker": info.get("ticker"), "belopp": round(summa), "snittkurs": round(snitt, 4),
                            "personer": len(personer), "roller": roller, "nyckelroll": nyckel,
                            "borsvarde_sek": bv, "publicerad": max(k["publ"] for k in lista),
                            "kopdatum": max(k["trans"] for k in lista), "kurs_vid_notis": yahoo.kurs_nu(info.get("ticker")),
                            "skickad": skickad, "utfall": {},
                            "fi": FI_BOLAG.format(namn=urllib.parse.quote(b["bolag"])), "avanza": lank})
            logg(f"  NOTIS: {titel}")

    # fyll i hur kursen gått 1, 5 och 20 handelsdagar efter notisen (högst 25 bolag per körning)
    att_fylla = [n for n in notiser if n.get("ticker") and n.get("kurs_vid_notis") and "20" not in n["utfall"]]
    for n in att_fylla[:25]:
        if n.get("senast_kollad") == date.today().isoformat():
            continue
        st = yahoo.stangningar(n["ticker"], n["tid"][:10])
        for d in (1, 5, 20):
            if len(st) >= d:
                n["utfall"][str(d)] = round(st[d - 1][1] / n["kurs_vid_notis"] - 1, 4)
        if st:
            n["max_20"] = round(max(v for _, v in st[:20]) / n["kurs_vid_notis"] - 1, 4)
        n["senast_kollad"] = date.today().isoformat()

    if not demo:
        sedda |= {k["id"] for k in kop}
        skriv(SEDDA, sorted(sedda)[-20000:])
        skriv(LOGG, notiser[-2000:])
    yahoo.spara()
    logg(f"Klart. {len(notiser)} notiser i loggen totalt.")


def livekurser(demo):
    """Senaste kurserna (Yahoo, ca 15 min fördröjning för Norden) för bolagen i portalen."""
    if demo:
        return
    try:
        tickers = json.loads(hamta(TICKERS_URL + f"?t={int(time.time())}", timeout=20).decode("utf-8"))
    except Exception as e:
        logg(f"Ingen tickerlista från portalen ännu: {e}")
        return
    tickers = sorted({t for t in tickers if t})[:150]
    if not tickers:
        return
    import yfinance as yf
    try:
        df = yf.download(tickers, period="5d", interval="15m", group_by="ticker", progress=False,
                         auto_adjust=True, threads=True)
    except Exception as e:
        logg(f"Kunde inte hämta livekurser: {e}")
        return
    ut = {}
    for t in tickers:
        try:
            serie = (df[t]["Close"] if len(tickers) > 1 else df["Close"]).dropna()
        except Exception:
            continue
        if serie.empty:
            continue
        dagar = sorted({str(i)[:10] for i in serie.index})
        idag = [(i, float(v)) for i, v in serie.items() if str(i)[:10] == dagar[-1]]
        igar = [float(v) for i, v in serie.items() if str(i)[:10] == dagar[-2]] if len(dagar) > 1 else []
        sista = idag[-1][1]
        ut[t] = {"kurs": float(f"{sista:.5g}"), "tid": idag[-1][0].strftime("%Y-%m-%d %H:%M"),
                 "andring": round(sista / igar[-1] - 1, 5) if igar else None,
                 "punkter": [[i.strftime("%Y-%m-%d %H:%M"), float(f"{v:.5g}")] for i, v in idag]}
    skriv(KURSER, {"uppdaterad": datetime.now().strftime("%Y-%m-%d %H:%M"), "kurser": ut})
    logg(f"Livekurser: {len(ut)} av {len(tickers)} bolag")


DEMO_CSV = """Publiceringsdatum;Emittent;LEI-kod;Anmälningsskyldig;Person i ledande ställning;Befattning;Närstående;Korrigering;Beskrivning av korrigering;Är förstagångsrapportering;Är kopplad till aktieprogram;Karaktär;Instrumenttyp;Instrumentnamn;ISIN;Transaktionsdatum;Volym;Volymsenhet;Pris;Valuta;Handelsplats;Status
2026-12-04 08:12:01;Nordisk Demoteknik AB;;Anna Andersson;Anna Andersson;Verkställande direktör (VD);;;;Ja;;Förvärv;Aktie;Nordisk Demoteknik AB;SE0000000001;2026-12-03 00:00:00;40000;Antal;24,50;SEK;NASDAQ STOCKHOLM AB;Aktuell
2026-12-04 08:15:11;Nordisk Demoteknik AB;;Bo Berg;Bo Berg;Ekonomi/finanschef/finansdirektör;;;;Ja;;Förvärv;Aktie;Nordisk Demoteknik AB;SE0000000001;2026-12-03 00:00:00;8000;Antal;24,80;SEK;NASDAQ STOCKHOLM AB;Aktuell
2026-12-04 07:40:00;Liten Medtech AB;;Cilla Ek;Cilla Ek;Styrelseledamot;;;;Ja;;Förvärv;Aktie;Liten Medtech AB;SE0000000003;2026-12-02 00:00:00;20000;Antal;3,10;SEK;First North;Aktuell
2026-12-04 07:41:00;Optionsbolaget AB;;Dan Dahl;Dan Dahl;VD;;;;Ja;Ja;Förvärv;Aktie;Optionsbolaget AB;SE0000000004;2026-12-02 00:00:00;90000;Antal;10,00;SEK;First North;Aktuell
2026-12-04 07:42:00;Småköp AB;;Eva Ek;Eva Ek;Styrelseledamot;;;;Ja;;Förvärv;Aktie;Småköp AB;SE0000000005;2026-12-02 00:00:00;100;Antal;50,00;SEK;First North;Aktuell
"""

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Insynsvakt")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    kor(a.demo)
    livekurser(a.demo)
