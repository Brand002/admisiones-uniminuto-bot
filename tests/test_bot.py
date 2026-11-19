"""Pruebas sin internet: se simulan Gemini y la API de WhatsApp."""
import hashlib
import hmac
import json
import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["SECRET_KEY"] = "test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import config, ia, main, whatsapp  # noqa: E402
from app.db import Base, engine  # noqa: E402

NUM = "573001112233"


def payload(texto="Hola, qué carreras tienen?", msg_id="wamid.1", numero=NUM, tipo="text",
            linea="LINEA1", ts=None):
    import time
    msg = {"from": numero, "id": msg_id, "timestamp": str(int(ts or time.time())), "type": tipo}
    if tipo == "text":
        msg["text"] = {"body": texto}
    elif tipo == "image":
        msg["image"] = {"id": "img1"}
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": linea, "display_phone_number": "573167429459" if linea == "LINEA1" else "573173654916"},
        "contacts": [{"wa_id": numero, "profile": {"name": "Laura"}}],
        "messages": [msg],
    }}]}]}


@pytest.fixture
def e(monkeypatch):
    Base.metadata.drop_all(engine)
    enviados, llamadas, lineas = [], [], []

    async def fake_enviar(_c, para, texto, linea_id=None):
        enviados.append((para, texto))
        lineas.append(linea_id)
        return None

    async def fake_leido(*_a, **_k):
        pass

    async def fake_responder(historial, conocimiento, hay_asesores, ya_solicitado, texto=None, **_k):
        llamadas.append({"historial": historial, "texto": texto, "hay_asesores": hay_asesores})
        if "persona" in (texto or ""):
            return ia.Respuesta("Claro, ya te comunico con un asesor.", True, "Pide hablar con una persona")
        return ia.Respuesta("¡Hola Laura! Tenemos *Ingeniería de Sistemas*. ¿Qué modalidad prefieres?")

    monkeypatch.setattr(whatsapp, "enviar_texto", fake_enviar)
    monkeypatch.setattr(whatsapp, "marcar_leido", fake_leido)
    monkeypatch.setattr(ia, "responder", fake_responder)
    monkeypatch.setattr(config, "WHATSAPP_VERIFY_TOKEN", "secreto")
    monkeypatch.setattr(config, "WHATSAPP_APP_SECRET", "")
    with TestClient(main.app) as c:
        c.enviados, c.llamadas, c.lineas = enviados, llamadas, lineas
        yield c


def crear_y_entrar(c, nombre="Ana Admin", email="ana@uni.edu", pw="clave1234"):
    r = c.post("/api/registro", json={"nombre": nombre, "email": email, "password": pw})
    assert r.status_code == 200, r.text
    return c.post("/api/login", json={"email": email, "password": pw})


# ---------- WhatsApp ----------
def test_verificacion_webhook(e):
    r = e.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "secreto", "hub.challenge": "123"})
    assert r.status_code == 200 and r.text == "123"
    assert e.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x",
                                     "hub.challenge": "1"}).status_code == 403


def test_responde_y_recuerda(e):
    e.post("/webhook", json=payload())
    e.post("/webhook", json=payload("y cuánto vale?", "wamid.2"))
    assert len(e.enviados) == 2 and e.enviados[0][0] == NUM
    assert len(e.llamadas[1]["historial"]) == 2


def test_no_duplica(e):
    e.post("/webhook", json=payload(msg_id="dup"))
    e.post("/webhook", json=payload(msg_id="dup"))
    assert len(e.enviados) == 1


def test_tipo_no_soportado(e):
    e.post("/webhook", json=payload(tipo="image", msg_id="img"))
    assert "solo puedo leer" in e.enviados[0][1] and not e.llamadas


def test_firma(e, monkeypatch):
    monkeypatch.setattr(config, "WHATSAPP_APP_SECRET", "abc")
    cuerpo = json.dumps(payload(msg_id="f1")).encode()
    assert e.post("/webhook", content=cuerpo, headers={"X-Hub-Signature-256": "sha256=mal"}).status_code == 401
    firma = hmac.new(b"abc", cuerpo, hashlib.sha256).hexdigest()
    r = e.post("/webhook", content=cuerpo, headers={"X-Hub-Signature-256": f"sha256={firma}",
                                                     "Content-Type": "application/json"})
    assert r.status_code == 200


