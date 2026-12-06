# src/modulo_jornada/jornada.py
"""Módulo de jornada (gerenciador de sessões e ciclo de vida de pedidos).

Este módulo organiza o atendimento em duas classes complementares:

1️⃣ **OrderSession**: Representa o ciclo de vida e carrinho de UMA única mesa/microfone (`origem`).
   - Mantém estado (`ACTIVE`, `PENDING`, `COMPLETED`), carrinho isolado (`Cart`), timestamps de interação.
   - Aplica regras de negócio específicas daquela mesa (RF07: não avançar sob ambiguidade/indisponibilidade).

2️⃣ **SessionManager**: Orquestrador/Registry de múltiplas sessões simultâneas em memória.
   - Mapeia `origem -> OrderSession` (ex: "mesa_01", "mic_balcao", "mic_totem_streaming").
   - Recupera a sessão existente ou cria uma nova sob demanda.
   - Permite listar comandas abertas e gerenciar timeout/inatividade (RNF07).
"""

from __future__ import annotations

import math
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Dict, List, Any, Optional, Deque, Tuple

from src.modulo_catalogo.repository import CatalogoRepository

ITEM_STATUS_AGUARDANDO = "AGUARDANDO"
ITEM_STATUS_ENVIADO = "ENVIADO"
ITEM_STATUS_CANCELAMENTO_SOLICITADO = "CANCELAMENTO_SOLICITADO"


def _default_confirm_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("A7_ITEM_CONFIRM_SECONDS", "30")))
    except ValueError:
        return 30.0


class SessionState(Enum):
    """Representa os estados possíveis da sessão de pedido."""
    ACTIVE = auto()
    PENDING = auto()
    CONFIRMADO = auto()
    CONFIRMED = CONFIRMADO
    COMPLETED = auto()


@dataclass
class CartItem:
    produto_id: int
    nome: str
    quantidade: int
    preco_unitario: float
    variacoes: List[str] = field(default_factory=list)
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    status: str = ITEM_STATUS_AGUARDANDO
    added_at: float = field(default_factory=time.time)
    confirm_at: Optional[float] = None
    confirmed_at: Optional[float] = None
    cancel_requested_at: Optional[float] = None
    cancel_requested_qty: int = 0
    subtotal: float = field(init=False)

    def __post_init__(self) -> None:
        self.subtotal = round(self.quantidade * self.preco_unitario, 2)

    def to_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        agora = time.time() if now is None else now
        remaining = 0
        if self.status == ITEM_STATUS_AGUARDANDO and self.confirm_at is not None:
            remaining = max(0, math.ceil(self.confirm_at - agora))
        return {
            "item_id": self.item_id,
            "produto_id": self.produto_id,
            "nome": self.nome,
            "quantidade": self.quantidade,
            "preco_unitario": self.preco_unitario,
            "variacoes": self.variacoes,
            "subtotal": self.subtotal,
            "status": self.status,
            "added_at": self.added_at,
            "confirm_at": self.confirm_at,
            "confirmed_at": self.confirmed_at,
            "remaining_seconds": remaining,
            "cancel_requested_qty": self.cancel_requested_qty,
        }


