# monitor_causas.py
"""
Monitor de escritos del TDLC.

Se ejecuta en GitHub Actions, disparado por cron-job.org vía workflow_dispatch.
Credenciales en GitHub Secrets. El estado (escritos ya vistos) se guarda en
estado_escritos.json, que el workflow commitea de vuelta al repo tras cada run.

Uso:
  python monitor_causas.py          revisión normal
  python monitor_causas.py --init   registra lo existente sin enviar correos
  python monitor_causas.py --force  si no hay novedades, envía correo de prueba
"""

import os
import sys
import json
import time
import smtplib
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from playwright.sync_api import sync_playwright

# ── Configuración ─────────────────────────────────────────────────────────────
BASE_DIR    = Path(__file__).parent
CAUSAS_FILE = BASE_DIR / "causas.json"
ESTADO_FILE = BASE_DIR / "estado_escritos.json"

EMAIL_FROM       = os.environ["EMAIL_FROM"]
GMAIL_PASSWORD   = os.environ["GMAIL_PASSWORD"]
EMAIL_TO_DEFAULT = [e.strip() for e in os.environ["EMAIL_TO_DEFAULT"].split(",") if e.strip()]

URL_BASE = "https://consultas.tdlc.cl"
TZ       = ZoneInfo("America/Santiago")

# Días hacia atrás que se revisan (hoy incluido). Con 3, un escrito de ayer
# no se pierde aunque el bot no haya corrido antes de medianoche.
VENTANA_DIAS   = int(os.environ.get("VENTANA_DIAS", "3"))
# Días que se conserva un id en el estado (debe ser mayor que VENTANA_DIAS).
RETENCION_DIAS = 10

REST_TIMEOUT_MS = 20000
REST_INTENTOS   = 3

# ── Utilidades ────────────────────────────────────────────────────────────────
def log(msg):
    print(f"[{ahora_chile().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

def ahora_chile():
    return dt.datetime.now(TZ)

def ahora_ms():
    return int(time.time() * 1000)

def inicio_ventana_ms():
    hoy = ahora_chile().date()
    inicio = dt.datetime.combine(hoy - dt.timedelta(days=VENTANA_DIAS - 1), dt.time(0, 0), tzinfo=TZ)
    return int(inicio.timestamp() * 1000)

def fmt_fecha_ms(ms):
    if not isinstance(ms, (int, float)):
        return "N/A"
    return dt.datetime.fromtimestamp(ms / 1000, TZ).strftime("%d-%m-%Y %H:%M")

# ── Estado ────────────────────────────────────────────────────────────────────
def cargar_estado():
    if ESTADO_FILE.exists():
        try:
            return json.loads(ESTADO_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"⚠️ Error leyendo estado, se reinicia: {e}")
    return {}

def guardar_estado(estado):
    tmp = ESTADO_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ESTADO_FILE)

def vistos_de(entrada):
    """Devuelve {id: fechaIngreso_ms}. Acepta el formato antiguo (lista ids_vistos)."""
    if not entrada:
        return {}
    if isinstance(entrada.get("vistos"), dict):
        return dict(entrada["vistos"])
    # Formato antiguo: sin fecha; se les asigna "ahora" para que expiren solos.
    return {str(i): ahora_ms() for i in entrada.get("ids_vistos", [])}

def podar(vistos):
    limite = ahora_ms() - RETENCION_DIAS * 86_400_000
    return {k: v for k, v in vistos.items() if not isinstance(v, (int, float)) or v >= limite}

# ── Causas ────────────────────────────────────────────────────────────────────
def cargar_causas():
    return json.loads(CAUSAS_FILE.read_text(encoding="utf-8"))

def destinatarios_para(causa):
    """
    EMAIL_TO_CAUSAS es un JSON: {"42572": ["a@mail.cl"], "42509": ["c@mail.cl"]}
    Si el idCausa no aparece, se usa EMAIL_TO_DEFAULT.
    """
    raw = os.environ.get("EMAIL_TO_CAUSAS", "").strip()
    if raw:
        try:
            mapa = json.loads(raw)
            key = str(causa["idCausa"])
            if mapa.get(key):
                return mapa[key]
        except Exception as e:
            log(f"⚠️ Error leyendo EMAIL_TO_CAUSAS: {e}")
    return EMAIL_TO_DEFAULT