# ---------- cuentas ----------
def test_primer_usuario_es_admin_y_los_demas_esperan_aprobacion(e):
    assert crear_y_entrar(e).status_code == 200
    assert e.get("/api/yo").json()["es_admin"] is True

    otro = TestClient(main.app)
    otro.post("/api/registro", json={"nombre": "Beto", "email": "beto@uni.edu", "password": "clave1234"})
    assert otro.post("/api/login", json={"email": "beto@uni.edu", "password": "clave1234"}).status_code == 403

    beto = next(a for a in e.get("/api/asesores").json() if a["email"] == "beto@uni.edu")
    e.post(f"/api/asesores/{beto['id']}", json={"estado": "activo"})
    assert otro.post("/api/login", json={"email": "beto@uni.edu", "password": "clave1234"}).status_code == 200
    assert otro.get("/api/asesores").status_code == 403   # no es admin


def test_password_incorrecta_y_sin_sesion(e):
    crear_y_entrar(e)
    nuevo = TestClient(main.app)
    assert nuevo.post("/api/login", json={"email": "ana@uni.edu", "password": "mala1234"}).status_code == 400
    assert nuevo.get("/api/bandeja").status_code == 401
    assert nuevo.get("/panel", follow_redirects=False).status_code == 307


# ---------- traspaso a asesor ----------
def test_flujo_completo_de_traspaso(e):
    crear_y_entrar(e)
    e.post("/api/turno", json={"en_turno": True})
    e.get("/api/bandeja")  # ping
    e.post("/webhook", json=payload("quiero hablar con una persona", "w1"))
    assert e.llamadas[-1]["hay_asesores"] is True

    b = e.get("/api/bandeja?filtro=pendientes").json()
    assert b["contadores"]["pendientes"] == 1
    conv = b["conversaciones"][0]
    assert conv["necesita_asesor"] and conv["motivo"] == "Pide hablar con una persona"

    # El asesor toma el chat: la IA ya no responde
    assert e.post(f"/api/conversaciones/{conv['id']}/tomar").status_code == 200
    n = len(e.llamadas)
    e.post("/webhook", json=payload("hola? sigue ahí?", "w2"))
    assert len(e.llamadas) == n

    # El asesor escribe y le llega por WhatsApp
    assert e.post(f"/api/conversaciones/{conv['id']}/enviar", json={"texto": "Hola Laura, soy Ana"}).status_code == 200
    assert e.enviados[-1] == (NUM, "Hola Laura, soy Ana")
    msgs = e.get(f"/api/conversaciones/{conv['id']}").json()["mensajes"]
    assert [m["origen"] for m in msgs if m["origen"] != "sistema"] == ["usuario", "bot", "usuario", "asesor"]

    # Devuelve a la IA y la IA ve lo que dijo el asesor
    e.post(f"/api/conversaciones/{conv['id']}/devolver")
    e.post("/webhook", json=payload("gracias, y los horarios?", "w3"))
    assert len(e.llamadas) == n + 1
    assert any(h["texto"].startswith("[Asesor Ana Admin]") for h in e.llamadas[-1]["historial"])


def test_otro_asesor_no_puede_quitar_chat(e):
    crear_y_entrar(e)
    e.post("/webhook", json=payload("hola", "w1"))
    cid = e.get("/api/bandeja?filtro=todas").json()["conversaciones"][0]["id"]
    e.post(f"/api/conversaciones/{cid}/tomar")

    otro = TestClient(main.app)
    otro.post("/api/registro", json={"nombre": "Beto", "email": "beto@uni.edu", "password": "clave1234"})
    beto = next(a for a in e.get("/api/asesores").json() if a["email"] == "beto@uni.edu")
    e.post(f"/api/asesores/{beto['id']}", json={"estado": "activo"})
    otro.post("/api/login", json={"email": "beto@uni.edu", "password": "clave1234"})
    assert otro.post(f"/api/conversaciones/{cid}/tomar").status_code == 409
    assert otro.post(f"/api/conversaciones/{cid}/enviar", json={"texto": "hola"}).status_code == 409


def test_sin_asesores_en_turno(e):
    crear_y_entrar(e)          # registrado pero NO en turno
    e.post("/webhook", json=payload("hola", "w1"))
    assert e.llamadas[-1]["hay_asesores"] is False


