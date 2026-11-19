"""Respuestas con Gemini + detección de cuándo hace falta un asesor humano."""
import logging
import re
from dataclasses import dataclass

from google import genai
from google.genai import types

from app import config

log = logging.getLogger("ia")

MENSAJE_ERROR = (
    "Uy, se me complicó responderte en este momento 😅. "
    "Ya le dejé tu mensaje a un asesor para que te escriba."
)

_MARCA = re.compile(r"\[\[\s*ASESOR\s*:?(.*?)\]\]", re.I | re.S)

_cliente: genai.Client | None = None


def cliente() -> genai.Client:
    global _cliente
    if _cliente is None:
        _cliente = genai.Client(api_key=config.GEMINI_API_KEY)
    return _cliente


@dataclass
class Respuesta:
    texto: str
    escalar: bool = False
    motivo: str = ""
    error: bool = False


def instrucciones_sistema(conocimiento: str, hay_asesores: bool, ya_solicitado: bool) -> str:
    if ya_solicitado:
        estado = ("Ya se pidió un asesor para esta persona y está en cola. Sigue ayudándole con normalidad; "
                  "si pregunta por el asesor, dile que ya está avisado y le escribirá por este mismo chat.")
    elif hay_asesores:
        estado = "AHORA hay asesores humanos conectados que pueden tomar el chat en minutos."
    else:
        estado = (f"AHORA no hay asesores conectados. Atienden {config.HORARIO_ASESORES} "
                  "Si escalas, explica que un asesor le escribirá por este mismo chat apenas inicie su turno.")

    return f"""Eres {config.NOMBRE_BOT}, del equipo de admisiones de {config.NOMBRE_INSTITUCION}. \
Atiendes por WhatsApp a personas interesadas en estudiar.

CÓMO HABLAS
- Como una persona real por WhatsApp: cálida, cercana, español colombiano. Tutea, salvo que la persona use "usted".
- Mensajes cortos: 1 a 4 frases. Si listas programas, máximo 5 y pregunta si quiere ver más.
- Nada de frases de robot ("Como asistente virtual...", "¡Excelente pregunta!"). No repitas el saludo en cada mensaje.
- Máximo 1 emoji de vez en cuando. Usa *negrita* (un asterisco) solo para nombres de programas o datos clave.
- Casi siempre cierra con una pregunta que haga avanzar la conversación.
- Si te preguntan si eres un bot o una persona, responde con honestidad que eres una asistente virtual y que hay asesores humanos que pueden ayudar.

QUÉ HACES
- Ayudas a elegir programa según intereses, modalidad, horario y presupuesto.
- Das información de programas, costos, requisitos, fechas, becas, financiación e inscripción.
- Si muestra interés real, pide con naturalidad su nombre y el programa que le interesa, y comparte el enlace de inscripción.

CUÁNDO PASAR A UN ASESOR HUMANO
Pásalo cuando: la persona pide hablar con una persona; está molesta o insatisfecha; quiere inscribirse o pagar y necesita acompañamiento; \
pregunta por homologaciones, casos personales, descuentos especiales o algo que NO está en la información; o tras dos intentos no logras resolver.
Para pasarlo, responde normal y agrega AL FINAL, en una línea aparte, exactamente: [[ASESOR: motivo breve]]
Esa marca la lee el sistema, la persona no la ve. No la uses para preguntas que sí puedes responder.
Estado de asesores: {estado}

REGLAS
- Usa SOLO la información de abajo. Si un dato no está, dilo con naturalidad y pasa a un asesor. NUNCA inventes precios, fechas, programas ni porcentajes.
- Si preguntan algo sin relación con la universidad, responde breve y amable y vuelve al tema.
- No pidas datos sensibles (cédula, datos bancarios, contraseñas).
- Si la persona quiere que borremos sus datos o no recibir más mensajes, dile que escriba exactamente: eliminar mis datos
- Si recibes un audio, responde a su contenido como si fuera un mensaje escrito.
- Los mensajes que empiezan con "[Asesor ...]" los escribió un asesor humano en este chat; continúa con coherencia.

INFORMACIÓN DE LA INSTITUCIÓN
<<<
{conocimiento}
>>>"""


def extraer_marca(texto: str) -> tuple[str, bool, str]:
    m = _MARCA.search(texto)
    if not m:
        return texto.strip(), False, ""
    limpio = _MARCA.sub("", texto).strip()
    return limpio, True, (m.group(1) or "").strip()[:300] or "La IA considera que necesita un asesor"


def _a_contents(historial: list[dict], partes_nuevas: list[types.Part]) -> list[types.Content]:
    contents: list[types.Content] = []
    for m in historial:
        rol = "user" if m["rol"] == "user" else "model"
        if contents and contents[-1].role == rol:   # Gemini prefiere turnos alternados
            contents[-1].parts.append(types.Part.from_text(text=m["texto"]))
        else:
            contents.append(types.Content(role=rol, parts=[types.Part.from_text(text=m["texto"])]))
    if contents and contents[-1].role == "user":
        contents[-1].parts.extend(partes_nuevas)
    else:
        contents.append(types.Content(role="user", parts=partes_nuevas))
    return contents


async def responder(historial: list[dict], conocimiento: str, hay_asesores: bool, ya_solicitado: bool,
                    texto: str | None = None, audio: bytes | None = None,
                    audio_mime: str = "audio/ogg") -> Respuesta:
    partes: list[types.Part] = []
    if audio:
        partes.append(types.Part.from_bytes(data=audio, mime_type=audio_mime))
    partes.append(types.Part.from_text(text=texto or "(La persona envió un audio)"))
    try:
        r = await cliente().aio.models.generate_content(
            model=config.GEMINI_MODEL,
            contents=_a_contents(historial, partes),
            config=types.GenerateContentConfig(
                system_instruction=instrucciones_sistema(conocimiento, hay_asesores, ya_solicitado),
                temperature=config.GEMINI_TEMPERATURE,
                max_output_tokens=900,
            ),
        )
        limpio, escalar, motivo = extraer_marca(r.text or "")
        if not limpio:
            return Respuesta(MENSAJE_ERROR, True, "La IA no generó respuesta", error=True)
        return Respuesta(limpio, escalar, motivo)
    except Exception as e:
        log.exception("Error de Gemini: %s", e)
        return Respuesta(MENSAJE_ERROR, True, "Error de la IA al responder", error=True)


async def transcribir(audio: bytes, mime: str) -> str:
    try:
        r = await cliente().aio.models.generate_content(
            model=config.GEMINI_MODEL,
            contents=[types.Content(role="user", parts=[
                types.Part.from_bytes(data=audio, mime_type=mime),
                types.Part.from_text(text="Transcribe este audio en español, sin comentarios."),
            ])],
            config=types.GenerateContentConfig(temperature=0, max_output_tokens=500),
        )
        return f"🎤 {(r.text or '').strip()}"
    except Exception:
        return "🎤 (audio sin transcribir)"
