# src/modulo_nlu/subscriber.py
"""Ingestão do evento do barramento (B1/B2/B3 - Arquitetura 6c - I5 -> A7)."""

from typing import Any, Dict, Union
from src.modulo_nlu.classifier import IntentClassifier


class AudioEventSubscriber:
    """
    Ingestão do Barramento recebendo eventos de transcrição do I5 (`ods.i5.transcript`).
    Suporta nativamente o contrato oficial da Arquitetura 6c (`EV-SINAL`):
        {
          "message_type": "event",
          "message_id": "<uuid4>",
          "schema": "ods.i5.transcript",
          "schema_version": "1.0",
          "producer": "I5",
          "published_at": "2026-09-25T12:32:28.120Z",
          "captured_at": "2026-09-25T12:32:25.400Z",
          "source_id": "mic0",
          "session_id": "<uuid4>",
          "sequence": 0,
          "artifact_version": "whisper-small-pt-1.0",
          "payload": {
            "start_at": "2026-09-25T12:32:25.400Z",
            "end_at": "2026-09-25T12:32:28.000Z",
            "transcribed_text": "eh, quero um suco de laranja",
            "normalized_text": "quero um suco de laranja",
            "language": "pt-BR",
            "confidence": 0.91,
            "uncertain": false
          }
        }
    Mantém retrocompatibilidade com payloads simplificados/legados para testes unitários.
    """

    def __init__(self, classifier: Union[IntentClassifier, Any]):
        self.classifier = classifier

    def on_message_received(self, event_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normaliza o contrato do envelope 6c (`ods.i5.transcript`) e processa o texto no NLU.
        Garante propagação de `origem` (`source_id`), `message_id`, `session_id`, `sequence` e `uncertain`.
        """
        payload = event_payload.get("payload", event_payload)
        if not isinstance(payload, dict):
            payload = {}

        message_id = event_payload.get("message_id") or payload.get("message_id")
        session_id = event_payload.get("session_id") or payload.get("session_id")
        sequence = event_payload.get("sequence") if "sequence" in event_payload else payload.get("sequence")
        captured_at = (
            event_payload.get("captured_at")
            or payload.get("start_at")
            or event_payload.get("published_at")
            or event_payload.get("occurred_at")
            or payload.get("timestamp_inicio")
        )

        # Texto bruto (transcribed_text no contrato 6c) e texto limpo (normalized_text)
        transcribed_text = (
            payload.get("transcribed_text")
            if payload.get("transcribed_text") is not None
            else (payload.get("texto_transcrito") or payload.get("texto", ""))
        )
        normalized_text = payload.get("normalized_text") or payload.get("texto_preprocessado")
        texto_para_nlu = str(transcribed_text or normalized_text or "")

        # Confiança média do trecho (confidence no contrato 6c)
        confianca = payload.get("confidence")
        if confianca is None:
            confianca = payload.get("confianca_geral")
        if confianca is None:
            confianca = payload.get("confianca", 0.0)
        confianca = float(confianca)

        # Identificador do microfone/mesa (source_id no envelope EV-SINAL 6c, ou origem em mocks)
        origem = (
            payload.get("origem")
            or event_payload.get("source_id")
            or payload.get("source_id")
            or event_payload.get("origem")
            or "default"
        )
        uncertain = bool(payload.get("uncertain", False))
        duvida_explicita = bool(payload.get("duvida_explicita", False)) or uncertain

        # Regra de corte para baixas confianças de áudio ou incerteza sinalizada (I5 / RF07)
        if confianca < 0.5 or duvida_explicita:
            res_indeterminado: Dict[str, Any] = {
                "origem": origem,
                "source_id": origem,
                "intencao": "INDETERMINADO",
                "texto_bruto": texto_para_nlu,
                "texto_transcrito": texto_para_nlu,
                "transcribed_text": texto_para_nlu,
                "normalized_text": normalized_text or texto_para_nlu.lower().strip(),
                "confianca": confianca,
                "confidence": confianca,
                "uncertain": True,
                "duvida_explicita": True,
                "erro": "Confiança do áudio muito baixa ou sinalizada como incerta (uncertain=True)",
            }
            if message_id:
                res_indeterminado["message_id"] = message_id
            if session_id:
                res_indeterminado["session_id"] = session_id
            if sequence is not None:
                res_indeterminado["sequence"] = sequence
            if captured_at:
                res_indeterminado["captured_at"] = captured_at
                res_indeterminado["occurred_at"] = captured_at
            return res_indeterminado

        # Processa e classifica a intenção via NLU
        resultado = self.classifier.classify(texto_para_nlu)
        resultado["origem"] = origem
        resultado["source_id"] = origem
        resultado["confianca"] = confianca
        resultado["confidence"] = confianca
        resultado["texto_transcrito"] = texto_para_nlu
        resultado["transcribed_text"] = texto_para_nlu
        if normalized_text is not None:
            resultado["normalized_text"] = normalized_text
        resultado["uncertain"] = False
        if message_id:
            resultado["message_id"] = message_id
        if session_id:
            resultado["session_id"] = session_id
        if sequence is not None:
            resultado["sequence"] = sequence
        if captured_at:
            resultado["captured_at"] = captured_at
            resultado["occurred_at"] = captured_at

        return resultado