def test_conocimiento_editable(e):
    crear_y_entrar(e)
    assert "Ingeniería de Sistemas" in e.get("/api/conocimiento").json()["texto"]
    e.put("/api/conocimiento", json={"texto": "Nuevo texto"})
    assert e.get("/api/conocimiento").json()["texto"] == "Nuevo texto"


def test_simulador(e):
    crear_y_entrar(e)
    r = e.post("/api/simular", json={"texto": "hola", "sesion": "abc"}).json()
    d = e.get(f"/api/simular/{r['telefono']}").json()
    assert [m["origen"] for m in d["mensajes"]] == ["usuario", "bot"]
    assert not e.enviados                       # no sale por WhatsApp
    assert e.delete(f"/api/simular/{r['telefono']}").json()["ok"]


# ---------- dos líneas y mensajes atrasados ----------
def test_dos_lineas_conversaciones_separadas(e):
    crear_y_entrar(e)
    e.post("/webhook", json=payload("hola", "l1", linea="LINEA1"))
    e.post("/webhook", json=payload("hola", "l2", linea="LINEA2"))
    assert e.lineas == ["LINEA1", "LINEA2"]           # responde por la misma línea
    convs = e.get("/api/bandeja").json()["conversaciones"]
    assert sorted(c["linea"] for c in convs) == ["573167429459", "573173654916"]


def test_mensaje_atrasado_pide_disculpa(e):
    import time
    e.post("/webhook", json=payload("hola", "viejo", ts=time.time() - 3600))
    assert "Nota del sistema" in e.llamadas[-1]["texto"] and "disculp" in e.llamadas[-1]["texto"]
    e.post("/webhook", json=payload("y?", "nuevo"))
    assert "Nota del sistema" not in e.llamadas[-1]["texto"]


def test_ventana_24h_usa_hora_real(e):
    import time
    crear_y_entrar(e)
    e.post("/webhook", json=payload("hola", "v1", ts=time.time() - 26 * 3600))
    conv = e.get("/api/bandeja").json()["conversaciones"][0]
    assert conv["ventana_24h"] is False


# ---------- utilidades ----------
def test_marca_asesor_se_oculta():
    texto, escalar, motivo = ia.extraer_marca("Ya te comunico 😊\n[[ASESOR: quiere homologar]]")
    assert texto == "Ya te comunico 😊" and escalar and motivo == "quiere homologar"
    assert ia.extraer_marca("Hola") == ("Hola", False, "")


def test_formato_y_division():
    assert whatsapp.formatear_para_whatsapp("**Hola**\n## Título\n- uno") == "*Hola*\n*Título*\n• uno"
    partes = whatsapp.dividir(("a" * 3000 + "\n\n") * 3)
    assert len(partes) == 3 and all(len(p) <= 4000 for p in partes)


# ---------- privacidad y cuentas ----------
def test_eliminar_mis_datos(e):
    crear_y_entrar(e)
    e.post("/webhook", json=payload("hola", "d1"))
    assert e.get("/api/bandeja").json()["conversaciones"]
    n = len(e.llamadas)
    e.post("/webhook", json=payload("Eliminar mis datos!", "d2"))
    assert len(e.llamadas) == n                       # no pasa por la IA
    assert "eliminamos" in e.enviados[-1][1]
    assert e.get("/api/bandeja").json()["conversaciones"] == []


def test_restablecer_y_cambiar_clave(e):
    crear_y_entrar(e)
    otro = TestClient(main.app)
    otro.post("/api/registro", json={"nombre": "Beto", "email": "beto@uni.edu", "password": "clave1234"})
    beto = next(a for a in e.get("/api/asesores").json() if a["email"] == "beto@uni.edu")
    e.post(f"/api/asesores/{beto['id']}", json={"estado": "activo"})
    temporal = e.post(f"/api/asesores/{beto['id']}/restablecer").json()["temporal"]
    assert otro.post("/api/login", json={"email": "beto@uni.edu", "password": "clave1234"}).status_code == 400
    assert otro.post("/api/login", json={"email": "beto@uni.edu", "password": temporal}).status_code == 200
    assert otro.post("/api/mi-clave", json={"actual": "mala", "nueva": "nueva12345"}).status_code == 400
    assert otro.post("/api/mi-clave", json={"actual": temporal, "nueva": "nueva12345"}).status_code == 200
    assert TestClient(main.app).post("/api/login", json={"email": "beto@uni.edu",
                                                         "password": "nueva12345"}).status_code == 200