# ── Scraping ──────────────────────────────────────────────────────────────────
FETCH_JS = """async ([url, ms]) => {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), ms);
    try {
        const r = await fetch(url, {headers: {Accept: 'application/json'},
                                    credentials: 'include', signal: ctrl.signal});
        return {status: r.status, body: await r.text()};
    } catch (e) {
        return {status: 0, body: String(e)};
    } finally {
        clearTimeout(t);
    }
}"""

def obtener_escritos(page, causa):
    api = f"{URL_BASE}/rest/escrito/pendientes/{causa['idCausa']}/true"
    for intento in range(1, REST_INTENTOS + 1):
        try:
            r = page.evaluate(FETCH_JS, [api, REST_TIMEOUT_MS])
            if r["status"] == 200:
                data = json.loads(r["body"])
                lista = data.get("results", data) if isinstance(data, dict) else data
                return lista if isinstance(lista, list) else []
            log(f"  ⚠️ Status {r['status']} (intento {intento}/{REST_INTENTOS}): {r['body'][:120]}")
        except Exception as e:
            log(f"  ⚠️ Error REST/JSON (intento {intento}/{REST_INTENTOS}): {e}")
        time.sleep(3 * intento)
    return None

def bootstrap(page):
    for intento in range(1, 3):
        try:
            page.goto(f"{URL_BASE}/estadoDiario", wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(2000)
            return True
        except Exception as e:
            log(f"⚠️ Bootstrap falló (intento {intento}/2): {e}")
            time.sleep(5)
    return False

def revisar_causas(causas, estado):
    """
    Devuelve (resultados, n_errores). Cada resultado:
      {"causa": ..., "nuevos": [...], "ventana": {id: fechaIngreso}}
    No modifica el estado: eso se hace en main(), después de enviar el correo.
    """
    desde = inicio_ventana_ms()
    log(f"Ventana: desde {fmt_fecha_ms(desde)} ({VENTANA_DIAS} día(s))")
    resultados, errores = [], 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context().new_page()

        if not bootstrap(page):
            browser.close()
            return resultados, len(causas)

        for causa in causas:
            log(f"📂 {causa['alias']} (idCausa={causa['idCausa']})")
            escritos = obtener_escritos(page, causa)
            if escritos is None:
                errores += 1
                continue

            en_ventana = [
                e for e in escritos
                if isinstance(e, dict)
                and e.get("id") is not None
                and isinstance(e.get("fechaIngreso"), (int, float))
                and e["fechaIngreso"] >= desde
            ]
            vistos = vistos_de(estado.get(str(causa["idCausa"])))
            nuevos = [e for e in en_ventana if str(e["id"]) not in vistos]
            nuevos.sort(key=lambda e: e["fechaIngreso"])

            log(f"  → {len(escritos)} total, {len(en_ventana)} en ventana, {len(nuevos)} nuevo(s)")
            resultados.append({
                "causa": causa,
                "nuevos": nuevos,
                "ventana": {str(e["id"]): e["fechaIngreso"] for e in en_ventana},
            })

        browser.close()

    return resultados, errores

# ── Formateo ──────────────────────────────────────────────────────────────────
def _safe_get(obj, *claves, default=""):
    cur = obj
    for k in claves:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur

def formatear_mensaje(causa, escritos):
    hoy   = ahora_chile().strftime("%d-%m-%Y")
    url   = f"{URL_BASE}/do_search?proc={causa['proc']}&idCausa={causa['idCausa']}"
    primer   = escritos[0] if escritos else {}
    rol      = primer.get("rolCausa", "")
    caratula = primer.get("caratulaCausa", "")

    msg  = f"TDLC - Nuevos escritos al {hoy}\n"
    msg += "=" * 60 + "\n\n"
    msg += f"Causa: {causa['alias']}\n"
    if rol:      msg += f"Rol: {rol}\n"
    if caratula: msg += f"Carátula: {caratula}\n"
    msg += f"URL: {url}\n"
    msg += f"{len(escritos)} escrito(s) nuevo(s):\n\n"

    for e in escritos:
        tipo   = _safe_get(e, "tipoEscrito", "name") or e.get("referencia", "(sin tipo)")
        parte  = e.get("parteQuePresenta", "") or _safe_get(e, "origen", "persona", "nombres")
        cuad   = _safe_get(e, "cuaderno", "name")
        foja_i = e.get("fojaInicioDoc")
        foja_s = f"{foja_i}-{e.get('fojaTerminoDoc')}" if foja_i is not None else "N/A"

        msg += f"  * {tipo}\n"
        msg += f"    Referencia: {e.get('referencia', '')}\n"
        if parte: msg += f"    Presenta: {parte}\n"
        msg += f"    Fecha: {fmt_fecha_ms(e.get('fechaIngreso'))}\n"
        if cuad:  msg += f"    Cuaderno: {cuad}\n"
        msg += f"    Foja: {foja_s}\n"
        firmado = e.get("nombreUsuarioIngreso", "")
        if firmado: msg += f"    Firmado por: {firmado}\n"
        msg += "\n"

    return msg

# ── Email ─────────────────────────────────────────────────────────────────────
def enviar_email(mensaje, asunto, destinatarios):
    msg = MIMEMultipart()
    msg["From"]    = EMAIL_FROM
    msg["To"]      = ", ".join(destinatarios)
    msg["Subject"] = asunto
    msg.attach(MIMEText(mensaje, "plain", "utf-8"))
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
        server.starttls()
        server.login(EMAIL_FROM, GMAIL_PASSWORD)
        server.sendmail(EMAIL_FROM, destinatarios, msg.as_string())
    log(f"📧 Email enviado a: {', '.join(destinatarios)}")

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    force = "--force" in sys.argv
    init  = "--init" in sys.argv
    hoy   = ahora_chile().strftime("%d-%m-%Y")

    log(f"=== Revisión {ahora_chile().strftime('%d-%m-%Y %H:%M')} ===")

    causas = cargar_causas()
    estado = cargar_estado()
    resultados, errores = revisar_causas(causas, estado)

    total = 0
    fallos_email = 0

    for r in resultados:
        causa  = r["causa"]
        key    = str(causa["idCausa"])
        nuevos = r["nuevos"]
        vistos = vistos_de(estado.get(key))

        marcar = True
        if nuevos and not init:
            total += len(nuevos)
            try:
                enviar_email(
                    formatear_mensaje(causa, nuevos),
                    f"TDLC - {len(nuevos)} escrito(s) nuevo(s) | {causa['alias'][:50]} | {hoy}",
                    destinatarios_para(causa),
                )
            except Exception as e:
                log(f"❌ Error email para {causa['alias']}: {e} (se reintentará en el próximo run)")
                fallos_email += 1
                marcar = False

        if marcar:
            vistos.update(r["ventana"])

        estado[key] = {
            "alias": causa["alias"],
            "ultimo_check": ahora_chile().strftime("%Y-%m-%d %H:%M:%S"),
            "vistos": podar(vistos),
        }
        guardar_estado(estado)  # tras cada causa, para no reenviar si el run se corta

    if init:
        log("Modo --init: estado registrado sin alertar.")
    elif total == 0:
        log("Sin escritos nuevos.")
        if force:
            enviar_email(f"TDLC - Test. Sin novedades al {hoy}", f"TDLC - Test bot {hoy}", EMAIL_TO_DEFAULT)
    else:
        log(f"{total} escrito(s) nuevo(s) notificados.")

    # Run en rojo si algo falló, para que se vea en Actions.
    if errores:
        log(f"❌ {errores} causa(s) no se pudieron consultar.")
    if errores == len(causas) or fallos_email:
        sys.exit(1)

if __name__ == "__main__":
    main()
