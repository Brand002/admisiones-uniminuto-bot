"""Flujo de cada mensaje entrante: guardar, decidir si responde la IA o un asesor, y enviar."""
import asyncio
import logging
from datetime import timedelta

import httpx
from sqlalchemy import select

from app import config, ia, whatsapp
from app.db import (Conversacion, Mensaje, SessionLocal, ahora, asesores_en_turno, obtener_ajuste,
                    utc)

log = logging.getLogger("bot")
_locks: dict[str, asyncio.Lock] = {}

TEXTO_NO_SOPORTADO = (
    "¡Lo recibí! 🙌 Por ahora solo puedo leer mensajes de texto y notas de voz. "
    "¿Me cuentas por escrito qué te gustaría saber?"
)


def _historial(s, conv: Conversacion, excluir_id: int) -> list[dict]:
    filas = s.scalars(
        select(Mensaje).where(Mensaje.conversacion_id == conv.id, Mensaje.id != excluir_id,
                              Mensaje.origen != "sistema")
        .order_by(Mensaje.id.desc()).limit(config.MENSAJES_CONTEXTO)
    ).all()
    hist = []
    for m in reversed(filas):
        if m.origen == "usuario":
            hist.append({"rol": "user", "texto": m.texto})
        elif m.origen == "asesor":
            nombre = m.asesor.nombre if m.asesor else "asesor"
            hist.append({"rol": "model", "texto": f"[Asesor {nombre}] {m.texto}"})
        else:
            hist.append({"rol": "model", "texto": m.texto})
    return hist


def registrar_sistema(s, conv: Conversacion, texto: str) -> None:
    s.add(Mensaje(conversacion_id=conv.id, origen="sistema", texto=texto))


async def enviar(http: httpx.AsyncClient, conv: Conversacion, texto: str) -> str | None:
    if conv.es_simulada:
        return None
    return await whatsapp.enviar_texto(http, conv.telefono, texto)


async def procesar_entrante(http: httpx.AsyncClient, telefono: str, nombre: str | None, wa_msg_id: str | None,
                            tipo: str, texto: str | None = None, media_id: str | None = None,
                            simulada: bool = False) -> None:
    lock = _locks.setdefault(telefono, asyncio.Lock())
    async with lock:  # mensajes seguidos de la misma persona se atienden en orden
        try:
            await _procesar(http, telefono, nombre, wa_msg_id, tipo, texto, media_id, simulada)
        except Exception:
            log.exception("Error procesando mensaje de %s", telefono)


async def _procesar(http, telefono, nombre, wa_msg_id, tipo, texto, media_id, simulada):
    # 1) Duplicados: Meta a veces reenvía el mismo webhook
    if wa_msg_id:
        with SessionLocal() as s:
            if s.scalar(select(Mensaje.id).where(Mensaje.wa_id == wa_msg_id)):
                return

    # 2) Audio -> texto (para que el asesor también lo lea)
    if tipo == "audio" and media_id and not simulada:
        descargado = await whatsapp.descargar_media(http, media_id)
        texto = await ia.transcribir(*descargado) if descargado else "🎤 (no se pudo descargar el audio)"

    with SessionLocal() as s:
        conv = s.scalar(select(Conversacion).where(Conversacion.telefono == telefono))
        if not conv:
            conv = Conversacion(telefono=telefono, nombre=nombre, es_simulada=simulada)
            s.add(conv)
            s.flush()
        elif nombre and not conv.nombre:
            conv.nombre = nombre

        # Si un asesor tomó el chat y lo dejó abandonado, vuelve la IA
        if conv.modo == "humano":
            ref = utc(conv.ultimo_msg_asesor) or utc(conv.solicitado_en) or utc(conv.ultima_actividad)
            if ref and ahora() - ref > timedelta(hours=config.HORAS_AUTO_DEVOLVER_BOT):
                conv.modo, conv.asesor_id = "bot", None
                registrar_sistema(s, conv, "El chat volvió a la IA por inactividad del asesor.")

        entrada = Mensaje(conversacion_id=conv.id, origen="usuario", wa_id=wa_msg_id,
                          texto=texto or f"({tipo} no soportado)")
        s.add(entrada)
        conv.ultimo_msg_usuario = conv.ultima_actividad = ahora()
        conv.no_leidos += 1
        s.commit()

        modo = conv.modo
        if modo == "bot" and texto:
            historial = _historial(s, conv, entrada.id)
            conocimiento = obtener_ajuste(s, "conocimiento")
            hay_asesores = asesores_en_turno(s) > 0
            ya_solicitado = conv.necesita_asesor
        conv_id = conv.id

    # 3) Con asesor: la IA no responde, el asesor lo ve en el panel
    if modo == "humano":
        if wa_msg_id and not simulada:
            await whatsapp.marcar_leido(http, wa_msg_id, escribiendo=False)
        return

    if wa_msg_id and not simulada:
        await whatsapp.marcar_leido(http, wa_msg_id)

    if not texto:
        respuesta = ia.Respuesta(TEXTO_NO_SOPORTADO)
    else:
        respuesta = await ia.responder(historial, conocimiento, hay_asesores, ya_solicitado, texto)

    # 4) Guardar respuesta y, si aplica, la solicitud de asesor
    with SessionLocal() as s:
        conv = s.get(Conversacion, conv_id)
        if conv.modo == "humano":   # un asesor lo tomó mientras la IA pensaba: no enviamos
            return
        salida = Mensaje(conversacion_id=conv.id, origen="bot", texto=respuesta.texto)
        s.add(salida)
        if respuesta.escalar and not conv.necesita_asesor:
            conv.necesita_asesor = True
            conv.motivo = respuesta.motivo
            conv.solicitado_en = ahora()
            registrar_sistema(s, conv, f"🔔 Se solicitó un asesor: {respuesta.motivo}")
        conv.ultima_actividad = ahora()
        s.commit()
        error = await enviar(http, conv, respuesta.texto)
        if error:
            salida.error_envio = error
            s.commit()