def test_respaldo_sqlite():
    from pathlib import Path
    ruta = main.respaldar_ahora()
    assert ruta and Path(ruta).exists()


def test_modelo_de_respaldo(monkeypatch):
    """Si el modelo configurado no existe, prueba el siguiente y lo recuerda."""
    import asyncio
    from app import ia as ia_mod
    llamados = []

    class Resp:
        text = "¡Hola! ¿Qué te gustaría estudiar?"

    class Modelos:
        async def generate_content(self, model, contents, config):
            llamados.append(model)
            if model == "modelo-que-no-existe":
                raise Exception("404 NOT_FOUND models/modelo-que-no-existe is not found")
            return Resp()

    class Cliente:
        class aio:
            models = Modelos()

    monkeypatch.setattr(ia_mod, "cliente", lambda: Cliente())
    monkeypatch.setattr(config, "GEMINI_MODEL", "modelo-que-no-existe")
    ia_mod.estado.update(modelo_activo=None, ultimo_error="")
    r = asyncio.run(ia_mod.responder([], "info", False, False, "hola"))
    assert r.texto.startswith("¡Hola!") and not r.escalar and not r.error
    assert llamados == ["modelo-que-no-existe", "gemini-3.6-flash"]
    asyncio.run(ia_mod.responder([], "info", False, False, "otra"))
    assert llamados[-1] == "gemini-3.6-flash"          # ya no reintenta el malo


def test_clave_invalida_no_prueba_otros_modelos(monkeypatch):
    import asyncio
    from app import ia as ia_mod
    llamados = []

    class Modelos:
        async def generate_content(self, model, contents, config):
            llamados.append(model)
            raise Exception("400 INVALID_ARGUMENT API key not valid")

    class Cliente:
        class aio:
            models = Modelos()

    monkeypatch.setattr(ia_mod, "cliente", lambda: Cliente())
    ia_mod.estado.update(modelo_activo=None, ultimo_error="")
    d = asyncio.run(ia_mod.diagnostico()) if config.GEMINI_API_KEY else None
    r = asyncio.run(ia_mod.responder([], "info", False, False, "hola"))
    assert r.error and len(llamados) <= 2 and "API key" in ia_mod.estado["ultimo_error"]


def test_cargar_conocimiento_desde_archivo(e):
    crear_y_entrar(e)
    e.put("/api/conocimiento", json={"texto": "viejo"})
    assert e.post("/api/conocimiento/desde-archivo").status_code == 200
    texto = e.get("/api/conocimiento").json()["texto"]
    assert "Derecho" in texto and "$3.374.400" in texto


def test_partir_mensajes_y_envio_en_varias_partes(e, monkeypatch):
    from app import bot
    assert bot.partir_mensajes("Hola!\n---\nEs nocturna\n --- \n¿Trabajas?") == ["Hola!", "Es nocturna", "¿Trabajas?"]
    assert bot.partir_mensajes("solo uno") == ["solo uno"]
    assert len(bot.partir_mensajes("\n---\n".join("abcdef"))) == 4
    monkeypatch.setattr(bot, "pausa_escritura", lambda t: 0)

    async def varias(historial, conocimiento, hay, ya, texto=None, **k):
        return ia.Respuesta("Claro\n---\nEs en la noche\n---\n¿Te sirve?")
    monkeypatch.setattr(ia, "responder", varias)
    e.post("/webhook", json=payload("hola", "p1"))
    assert [t for _, t in e.enviados] == ["Claro", "Es en la noche", "¿Te sirve?"]


def test_eliminar_chat(e):
    crear_y_entrar(e)
    e.post("/webhook", json=payload("hola", "x1"))
    cid = e.get("/api/bandeja").json()["conversaciones"][0]["id"]
    # otro asesor no puede borrar un chat que tiene tomado alguien más
    e.post(f"/api/conversaciones/{cid}/tomar")
    otro = TestClient(main.app)
    otro.post("/api/registro", json={"nombre": "Beto", "email": "beto@uni.edu", "password": "clave1234"})
    beto = next(a for a in e.get("/api/asesores").json() if a["email"] == "beto@uni.edu")
    e.post(f"/api/asesores/{beto['id']}", json={"estado": "activo"})
    otro.post("/api/login", json={"email": "beto@uni.edu", "password": "clave1234"})
    assert otro.delete(f"/api/conversaciones/{cid}").status_code == 403
    assert e.delete(f"/api/conversaciones/{cid}").status_code == 200
    assert e.get("/api/bandeja").json()["conversaciones"] == []
    e.post("/webhook", json=payload("sigo aquí", "x2"))      # si vuelve a escribir, chat nuevo
    assert len(e.get("/api/bandeja").json()["conversaciones"]) == 1