class Cart:
    """Carrinho de compras isolado em memória com janela de confirmação por item."""

    def __init__(self, confirm_seconds: Optional[float] = None) -> None:
        self.itens: List[CartItem] = []
        self.total: float = 0.0
        self.confirm_seconds: float = (
            _default_confirm_seconds() if confirm_seconds is None else max(0.0, float(confirm_seconds))
        )

    def add_item(self, item: CartItem, now: Optional[float] = None) -> None:
        """Adiciona item com cronômetro individual de confirmação."""
        agora = time.time() if now is None else now
        item.variacoes = sorted(set(item.variacoes))
        item.added_at = agora
        if item.status == ITEM_STATUS_AGUARDANDO:
            if self.confirm_seconds <= 0:
                item.status = ITEM_STATUS_ENVIADO
                item.confirm_at = agora
                item.confirmed_at = agora
            else:
                item.confirm_at = agora + self.confirm_seconds
        self.itens.append(item)
        self._recalc_total()

    def confirm_expired_items(self, now: Optional[float] = None) -> List[CartItem]:
        """Promove itens cujo prazo de confirmação expirou para ENVIADO."""
        agora = time.time() if now is None else now
        confirmados: List[CartItem] = []
        for item in self.itens:
            if item.status == ITEM_STATUS_AGUARDANDO and item.confirm_at is not None and agora >= item.confirm_at:
                item.status = ITEM_STATUS_ENVIADO
                item.confirmed_at = agora
                confirmados.append(item)
        return confirmados

    def confirm_all_pending(self, now: Optional[float] = None) -> List[CartItem]:
        """Promove imediatamente todos os itens em contagem para ENVIADO."""
        agora = time.time() if now is None else now
        confirmados: List[CartItem] = []
        for item in self.itens:
            if item.status == ITEM_STATUS_AGUARDANDO:
                item.status = ITEM_STATUS_ENVIADO
                item.confirm_at = agora
                item.confirmed_at = agora
                confirmados.append(item)
        return confirmados

    def remove_item(self, produto_id: int, quantidade: Optional[int] = None) -> bool:
        """Remove ou decrementa um item diretamente (uso administrativo/operador)."""
        restante = quantidade
        removido = False
        for i in range(len(self.itens) - 1, -1, -1):
            existing = self.itens[i]
            if existing.produto_id != produto_id:
                continue
            removido = True
            if restante is None or existing.quantidade <= restante:
                if restante is not None:
                    restante -= existing.quantidade
                self.itens.pop(i)
            else:
                existing.quantidade -= restante
                existing.subtotal = round(existing.quantidade * existing.preco_unitario, 2)
                restante = 0
            if restante is not None and restante <= 0:
                break
        if removido:
            self._recalc_total()
        return removido

    def request_remove_item(
        self, produto_id: int, quantidade: Optional[int] = None, now: Optional[float] = None
    ) -> Tuple[int, int]:
        """
        Regra do cliente: remove imediatamente itens ainda em AGUARDANDO;
        para itens já ENVIADO, solicita cancelamento ao gestor.
        Retorna (qtd_removida_imediata, qtd_solicitada_gestor).
        """
        agora = time.time() if now is None else now
        self.confirm_expired_items(agora)
        restante = quantidade
        removido = 0
        solicitado = 0

        for i in range(len(self.itens) - 1, -1, -1):
            item = self.itens[i]
            if item.produto_id != produto_id or item.status != ITEM_STATUS_AGUARDANDO:
                continue
            if restante is None or item.quantidade <= restante:
                removido += item.quantidade
                if restante is not None:
                    restante -= item.quantidade
                self.itens.pop(i)
            else:
                item.quantidade -= restante
                item.subtotal = round(item.quantidade * item.preco_unitario, 2)
                removido += restante
                restante = 0
            if restante is not None and restante <= 0:
                break

        if restante is None or restante > 0:
            for item in reversed(self.itens):
                if item.produto_id != produto_id or item.status == ITEM_STATUS_AGUARDANDO:
                    continue
                alvo = item.quantidade if restante is None else min(restante, item.quantidade)
                disponivel = item.quantidade - item.cancel_requested_qty
                item.status = ITEM_STATUS_CANCELAMENTO_SOLICITADO
                if disponivel > 0:
                    item.cancel_requested_qty = min(item.quantidade, item.cancel_requested_qty + min(alvo, disponivel))
                else:
                    item.cancel_requested_qty = item.quantidade
                item.cancel_requested_at = agora
                solicitado += alvo
                if restante is not None:
                    restante -= alvo
                    if restante <= 0:
                        break

        if removido > 0:
            self._recalc_total()
        return removido, solicitado

    def request_cancel_all(self, now: Optional[float] = None) -> Tuple[int, int]:
        """Remove itens AGUARDANDO e solicita cancelamento ao gestor para os já ENVIADO."""
        agora = time.time() if now is None else now
        self.confirm_expired_items(agora)
        removidos = 0
        solicitados = 0
        mantidos: List[CartItem] = []
        for item in self.itens:
            if item.status == ITEM_STATUS_AGUARDANDO:
                removidos += item.quantidade
            else:
                item.status = ITEM_STATUS_CANCELAMENTO_SOLICITADO
                item.cancel_requested_qty = item.quantidade
                item.cancel_requested_at = agora
                solicitados += item.quantidade
                mantidos.append(item)
        self.itens = mantidos
        self._recalc_total()
        return removidos, solicitados

    def aprovar_cancelamento_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        """Aprova cancelamento (total ou parcial) de um item — ação exclusiva do gestor."""
        for i, item in enumerate(self.itens):
            if item.item_id != item_id:
                continue
            qtd_cancelar = item.cancel_requested_qty if item.cancel_requested_qty > 0 else item.quantidade
            qtd_efetiva = min(qtd_cancelar, item.quantidade)
            if qtd_efetiva >= item.quantidade:
                self.itens.pop(i)
            else:
                item.quantidade -= qtd_efetiva
                item.subtotal = round(item.quantidade * item.preco_unitario, 2)
                item.status = ITEM_STATUS_ENVIADO
                item.cancel_requested_qty = 0
                item.cancel_requested_at = None
            self._recalc_total()
            return {"item_id": item_id, "nome": item.nome, "quantidade_cancelada": qtd_efetiva}
        return None

    def recusar_cancelamento_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        """Recusa solicitação de cancelamento e mantém item como ENVIADO — ação exclusiva do gestor."""
        for item in self.itens:
            if item.item_id != item_id:
                continue
            item.status = ITEM_STATUS_ENVIADO
            item.cancel_requested_qty = 0
            item.cancel_requested_at = None
            return {"item_id": item_id, "nome": item.nome}
        return None

    def clear(self) -> None:
        self.itens.clear()
        self.total = 0.0

    def _recalc_total(self) -> None:
        self.total = round(sum(i.subtotal for i in self.itens), 2)

    def to_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        agora = time.time() if now is None else now
        return {
            "itens": [i.to_dict(agora) for i in self.itens],
            "total": self.total,
        }

    def to_restaurante_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Retorna apenas os itens já enviados ao restaurante (fora da contagem de 30s)."""
        agora = time.time() if now is None else now
        enviados = [i for i in self.itens if i.status != ITEM_STATUS_AGUARDANDO]
        return {
            "itens": [i.to_dict(agora) for i in enviados],
            "total": round(sum(i.subtotal for i in enviados), 2),
        }


class OrderSession:
    """Representa a sessão individual de UMA origem/mesa/totem."""

    def __init__(self, origem: str, confirm_seconds: Optional[float] = None):
        self.origem: str = origem
        self.state: SessionState = SessionState.ACTIVE
        self.cart: Cart = Cart(confirm_seconds=confirm_seconds)
        self.pending_reason: Optional[str] = None
        self.last_user_text: Optional[str] = None
        self.last_message: Optional[str] = None
        self.last_intent: Optional[str] = None
        self.order_id: Optional[str] = None
        self.created_at: float = time.time()
        self.last_updated: float = time.time()

    def _reset_pending(self) -> None:
        self.pending_reason = None
        if self.state in (SessionState.PENDING, SessionState.CONFIRMADO, SessionState.COMPLETED):
            if self.state in (SessionState.CONFIRMADO, SessionState.COMPLETED):
                self.order_id = None
            self.state = SessionState.ACTIVE

    def handle_nlu_result(
        self, nlu_payload: Dict[str, Any], catalogo_repo: Optional[CatalogoRepository] = None
    ) -> Dict[str, Any]:
        """
        Processa um evento de NLU para esta sessão específica.
        Aplica a regra RF07 de dúvida explícita / ambiguidade.
        """
        self.last_updated = time.time()

        # 1. Erro ou baixa confiança do áudio (I5 / RF07)
        if nlu_payload.get("intencao") == "INDETERMINADO":
            self.state = SessionState.PENDING
            self.pending_reason = "Confiança baixa na transcrição de áudio."
            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": self.pending_reason,
                "carrinho": None,
            }

        intencao = nlu_payload.get("intencao")
        entidades = nlu_payload.get("entidades", {})
        itens = nlu_payload.get("itens") or entidades.get("itens", [])
        repo = catalogo_repo or CatalogoRepository(json_path="data/cardapio_mock.json")

        # 2. Intenção ADICIONAR_ITEM
        if intencao == "ADICIONAR_ITEM":
            # Caso 2A: Lista de múltiplos itens detectados pelo SLM
            if itens:
                itens_adicionados = []
                itens_indisponiveis = list(nlu_payload.get("itens_invalidos", []))

                for it in itens:
                    p_id = it.get("produto_id")
                    p_nome = it.get("nome") or it.get("produto")
                    p_qtd = it.get("quantidade", 1)

                    produto = None
                    if p_id:
                        for p in repo.produtos:
                            if p.id == p_id:
                                produto = p
                                break
                    if not produto and p_nome:
                        produto = repo.buscar_produto_com_fuzzy(p_nome)

                    if not produto or not produto.disponibilidade:
                        itens_indisponiveis.append(p_nome or f"ID {p_id}")
                    else:
                        cart_item = CartItem(
                            produto_id=produto.id,
                            nome=produto.nome,
                            quantidade=p_qtd,
                            preco_unitario=produto.preco,
                            variacoes=list(it.get("variacoes", [])),
                        )
                        self.cart.add_item(cart_item)
                        itens_adicionados.append(f"{p_qtd}x {produto.nome}")

                if itens_indisponiveis:
                    self.state = SessionState.PENDING
                    self.pending_reason = f"Item(ns) indisponível(is) ou não encontrado(s): {', '.join(itens_indisponiveis)}."
                    msg = (
                        f"Adicionado: {', '.join(itens_adicionados)}. Atenção: {self.pending_reason}"
                        if itens_adicionados else self.pending_reason
                    )
                    return {
                        "origem": self.origem,
                        "estado": self.state.name,
                        "mensagem": msg,
                        "carrinho": self.cart.to_dict(),
                    }

                if itens_adicionados:
                    self._reset_pending()
                    return {
                        "origem": self.origem,
                        "estado": self.state.name,
                        "mensagem": f"Item(ns) adicionado(s): {', '.join(itens_adicionados)}.",
                        "carrinho": self.cart.to_dict(),
                    }

            # Caso 2B: Formato clássico de produto único (retrocompatibilidade)
            disponivel = entidades.get("disponivel")
            produto_id = entidades.get("produto_id")
            produto_nome = entidades.get("produto")
            quantidade = entidades.get("quantidade", 1)

            if not disponivel or produto_id is None:
                self.state = SessionState.PENDING
                self.pending_reason = (
                    f"Item '{produto_nome}' indisponível ou não reconhecido no catálogo. "
                    "Solicite ao cliente que escolha outro produto."
                )
                return {
                    "origem": self.origem,
                    "estado": self.state.name,
                    "mensagem": self.pending_reason,
                    "carrinho": None,
                }

            produto = repo.buscar_produto(produto_nome)
            if not produto:
                self.state = SessionState.PENDING
                self.pending_reason = "Produto não encontrado no catálogo após validação."
                return {
                    "origem": self.origem,
                    "estado": self.state.name,
                    "mensagem": self.pending_reason,
                    "carrinho": None,
                }

            item = CartItem(
                produto_id=produto.id,
                nome=produto.nome,
                quantidade=quantidade,
                preco_unitario=produto.preco,
                variacoes=list(entidades.get("variacoes", [])),
            )
            self.cart.add_item(item)
            self._reset_pending()

            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": f"Item '{produto.nome}' adicionado ({quantidade}x) na origem '{self.origem}'.",
                "carrinho": self.cart.to_dict(),
            }

        # 3. Intenção REMOVER_ITEM
        if intencao == "REMOVER_ITEM":
            itens_removidos = []
            itens_solicitados = []
            for it in (itens or ([entidades] if entidades.get("produto_id") else [])):
                p_id = it.get("produto_id")
                p_nome = it.get("nome") or it.get("produto")
                p_qtd = it.get("quantidade", 1)

                produto = None
                if p_id:
                    for p in repo.produtos:
                        if p.id == p_id:
                            produto = p
                            break
                if not produto and p_nome:
                    produto = repo.buscar_produto_com_fuzzy(p_nome)

                if produto:
                    rem, sol = self.cart.request_remove_item(produto.id, quantidade=p_qtd)
                    if rem > 0:
                        itens_removidos.append(f"{rem}x {produto.nome}")
                    if sol > 0:
                        itens_solicitados.append(f"{sol}x {produto.nome}")

            partes_msg = []
            if itens_removidos:
                partes_msg.append(f"Item(ns) removido(s): {', '.join(itens_removidos)}.")
            if itens_solicitados:
                partes_msg.append(
                    f"Já enviado(s) ao restaurante ({', '.join(itens_solicitados)}): "
                    "cancelamento solicitado ao gestor."
                )
            if partes_msg:
                if self.state == SessionState.PENDING:
                    self._reset_pending()
                return {
                    "origem": self.origem,
                    "estado": self.state.name,
                    "mensagem": " ".join(partes_msg),
                    "carrinho": self.cart.to_dict(),
                }
            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": "Nenhum dos itens informados foi encontrado no carrinho para remoção.",
                "carrinho": self.cart.to_dict(),
            }

        # 4. Intenção CANCELAR_PEDIDO
        if intencao == "CANCELAR_PEDIDO":
            removidos, solicitados = self.cart.request_cancel_all()
            self.pending_reason = None
            if solicitados > 0:
                msg = (
                    "Itens ainda na janela de 30s foram removidos. "
                    "Para os itens já enviados ao restaurante, o cancelamento foi solicitado ao gestor."
                    if removidos > 0
                    else "Este pedido já foi enviado ao restaurante. Solicitação de cancelamento enviada ao gestor."
                )
                return {
                    "origem": self.origem,
                    "estado": self.state.name,
                    "mensagem": msg,
                    "carrinho": self.cart.to_dict(),
                }
            self.state = SessionState.ACTIVE
            self.order_id = None
            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": f"Pedido cancelado e carrinho esvaziado para a origem '{self.origem}'.",
                "carrinho": self.cart.to_dict(),
            }

        # 5. Intenção CONFIRMAR_PEDIDO ou PEDIR_CONTA
        if intencao in ("CONFIRMAR_PEDIDO", "PEDIR_CONTA"):
            if not self.cart.itens:
                return {
                    "origem": self.origem,
                    "estado": self.state.name,
                    "mensagem": "Não é possível confirmar um pedido com carrinho vazio.",
                    "carrinho": self.cart.to_dict(),
                }
            self.cart.confirm_all_pending()
            self.state = SessionState.CONFIRMED
            self.pending_reason = None
            if self.order_id is None:
                self.order_id = str(uuid.uuid4())
            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": f"Pedido confirmado com sucesso! Total: R$ {self.cart.total:.2f}.",
                "carrinho": self.cart.to_dict(),
            }

        # 6. Intenção INICIAR_PEDIDO (saudação / abertura de comanda por voz)
        if intencao == "INICIAR_PEDIDO":
            if self.state in (SessionState.CONFIRMADO, SessionState.COMPLETED):
                self.cart.clear()
                self.order_id = None
            self._reset_pending()
            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": f"Pedido aberto para {self.origem}",
                "carrinho": self.cart.to_dict(),
            }

        # 7. Intenção CONSULTAR_CARDAPIO (exibição do cardápio na tela)
        if intencao == "CONSULTAR_CARDAPIO":
            if self.state == SessionState.PENDING:
                self._reset_pending()
            return {
                "origem": self.origem,
                "estado": self.state.name,
                "mensagem": "Exibindo o cardápio completo na tela.",
                "carrinho": self.cart.to_dict(),
            }

        # Demais intenções: se veio com fala clara, limpa PENDING anterior sem alterar o carrinho
        if self.state == SessionState.PENDING:
            self._reset_pending()
        return {
            "origem": self.origem,
            "estado": self.state.name,
            "mensagem": "Não entendi esse comando. Você pode adicionar/remover itens, ver o cardápio, confirmar ou cancelar o pedido.",
            "carrinho": self.cart.to_dict(),
        }

    def to_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        return {
            "origem": self.origem,
            "estado": self.state.name,
            "pending_reason": self.pending_reason,
            "texto_usuario": self.last_user_text,
            "mensagem": self.last_message,
            "intencao": self.last_intent,
            "order_id": self.order_id,
            "created_at": self.created_at,
            "last_updated": self.last_updated,
            "carrinho": self.cart.to_dict(now),
        }

    def to_restaurante_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        data = self.to_dict(now)
        data["carrinho"] = self.cart.to_restaurante_dict(now)
        return data


class SessionManager:
    """
    Gerenciador global (Registry) de múltiplas sessões em memória.
    Indexa sessões por 'origem' (nome do microfone, mesa ou totem).
    """

    def __init__(
        self,
        catalogo_repo: Optional[CatalogoRepository] = None,
        max_idempotency_keys: int = 1000,
        confirm_seconds: Optional[float] = None,
    ):
        self.catalogo_repo = catalogo_repo or CatalogoRepository(json_path="data/cardapio_mock.json")
        self.confirm_seconds = confirm_seconds
        self.sessions: Dict[str, OrderSession] = {}
        self._listeners: List[Any] = []
        self._processed_message_ids: Deque[str] = deque(maxlen=max_idempotency_keys)

    def subscribe(self, listener: Any) -> Any:
        """Registra um observador para cada resultado processado pela jornada."""
        if listener not in self._listeners:
            self._listeners.append(listener)
        return listener

    def unsubscribe(self, listener: Any) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify_listeners(self, payload: Dict[str, Any]) -> None:
        for listener in list(self._listeners):
            listener(payload)

    def get_or_create_session(self, origem: str) -> OrderSession:
        """Recupera a sessão ativa para a origem informada ou instancia uma nova."""
        if origem not in self.sessions:
            self.sessions[origem] = OrderSession(origem=origem, confirm_seconds=self.confirm_seconds)
        return self.sessions[origem]

    def handle_nlu_result(self, nlu_payload: Dict[str, Any], origem: Optional[str] = None) -> Dict[str, Any]:
        """
        Recebe o resultado do NLU, identifica a origem e despacha para a OrderSession correspondente.
        Garante idempotência (RNF06) ignorando message_ids duplicados em retransmissões.
        """
        origem_id = origem or nlu_payload.get("origem", "default")
        session = self.get_or_create_session(origem_id)

        message_id = nlu_payload.get("message_id")
        if message_id:
            msg_key = str(message_id).strip()
            if msg_key in self._processed_message_ids:
                return {
                    "origem": session.origem,
                    "estado": session.state.name,
                    "mensagem": f"Evento duplicado ignorado (message_id={msg_key}).",
                    "carrinho": session.cart.to_dict(),
                    "duplicado": True,
                }
            self._processed_message_ids.append(msg_key)

        texto_usuario = nlu_payload.get("texto_transcrito") or nlu_payload.get("texto_bruto") or ""
        intencao = nlu_payload.get("intencao")
        result = session.handle_nlu_result(nlu_payload, catalogo_repo=self.catalogo_repo)
        session.last_user_text = texto_usuario
        session.last_message = result.get("mensagem")
        session.last_intent = intencao
        broadcast_payload = {
            **result,
            "intencao": intencao,
            "texto_usuario": texto_usuario,
            "confianca": nlu_payload.get("confianca"),
            "pending_reason": session.pending_reason,
            "created_at": session.created_at,
            "last_updated": session.last_updated,
            "order_id": session.order_id,
            "carrinho": session.cart.to_dict(),
        }
        if message_id:
            broadcast_payload["message_id"] = str(message_id)
        self._notify_listeners(broadcast_payload)
        return result

    def obter_sessao(self, origem: str) -> Optional[OrderSession]:
        return self.sessions.get(origem)

    def encerrar_sessao(self, origem: str) -> bool:
        if origem in self.sessions:
            del self.sessions[origem]
            return True
        return False

    def processar_itens_expirados(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Promove itens com cronômetro expirado e notifica listeners (WebSocket)."""
        agora = time.time() if now is None else now
        eventos: List[Dict[str, Any]] = []
        for sess in list(self.sessions.values()):
            confirmados = sess.cart.confirm_expired_items(agora)
            if not confirmados:
                continue
            sess.last_updated = agora
            resumo = ", ".join(f"{i.quantidade}x {i.nome}" for i in confirmados)
            msg = f"Enviado ao restaurante: {resumo}."
            payload = {
                **sess.to_dict(agora),
                "evento_tipo": "ITEM_CONFIRMADO",
                "texto_usuario": "",
                "mensagem": msg,
                "itens_confirmados": [i.to_dict(agora) for i in confirmados],
            }
            self._notify_listeners(payload)
            eventos.append(payload)
        return eventos

    def aprovar_cancelamento_item(self, origem: str, item_id: str) -> Optional[Dict[str, Any]]:
        """Aprova o cancelamento de um item já enviado (ação exclusiva do gestor)."""
        sess = self.obter_sessao(origem)
        if not sess:
            return None
        res = sess.cart.aprovar_cancelamento_item(item_id)
        if not res:
            return None
        agora = time.time()
        if not sess.cart.itens and sess.state == SessionState.CONFIRMADO:
            sess.state = SessionState.ACTIVE
            sess.order_id = None
        msg = f"O gestor aprovou o cancelamento de {res['quantidade_cancelada']}x {res['nome']}."
        sess.last_updated = agora
        sess.last_message = msg
        payload = {
            **sess.to_dict(agora),
            "evento_tipo": "CANCELAMENTO_APROVADO",
            "texto_usuario": "",
            "mensagem": msg,
        }
        self._notify_listeners(payload)
        return payload

    def recusar_cancelamento_item(self, origem: str, item_id: str) -> Optional[Dict[str, Any]]:
        """Recusa a solicitação de cancelamento de um item (ação exclusiva do gestor)."""
        sess = self.obter_sessao(origem)
        if not sess:
            return None
        res = sess.cart.recusar_cancelamento_item(item_id)
        if not res:
            return None
        agora = time.time()
        msg = f"O gestor manteve {res['nome']} no pedido (cancelamento não aprovado)."
        sess.last_updated = agora
        sess.last_message = msg
        payload = {
            **sess.to_dict(agora),
            "evento_tipo": "CANCELAMENTO_RECUSADO",
            "texto_usuario": "",
            "mensagem": msg,
        }
        self._notify_listeners(payload)
        return payload

    def listar_sessoes_ativas(self) -> List[Dict[str, Any]]:
        """Devolve todas as comandas/sessões para exibição no frontend (B6)."""
        self.processar_itens_expirados()
        return [sess.to_dict() for sess in self.sessions.values()]

    def listar_sessoes_restaurante(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Devolve apenas comandas e itens efetivamente enviados ao restaurante."""
        agora = time.time() if now is None else now
        self.processar_itens_expirados(agora)
        resultado: List[Dict[str, Any]] = []
        for sess in self.sessions.values():
            dados = sess.to_restaurante_dict(agora)
            if dados["carrinho"]["itens"]:
                resultado.append(dados)
        return resultado

    def limpar_sessoes_inativas(self, timeout_segundos: float = 300.0) -> int:
        """Aplica a regra RNF07 de timeout de sessão inativa."""
        agora = time.time()
        expiradas = [
            origem for origem, sess in self.sessions.items()
            if agora - sess.last_updated > timeout_segundos
        ]
        for origem in expiradas:
            del self.sessions[origem]
        return len(expiradas)

    # Propriedades de conveniência para retrocompatibilidade com a sessão 'default'
    @property
    def cart(self) -> Cart:
        return self.get_or_create_session("default").cart

    @property
    def state(self) -> SessionState:
        return self.get_or_create_session("default").state

    @property
    def pending_reason(self) -> Optional[str]:
        return self.get_or_create_session("default").pending_reason


__all__ = [
    "SessionManager",
    "OrderSession",
    "SessionState",
    "Cart",
    "CartItem",
    "ITEM_STATUS_AGUARDANDO",
    "ITEM_STATUS_ENVIADO",
    "ITEM_STATUS_CANCELAMENTO_SOLICITADO",
]
