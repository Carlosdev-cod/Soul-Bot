"""
preflight.py
============
Validación de arranque ("doctor") para Soul Bot.

Motivación: si `config.json` conserva los valores de ejemplo, el agente
arrancaba igual y fallaba más tarde dentro de Kurigram con un error opaco
(«api_hash inválido», 401 del proveedor de IA, etc.). Aquí se comprueba todo
lo que puede comprobarse sin red ni sesión de Telegram y se devuelve una
lista de resultados con nivel OK / WARN / FAIL.

Uso desde consola:
    python soul_agent.py --check        # informe completo, sale con 0 o 1
    python soul_agent.py --check --net  # además prueba la API de IA
    python soul_agent.py --init         # crea config.json desde el ejemplo
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

OK = "ok"
WARN = "warn"
FAIL = "fail"

# Valores de plantilla que delatan un config.example.json sin editar.
_PLACEHOLDER_MARKERS = (
    "pon_aqui", "your_", "tu_api", "tu-api", "reemplaza", "redacted",
    "cambia_esto", "example.com",
)
_HEX32 = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)

# Números de teléfono que aparecen en la documentación y ejemplos.
_EXAMPLE_PHONES = {"+1234567890", "+123456789", "+34123456789", "+521234567890"}



@dataclass
class Check:
    level: str
    title: str
    detail: str = ""
    hint: str = ""

    @property
    def icon(self) -> str:
        return {OK: "✅", WARN: "⚠️ ", FAIL: "❌"}.get(self.level, "•")


def is_placeholder(value) -> bool:
    """True si el valor parece una plantilla sin rellenar."""
    if value is None:
        return True
    text = str(value).strip()
    if not text:
        return True
    low = text.lower()
    if any(m in low for m in _PLACEHOLDER_MARKERS):
        return True
    # Teléfonos de ejemplo enmascarados: +123****7890
    return "*" in text


def _check_dirs(base: Path) -> list[Check]:
    out: list[Check] = []
    for name in ("data", "logs", "session"):
        p = base / name
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            out.append(Check(OK, f"Directorio {name}/ escribible", str(p)))
        except OSError as e:
            out.append(Check(
                FAIL, f"Directorio {name}/ no escribible", f"{p}: {e}",
                "Revisa permisos del usuario que ejecuta el agente.",
            ))
    return out


def _check_deps() -> list[Check]:
    out: list[Check] = [
        Check(OK, f"Python {sys.version.split()[0]}",
              "Se requiere 3.10+"),
    ]
    if sys.version_info < (3, 10):
        out[0] = Check(FAIL, f"Python {sys.version.split()[0]}",
                       "Kurigram necesita Python 3.10 o superior",
                       "Instala un intérprete más reciente y recrea el venv.")
    for mod, pkg in (("pyrogram", "kurigram"), ("httpx", "httpx")):
        try:
            __import__(mod)
            out.append(Check(OK, f"Dependencia {pkg} instalada"))
        except ImportError:
            out.append(Check(FAIL, f"Falta la dependencia {pkg}",
                             f"import {mod} falla",
                             "pip install -r requirements.txt"))
    try:
        __import__("tgcrypto")
        out.append(Check(OK, "tgcrypto disponible (cifrado acelerado)"))
    except ImportError:
        out.append(Check(WARN, "tgcrypto no instalado",
                         "Kurigram funciona igual, pero más lento",
                         "pip install -r requirements-optional.txt "
                         "(necesita compilador C)"))
    return out


def _check_telegram(t: dict, base: Path) -> list[Check]:
    out: list[Check] = []
    api_id = t.get("api_id")
    if not isinstance(api_id, int) or api_id <= 0:
        out.append(Check(FAIL, "telegram.api_id sin configurar",
                         f"valor actual: {api_id!r}",
                         "Obtenlo en https://my.telegram.org → API development tools"))
    else:
        out.append(Check(OK, "telegram.api_id configurado", str(api_id)))

    api_hash = t.get("api_hash")
    if is_placeholder(api_hash) or not _HEX32.match(str(api_hash).strip()):
        out.append(Check(FAIL, "telegram.api_hash inválido o de ejemplo",
                         "debe ser una cadena hexadecimal de 32 caracteres",
                         "Cópialo de my.telegram.org (App api_hash), no de este ejemplo."))
    else:
        out.append(Check(OK, "telegram.api_hash con formato válido"))

    phone = t.get("phone_number")
    if is_placeholder(phone) or str(phone).strip() in _EXAMPLE_PHONES:
        out.append(Check(WARN, "telegram.phone_number de ejemplo",
                         f"valor actual: {phone!r}",
                         "Pon tu número real en formato internacional, p. ej. +5355555555"))
    elif not str(phone).startswith("+"):
        out.append(Check(WARN, "telegram.phone_number sin prefijo internacional",
                         str(phone), "Debe empezar por '+' y el código de país."))
    else:
        out.append(Check(OK, "telegram.phone_number con formato válido"))

    session_name = t.get("session_name") or "soul_agent"
    session_file = base / "session" / f"{session_name}.session"
    string_file = base / "session" / f"{session_name}.session_string"
    if (t.get("session_string") or "").strip() or string_file.exists():
        out.append(Check(OK, "Session string disponible",
                         string_file.name if string_file.exists() else "en config.json",
                         "No pedirá código ni QR."))
    elif session_file.exists():
        uid = _session_user_id(session_file)
        if uid:
            out.append(Check(OK, "Sesión de Telegram autorizada",
                             f"{session_file.name} — user_id={uid}"))
        else:
            out.append(Check(WARN, "Archivo de sesión sin autorizar",
                             f"{session_file.name} existe pero no tiene user_id",
                             "Kurigram crea el archivo al conectar, antes del login: "
                             "hace falta completar el login (código o --qr)."))
    else:
        out.append(Check(WARN, "Sin sesión guardada todavía",
                         f"se creará {session_file.name} al iniciar sesión",
                         "La primera ejecución pedirá el código de Telegram "
                         "(y la contraseña 2FA si la tienes), o usa --qr."))
    return out


def _session_user_id(session_file: Path) -> int | None:
    """Lee el user_id de un .session de Kurigram sin abrirlo con el cliente."""
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{session_file}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT user_id FROM sessions LIMIT 1").fetchone()
        finally:
            con.close()
        return int(row[0]) if row and row[0] else None
    except Exception:
        return None


def _check_ai(ai: dict) -> list[Check]:
    out: list[Check] = []
    base_url = str(ai.get("base_url") or "")
    if not base_url.startswith(("http://", "https://")):
        out.append(Check(FAIL, "ai.base_url inválida", repr(base_url),
                         "Debe ser una URL http(s) terminada en /v1 "
                         "(endpoint OpenAI-compatible)."))
    else:
        out.append(Check(OK, "ai.base_url válida", base_url))

    key = ai.get("api_key")
    if is_placeholder(key):
        out.append(Check(FAIL, "ai.api_key vacía o de ejemplo",
                         "el proveedor devolverá 401",
                         "Pon la clave real del endpoint configurado."))
    else:
        out.append(Check(OK, "ai.api_key presente",
                         f"{str(key)[:4]}…{str(key)[-4:]}"))

    model = ai.get("selected_model") or ai.get("chat_model")
    if not model:
        out.append(Check(WARN, "ai.chat_model sin definir",
                         "se usará el modelo por defecto del código"))
    else:
        out.append(Check(OK, "Modelo de chat", str(model)))

    temp = ai.get("temperature", 0.7)
    if not isinstance(temp, (int, float)) or not 0 <= temp <= 2:
        out.append(Check(WARN, "ai.temperature fuera de rango", repr(temp),
                         "Usa un valor entre 0 y 2 (0.7 es razonable)."))
    return out


def _check_soul_and_modes(cfg: dict, base: Path) -> list[Check]:
    out: list[Check] = []
    soul_path = base / str(cfg.get("soul", {}).get("soul_md_path", "Soul.md"))
    if soul_path.exists():
        out.append(Check(OK, "Soul.md existe",
                         f"{soul_path.name} ({soul_path.stat().st_size} bytes)"))
    else:
        out.append(Check(WARN, "Soul.md aún no generado",
                         f"se creará tras {cfg.get('soul', {}).get('initial_min_messages', 30)} mensajes",
                         "Obligatorio el primer arranque; luego usa /soul_scan."))

    mode = str(cfg.get("responder", {}).get("group_reply_mode", "mention"))
    if mode not in ("mention", "always"):
        out.append(Check(FAIL, "responder.group_reply_mode inválido", mode,
                         "Valores permitidos: mention | always"))
    else:
        out.append(Check(OK, "Modo de respuesta en grupos", mode))

    prob = cfg.get("responder", {}).get("prob_reply_in_always_mode", 0.35)
    if not isinstance(prob, (int, float)) or not 0 <= prob <= 1:
        out.append(Check(FAIL, "prob_reply_in_always_mode fuera de rango",
                         repr(prob), "Debe estar entre 0 y 1."))
    return out


def run_checks(config_path: str | Path, base_dir: str | Path,
               check_network: bool = False, scope: str = "all") -> list[Check]:
    """Devuelve la lista de comprobaciones. No lanza excepciones.

    scope="telegram" omite los chequeos de IA (login de la cuenta sin API key),
    scope="all" valida todo lo necesario para que el agente funcione.
    """
    config_path = Path(config_path)
    base = Path(base_dir)
    checks: list[Check] = _check_deps() + _check_dirs(base)

    if not config_path.exists():
        checks.append(Check(
            FAIL, "config.json no existe", str(config_path),
            "Ejecuta: python soul_agent.py --init  (o cp config.example.json config.json)",
        ))
        return checks

    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        checks.append(Check(FAIL, "config.json no es JSON válido", str(e),
                            "Corrige la sintaxis (una coma de más es lo habitual)."))
        return checks
    if not isinstance(cfg, dict):
        checks.append(Check(FAIL, "config.json no contiene un objeto JSON"))
        return checks

    checks.append(Check(OK, "config.json válido", str(config_path)))
    for section in ("telegram", "ai"):
        if not isinstance(cfg.get(section), dict):
            checks.append(Check(FAIL, f"Falta la sección «{section}» en config.json",
                                hint="Cópiala de config.example.json"))
    if not isinstance(cfg.get("telegram"), dict) or not isinstance(cfg.get("ai"), dict):
        return checks

    owner = cfg.get("auth", {}).get("owner_user_id", 0)
    checks.append(Check(
        OK if owner else WARN, "auth.owner_user_id",
        "se asignará a la cuenta conectada al iniciar sesión" if not owner else str(owner),
    ))
    checks += _check_telegram(cfg["telegram"], base)
    if scope != "telegram":
        checks += _check_ai(cfg["ai"])
        checks += _check_soul_and_modes(cfg, base)

    if check_network and scope != "telegram":
        checks.append(_check_network(cfg["ai"]))
    return checks


def _check_network(ai: dict) -> Check:
    """Una única petición GET /models para validar URL + clave."""
    try:
        import httpx
    except ImportError:
        return Check(WARN, "Prueba de red omitida", "httpx no instalado")
    url = str(ai.get("base_url", "")).rstrip("/") + "/models"
    try:
        with httpx.Client(timeout=httpx.Timeout(12.0, connect=8.0)) as c:
            r = c.get(url, headers={"Authorization": f"Bearer {ai.get('api_key', '')}"})
        if r.status_code == 200:
            try:
                n = len(r.json().get("data", []))
            except Exception:
                n = 0
            return Check(OK, "API de IA responde", f"{url} → 200 ({n} modelos)")
        if r.status_code in (401, 403):
            return Check(FAIL, "API de IA rechaza la clave",
                         f"{url} → {r.status_code}",
                         "Revisa ai.api_key y que la URL sea la del proveedor correcto.")
        return Check(WARN, "API de IA respondió de forma inesperada",
                     f"{url} → {r.status_code}")
    except Exception as e:  # noqa: BLE001 - el doctor nunca debe tumbar el arranque
        return Check(WARN, "No se pudo contactar la API de IA",
                     f"{type(e).__name__}: {e}")


def format_report(checks: list[Check]) -> str:
    lines = ["🩺 Preflight de Soul Bot", ""]
    for c in checks:
        lines.append(f"{c.icon} {c.title}" + (f" — {c.detail}" if c.detail else ""))
        if c.hint and c.level != OK:
            lines.append(f"     ↳ {c.hint}")
    fails = sum(1 for c in checks if c.level == FAIL)
    warns = sum(1 for c in checks if c.level == WARN)
    lines.append("")
    if fails:
        lines.append(f"❌ {fails} error(es) bloqueante(s), {warns} aviso(s). "
                     "El agente no puede arrancar hasta corregirlos.")
    elif warns:
        lines.append(f"⚠️  Listo para arrancar con {warns} aviso(s). "
                     "Los avisos no impiden el arranque.")
    else:
        lines.append("✅ Todo en orden. Arranca con: python soul_agent.py")
    return "\n".join(lines)


def init_config(config_path: str | Path, base_dir: str | Path) -> int:
    """Crea config.json desde config.example.json si no existe."""
    config_path = Path(config_path)
    example = Path(base_dir) / "config.example.json"
    if config_path.exists():
        print(f"ℹ️  {config_path.name} ya existe; no se toca.")
        return 0
    if not example.exists():
        print(f"❌ Falta {example.name}; no puedo crear config.json.", file=sys.stderr)
        return 1
    config_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass
    print(f"✅ {config_path.name} creado desde {example.name} (permisos 600).")
    print("   Edita api_id, api_hash, phone_number y ai.api_key antes de arrancar.")
    print("   Verifica con: python soul_agent.py --check")
    return 0