def test_presentacion_al_tomar_chat(e):
    crear_y_entrar(e, nombre="Ana María Ruiz")
    e.post("/webhook", json=payload("hola", "pr1"))
    cid = e.get("/api/bandeja").json()["conversaciones"][0]["id"]
    r = e.post(f"/api/conversaciones/{cid}/tomar").json()
    assert r["presentacion"].startswith("Hola Laura, te saluda Ana del Área de Mercadeo")
    assert e.put("/api/presentacion", json={"texto": "Buenas {aspirante}! Soy {asesor} 👋"}).status_code == 200
    e.post(f"/api/conversaciones/{cid}/devolver")
    assert e.post(f"/api/conversaciones/{cid}/tomar").json()["presentacion"] == "Buenas Laura! Soy Ana 👋"
    e.put("/api/presentacion", json={"texto": "Hola {nombre_mal_escrito}"})
    e.post(f"/api/conversaciones/{cid}/devolver")
    assert e.post(f"/api/conversaciones/{cid}/tomar").json()["presentacion"] == "Hola {nombre_mal_escrito}"


def test_respuesta_en_vivo_envia_cada_parte_apenas_esta_lista(monkeypatch):
    import asyncio
    from app import ia as ia_mod

    trozos = ["Hola! Sistemas es noc", "turna\n--", "-\nQueda en *$3.101.700*\n---\n¿Ya termi",
              "naste el bachillerato?\n[[ASESOR: quiere inscribirse]]"]

    class Trozo:
        def __init__(self, t): self.text = t

    class Modelos:
        async def generate_content_stream(self, model, contents, config):
            async def gen():
                for t in trozos:
                    yield Trozo(t)
            return gen()

    class Cliente:
        class aio:
            models = Modelos()

    monkeypatch.setattr(ia_mod, "cliente", lambda: Cliente())
    ia_mod.estado.update(modelo_activo=None, ultimo_error="")
    enviadas = []

    async def al_parte(p):
        enviadas.append(p)

    r = asyncio.run(ia_mod.responder([], "info", False, False, "hola", al_parte=al_parte))
    assert enviadas == ["Hola! Sistemas es nocturna", "Queda en *$3.101.700*"]
    assert r.texto == "¿Ya terminaste el bachillerato?" and r.enviadas == 2
    assert r.escalar and r.motivo == "quiere inscribirse" and not r.error


def test_google_saturado_reintenta_y_luego_usa_respaldo(monkeypatch):
    import asyncio
    from app import ia as ia_mod
    llamados = []
    fallos = {"gemini-3.6-flash": 2, "gemini-3.8-flash": 1}

    class Resp:
        text = "Hola, te cuento"

    class Modelos:
        async def generate_content(self, model, contents, config):
            llamados.append(model)
            if fallos.get(model, 0) > 0:
                fallos[model] -= 1
                raise Exception("503 UNAVAILABLE The model is overloaded")
            return Resp()

    class Cliente:
        class aio:
            models = Modelos()

    async def sin_espera(_s):
        return None

    monkeypatch.setattr(ia_mod, "cliente", lambda: Cliente())
    monkeypatch.setattr(ia_mod.asyncio, "sleep", sin_espera)
    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-3.6-flash")
    ia_mod.estado.update(modelo_activo=None, ultimo_error="", no_disponibles=set(), volver_al_principal=0.0)
    r = asyncio.run(ia_mod.responder([], "info", False, False, "hola"))
    assert not r.error and r.texto == "Hola, te cuento"
    # 3.6 falla dos veces (intento + reintento), 3.8 falla una y funciona al reintentar
    assert llamados == ["gemini-3.6-flash", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.8-flash"]
    assert ia_mod.estado["modelo_activo"] == "gemini-3.8-flash"
    # pasado el tiempo de espera vuelve a probar el principal
    ia_mod.estado["volver_al_principal"] = 0.0
    asyncio.run(ia_mod.responder([], "info", False, False, "otra"))
    assert llamados[-1] == "gemini-3.6-flash"


def test_favicon(e):
    r = e.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg")
