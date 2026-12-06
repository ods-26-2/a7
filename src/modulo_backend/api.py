"""Servidor FastAPI para o terminal de operação do projeto A7."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from threading import RLock
import time
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set
from urllib.parse import quote
import uuid

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from src.modulo_backend.sales_store import SalesMetricsStore
from src.modulo_catalogo.repository import CatalogoRepository
from src.modulo_jornada.jornada import CartItem, SessionManager, SessionState
from src.modulo_nlu.classifier import IntentClassifier
from src.modulo_nlu.slm_classifier import SLMIntentClassifier
from src.modulo_nlu.subscriber import AudioEventSubscriber

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = PROJECT_ROOT / "web"
WEB_PUBLIC_DIR = WEB_DIR / "public"
WEB_ADMIN_DIR = WEB_DIR / "admin"
ADMIN_COOKIE_NAME = "a7_admin_session"
ADMIN_SESSION_TTL = int(os.getenv("A7_ADMIN_SESSION_TTL", str(8 * 3600)))
ADMIN_SECRET = (os.getenv("A7_ADMIN_SECRET") or secrets.token_hex(32)).encode("utf-8")
I5_DIRS = [
    PROJECT_ROOT / "jsons_gerados",
    PROJECT_ROOT.parent / "i5" / "jsons_gerados",
    PROJECT_ROOT.parent / "ods-i5-audio-transcription" / "jsons_gerados",
]


def _get_admin_password() -> str:
    return os.getenv("A7_ADMIN_PASSWORD", "admin123")


def _create_admin_token() -> str:
    exp = str(int(time.time()) + ADMIN_SESSION_TTL)
    sig = hmac.new(ADMIN_SECRET, exp.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _verify_admin_token(token: Optional[str]) -> bool:
    if not token or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        if int(exp_str) < int(time.time()):
            return False
    except ValueError:
        return False
    expected = hmac.new(ADMIN_SECRET, exp_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _is_admin_authenticated(request: Request) -> bool:
    return _verify_admin_token(request.cookies.get(ADMIN_COOKIE_NAME))


def _safe_admin_next(next_path: Optional[str]) -> str:
    if next_path in ("/admin/gestor", "/admin/metricas"):
        return next_path
    return "/admin/gestor"


class ConnectionManager:
    def __init__(self) -> None:
        self._connections: Dict[WebSocket, Optional[str]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = RLock()

    async def connect(self, websocket: WebSocket, origem: Optional[str] = None) -> None:
        await websocket.accept()
        loop = asyncio.get_running_loop()
        with self._lock:
            self._loop = loop
            self._connections[websocket] = origem

    def disconnect(self, websocket: WebSocket) -> None:
        with self._lock:
            self._connections.pop(websocket, None)

    async def _send(self, websocket: WebSocket, payload: Dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except Exception:
            self.disconnect(websocket)

    def publish(self, payload: Dict[str, Any]) -> None:
        """Publica no loop do servidor com latência mínima e sem bloquear a jornada."""
        origem = payload.get("origem", "default")
        estado = payload.get("estado", "ACTIVE")
        msg = payload.get("mensagem", "")
        texto_usuario = payload.get("texto_usuario", "")
        carrinho = payload.get("carrinho", {})
        total = carrinho.get("total", 0.0) if isinstance(carrinho, dict) else 0.0

        # Log destacado para o operador saber exatamente qual URL abrir
        print("\n" + "=" * 60)
        print(f"[A7 - EVENTO RECEBIDO] Comanda Atualizada: {origem.upper()}")
        print(f"Abra no navegador : http://localhost:8000/?origem={origem}")
        if texto_usuario:
            print(f"🗣️  Fala do Cliente   : \"{texto_usuario}\"")
        print(f"Status / Resposta : [{estado}] {msg}")
        print(f"Subtotal Carrinho : R$ {total:.2f}")
        print("=" * 60 + "\n")

        with self._lock:
            targets = list(self._connections.items())
            loop = self._loop
        if loop is None:
            return

        for websocket, origem_ws in targets:
            if origem_ws and origem_ws != origem:
                continue
            loop.call_soon_threadsafe(asyncio.create_task, self._send(websocket, payload))


def _normalize_origem(value: str) -> str:
    origem = value.strip()
    if not origem:
        raise HTTPException(status_code=400, detail="Origem da sessão é obrigatória.")
    return origem


def create_app(
    session_manager: Optional[SessionManager] = None,
    sales_store: Optional[SalesMetricsStore] = None,
) -> FastAPI:
    catalogo = CatalogoRepository(str(PROJECT_ROOT / "data" / "cardapio_mock.json"))
    manager = session_manager or SessionManager(catalogo_repo=catalogo)
    sales_data_path = Path(os.getenv("A7_SALES_DATA_PATH", PROJECT_ROOT / "data" / "vendas_metricas.json"))
    sales_seed_path = PROJECT_ROOT / "data" / "vendas_metricas.json"
    local_sales_store = sales_store or SalesMetricsStore(
        sales_data_path,
        seed_path=sales_seed_path if sales_data_path.resolve() != sales_seed_path.resolve() else None,
    )
    config_yaml_path = PROJECT_ROOT / "config" / "slm_config.yaml"
    classifier = SLMIntentClassifier(config_path=str(config_yaml_path), catalogo_repo=catalogo)
    subscriber = AudioEventSubscriber(classifier)
    connections = ConnectionManager()

    def publish_session_update(payload: Dict[str, Any]) -> None:
        if payload.get("estado") == SessionState.CONFIRMADO.name and payload.get("order_id"):
            cart = payload.get("carrinho") or {}
            local_sales_store.record_order(
                order_id=str(payload.get("order_id") or ""),
                origin=str(payload.get("origem") or ""),
                items=cart.get("itens", []),
                total=float(cart.get("total", 0) or 0),
            )
        connections.publish(payload)

    manager.subscribe(publish_session_update)

    def process_event(event_payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = event_payload.get("payload", event_payload)
        texto = (
            payload.get("transcribed_text")
            or payload.get("normalized_text")
            or payload.get("texto_transcrito")
            or payload.get("texto")
        )
        if not isinstance(texto, str) or not texto.strip():
            raise HTTPException(
                status_code=400,
                detail="O campo transcribed_text (ou texto_transcrito / texto) é obrigatório.",
            )
        nlu_result = subscriber.on_message_received(event_payload)
        return manager.handle_nlu_result(nlu_result)

    # O manager já faz manager.subscribe(connections.publish), então não precisamos
    # republicar manualmente em on_kafka_event para não disparar duas vezes
    def on_kafka_event(dados: Dict[str, Any]) -> None:
        """Callback acionado pelo consumidor Kafka em background (log/telemetria)."""
        pass

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Monitora diretórios de saída do I5 para ingerir novos arquivos JSON automaticamente
        seen_files: Set[Path] = set()
        for d in I5_DIRS:
            if d.exists():
                for f in d.glob("*.json"):
                    seen_files.add(f.resolve())

        stop_event = asyncio.Event()

        async def _watch_i5_dirs():
            while not stop_event.is_set():
                for d in I5_DIRS:
                    if not d.exists():
                        continue
                    for f in sorted(d.glob("*.json")):
                        resolved = f.resolve()
                        if resolved in seen_files:
                            continue
                        seen_files.add(resolved)
                        try:
                            with open(resolved, "r", encoding="utf-8") as fp:
                                data = json.load(fp)
                            process_event(data)
                        except Exception:
                            pass
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass

        async def _watch_item_timers():
            while not stop_event.is_set():
                try:
                    manager.processar_itens_expirados()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

        watcher_task = asyncio.create_task(_watch_i5_dirs())
        timer_task = asyncio.create_task(_watch_item_timers())

        # Inicia consumidor Kafka I5 em background caso habilitado via env ou config YAML
        kafka_consumer = None
        kafka_cfg = classifier.config.get("kafka", {}) if isinstance(classifier.config, dict) else {}
        kafka_enabled = (
            os.getenv("KAFKA_ENABLED", "").lower() in ("1", "true", "yes")
            or bool(kafka_cfg.get("habilitado", False))
        )
        if kafka_enabled:
            try:
                from src.modulo_nlu.kafka_consumer import TranscriptKafkaConsumer

                kafka_consumer = TranscriptKafkaConsumer.from_config(
                    subscriber=subscriber,
                    session_manager=manager,
                    config_path=config_yaml_path,
                )
                kafka_consumer.start_background(on_event=on_kafka_event)
            except Exception as exc:
                print(f"[Aviso A7 - FastAPI] Não foi possível iniciar consumidor Kafka em background: {exc}")

        try:
            yield
        finally:
            stop_event.set()
            watcher_task.cancel()
            timer_task.cancel()
            if kafka_consumer is not None:
                kafka_consumer.close()

    app = FastAPI(title="ODS A7 - Terminal de Operação (UI/UX B6 - Lexie)", version="1.0.0", lifespan=lifespan)
    app.state.session_manager = manager
    app.state.catalogo = catalogo
    app.state.subscriber = subscriber
    app.state.connections = connections
    app.state.sales_metrics_store = local_sales_store

    @app.middleware("http")
    async def protect_admin_routes(request: Request, call_next):
        path = request.url.path
        if path.startswith("/admin/") and not _is_admin_authenticated(request):
            if path.startswith("/admin/assets/"):
                return Response(status_code=401)
            return RedirectResponse(url=f"/admin?next={quote(path)}", status_code=302)
        if path.startswith("/api/admin/") and path not in ("/api/admin/login", "/api/admin/logout"):
            if not _is_admin_authenticated(request):
                return JSONResponse({"detail": "Autenticação administrativa necessária."}, status_code=401)
        return await call_next(request)

    if WEB_PUBLIC_DIR.exists():
        app.mount("/web", StaticFiles(directory=str(WEB_PUBLIC_DIR), html=True), name="web")

    @app.get("/", include_in_schema=False)
    def index_ui():
        index_file = WEB_PUBLIC_DIR / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file))
        return HTMLResponse("<h1>Interface B6 não encontrada em /web/public/index.html</h1>", status_code=404)

    @app.get("/admin", include_in_schema=False)
    def admin_login_page(request: Request, next: Optional[str] = Query(default=None)):
        if _is_admin_authenticated(request):
            return RedirectResponse(url=_safe_admin_next(next), status_code=302)
        login_file = WEB_ADMIN_DIR / "login.html"
        if login_file.exists():
            return FileResponse(str(login_file))
        return HTMLResponse("<h1>Tela de login não encontrada em /web/admin/login.html</h1>", status_code=404)

    @app.get("/admin/gestor", include_in_schema=False)
    def painel_gestor():
        gestor_file = WEB_ADMIN_DIR / "gestor.html"
        if gestor_file.exists():
            return FileResponse(str(gestor_file))
        return HTMLResponse("<h1>Painel do Gestor não encontrado em /web/admin/gestor.html</h1>", status_code=404)

    @app.get("/admin/metricas", include_in_schema=False)
    def painel_metricas():
        admin_file = WEB_ADMIN_DIR / "admin.html"
        if admin_file.exists():
            return FileResponse(str(admin_file))
        return HTMLResponse("<h1>Painel administrativo não encontrado em /web/admin/admin.html</h1>", status_code=404)

    @app.get("/admin/assets/{filename}", include_in_schema=False)
    def admin_asset(filename: str):
        asset = (WEB_ADMIN_DIR / filename).resolve()
        if asset.parent != WEB_ADMIN_DIR.resolve() or asset.suffix not in (".css", ".js") or not asset.is_file():
            raise HTTPException(status_code=404, detail="Asset não encontrado.")
        return FileResponse(str(asset))

    @app.post("/api/admin/login")
    def admin_login(body: Dict[str, Any], response: Response) -> Dict[str, Any]:
        password = str(body.get("password") or "")
        if not hmac.compare_digest(password, _get_admin_password()):
            raise HTTPException(status_code=401, detail="Senha inválida.")
        response.set_cookie(
            key=ADMIN_COOKIE_NAME,
            value=_create_admin_token(),
            httponly=True,
            samesite="lax",
            max_age=ADMIN_SESSION_TTL,
            path="/",
        )
        return {"ok": True, "redirect": _safe_admin_next(body.get("next"))}

    @app.post("/api/admin/logout")
    def admin_logout(response: Response) -> Dict[str, Any]:
        response.delete_cookie(key=ADMIN_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/admin/sessoes")
    def listar_sessoes_admin() -> Dict[str, Any]:
        return {"sessoes": manager.listar_sessoes_restaurante()}

    @app.post("/api/admin/sessoes/{origem}/itens/{item_id}/aprovar-cancelamento")
    def aprovar_cancelamento_admin(origem: str, item_id: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        payload = manager.aprovar_cancelamento_item(origem, item_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="Sessão ou item não encontrado.")
        return payload

    @app.post("/api/admin/sessoes/{origem}/itens/{item_id}/recusar-cancelamento")
    def recusar_cancelamento_admin(origem: str, item_id: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        payload = manager.recusar_cancelamento_item(origem, item_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="Sessão ou item não encontrado.")
        return payload

    @app.get("/api/admin/dashboard")
    def dashboard_administrativo() -> Dict[str, Any]:
        agora = time.time()
        sessoes = manager.listar_sessoes_restaurante(agora)
        mesas: List[Dict[str, Any]] = []
        locais = {
            "active": 0,
            "pending": 0,
            "confirmed": 0,
            "completed": 0,
        }
        valor_carrinhos = 0.0
        carrinhos_com_itens = 0

        for sessao in sessoes:
            estado = str(sessao.get("estado", "ACTIVE")).upper()
            carrinho = sessao.get("carrinho") or {}
            idade = max(0, int(agora - float(sessao.get("created_at") or agora)))
            itens = carrinho.get("itens", []) or []
            total_carrinho = float(carrinho.get("total", 0) or 0)
            valor_carrinhos += total_carrinho
            if itens:
                carrinhos_com_itens += 1
            if estado == "PENDING":
                locais["pending"] += 1
                tipo_mesa = "Pendente"
            elif estado == "CONFIRMANDO" or estado == "CONFIRMADO":
                locais["confirmed"] += 1
                tipo_mesa = "Confirmado"
            elif estado == "COMPLETED":
                locais["completed"] += 1
                tipo_mesa = "Entregue"
            else:
                locais["active"] += 1
                tipo_mesa = "Em produção"

            mesas.append({
                "origem": sessao.get("origem"),
                "estado": estado,
                "situacao": tipo_mesa,
                "pending_reason": sessao.get("pending_reason"),
                "itens": carrinho.get("itens", []),
                "total": carrinho.get("total", 0),
                "idade_segundos": idade,
                "ultima_atualizacao": sessao.get("last_updated"),
            })

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "local": {
                "mesas": mesas,
                "summary": {
                    "mesas_ativas": len(mesas),
                    "em_producao": locais["active"] + locais["confirmed"],
                    "pendentes": locais["pending"],
                    "confirmados": locais["confirmed"],
                    "entregues": locais["completed"],
                    "valor_carrinhos": round(valor_carrinhos, 2),
                    "ticket_medio_carrinhos": (
                        round(valor_carrinhos / carrinhos_com_itens, 2)
                        if carrinhos_com_itens
                        else 0.0
                    ),
                    "carrinhos_com_itens": carrinhos_com_itens,
                },
            },
            "sales": local_sales_store.snapshot(),
        }

    @app.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "modelo_ativo": classifier.perfil_ativo,
            "modelo_nome": classifier.model_name,
            "provedor": classifier.provedor,
            "driver_status": classifier.model_driver or "offline",
        }

    @app.get("/cardapio")
    @app.get("/api/cardapio")
    def consultar_cardapio() -> Dict[str, Any]:
        produtos = [
            {
                "id": produto.id,
                "nome": produto.nome,
                "preco": produto.preco,
                "variacoes": produto.variacoes,
                "disponibilidade": produto.disponibilidade,
            }
            for produto in catalogo.produtos
        ]
        return {"produtos": produtos}

    @app.get("/menu")
    def consultar_menu() -> Dict[str, Any]:
        return consultar_cardapio()

    @app.get("/intencoes")
    @app.get("/api/intencoes")
    def consultar_intencoes() -> Dict[str, Any]:
        caminho_intencoes = PROJECT_ROOT / "data" / "intencoes_catalogo.json"
        if caminho_intencoes.exists():
            with open(caminho_intencoes, "r", encoding="utf-8") as f:
                return {"intencoes": json.load(f)}
        return {"intencoes": []}

    @app.get("/sessoes")
    def listar_sessoes() -> Dict[str, Any]:
        return {"sessoes": manager.listar_sessoes_ativas()}

    @app.get("/sessoes/{origem}")
    def consultar_sessao(origem: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        manager.processar_itens_expirados()
        session = manager.obter_sessao(origem)
        if session is None:
            raise HTTPException(status_code=404, detail="Sessão não encontrada.")
        return session.to_dict()

    @app.get("/carrinho/{origem}")
    @app.get("/api/carrinho/{origem}")
    @app.get("/sessoes/{origem}/carrinho")
    def consultar_carrinho(origem: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        manager.processar_itens_expirados()
        session = manager.obter_sessao(origem)
        if session is None:
            raise HTTPException(status_code=404, detail="Sessão não encontrada.")
        return session.cart.to_dict()

    @app.post("/eventos/nlu")
    @app.post("/eventos/voz")
    def receber_evento(event_payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(event_payload, dict):
            raise HTTPException(status_code=400, detail="Evento inválido.")
        return process_event(event_payload)

    def reset_session(origem: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        session = manager.get_or_create_session(origem)
        session.cart.clear()
        session.state = SessionState.ACTIVE
        session.pending_reason = None
        session.order_id = None
        import time
        session.last_updated = time.time()
        payload = session.to_dict()
        payload["mensagem"] = "Carrinho resetado com sucesso."
        connections.publish(payload)
        return payload

    @app.post("/sessoes/{origem}/reset")
    @app.post("/reset/{origem}")
    @app.post("/api/reset/{origem}")
    def resetar_sessao(origem: str) -> Dict[str, Any]:
        return reset_session(origem)

    @app.post("/sessoes/{origem}/cancelar")
    @app.post("/cancelar/{origem}")
    @app.post("/api/cancelar/{origem}")
    def cancelar_sessao(origem: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        session = manager.get_or_create_session(origem)
        session.cart.clear()
        session.state = SessionState.ACTIVE
        session.pending_reason = None
        session.order_id = None
        session.last_updated = time.time()
        session.last_message = "Sessão cancelada; carrinho esvaziado."
        payload = session.to_dict()
        payload["mensagem"] = "Sessão cancelada; carrinho esvaziado."
        connections.publish(payload)
        return payload

    @app.post("/sessoes/{origem}/confirmar")
    @app.post("/confirmar/{origem}")
    @app.post("/api/confirmar/{origem}")
    def confirmar_sessao(origem: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        session = manager.get_or_create_session(origem)
        if not session.cart.itens:
            raise HTTPException(status_code=400, detail="Não é possível confirmar um pedido com carrinho vazio.")
        session.cart.confirm_all_pending()
        session.state = SessionState.CONFIRMED
        if session.order_id is None:
            session.order_id = str(uuid.uuid4())
        session.pending_reason = None
        session.last_updated = time.time()
        msg = f"Pedido confirmado com sucesso! Total: R$ {session.cart.total:.2f}."
        session.last_message = msg
        payload = session.to_dict()
        payload["mensagem"] = msg
        publish_session_update(payload)
        return payload

    @app.post("/sessoes/{origem}/editar")
    @app.put("/sessoes/{origem}/itens")
    @app.post("/api/editar/{origem}")
    def editar_sessao(origem: str, body: Dict[str, Any]) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        session = manager.get_or_create_session(origem)
        acao = str(body.get("acao", "atualizar")).lower()
        produto_id = body.get("produto_id")
        quantidade = int(body.get("quantidade", 1))
        variacoes = body.get("variacoes", [])
        if isinstance(variacoes, str):
            variacoes = [v.strip() for v in variacoes.split(",") if v.strip()]

        produto = next((p for p in catalogo.produtos if p.id == produto_id), None)
        if not produto:
            raise HTTPException(status_code=404, detail="Produto não encontrado no catálogo.")

        if acao == "remover" or quantidade <= 0:
            session.cart.remove_item(produto.id, quantidade=abs(quantidade) if quantidade > 0 else None)
            msg = f"Item '{produto.nome}' removido/atualizado."
        elif acao == "definir":
            session.cart.remove_item(produto.id, quantidade=None)
            session.cart.add_item(
                CartItem(
                    produto_id=produto.id,
                    nome=produto.nome,
                    quantidade=quantidade,
                    preco_unitario=produto.preco,
                    variacoes=list(variacoes),
                )
            )
            msg = f"Item '{produto.nome}' ajustado para {quantidade}x."
        else:
            session.cart.add_item(
                CartItem(
                    produto_id=produto.id,
                    nome=produto.nome,
                    quantidade=quantidade,
                    preco_unitario=produto.preco,
                    variacoes=list(variacoes),
                )
            )
            msg = f"Item '{produto.nome}' ({quantidade}x) adicionado."

        session._reset_pending()
        session.last_updated = time.time()
        session.last_message = msg
        payload = session.to_dict()
        payload["mensagem"] = msg
        connections.publish(payload)
        return payload

    @app.get("/api/i5/arquivos")
    def listar_arquivos_i5() -> Dict[str, Any]:
        arquivos: List[Dict[str, Any]] = []
        for d in I5_DIRS:
            if not d.exists():
                continue
            for f in sorted(d.glob("*.json")):
                try:
                    with open(f, "r", encoding="utf-8") as fp:
                        conteudo = json.load(fp)
                    pl = conteudo.get("payload", conteudo)
                    origem_arq = conteudo.get("source_id") or pl.get("origem", "default")
                    texto_arq = (
                        pl.get("transcribed_text")
                        or pl.get("normalized_text")
                        or pl.get("texto_transcrito")
                        or pl.get("texto", "")
                    )
                    conf_arq = pl.get("confidence", pl.get("confianca_geral", pl.get("confianca", 0.0)))
                    arquivos.append({
                        "nome": f.name,
                        "caminho": str(f.resolve()),
                        "pasta": d.name,
                        "origem": origem_arq,
                        "source_id": origem_arq,
                        "texto_transcrito": texto_arq,
                        "transcribed_text": texto_arq,
                        "confianca_geral": conf_arq,
                        "confidence": conf_arq,
                    })
                except Exception:
                    continue
        return {"arquivos": arquivos}

    @app.post("/api/i5/reproduzir")
    def reproduzir_arquivo_i5(body: Dict[str, Any]) -> Dict[str, Any]:
        nome_ou_caminho = body.get("arquivo") or body.get("nome")
        origem_override = body.get("origem")
        if not nome_ou_caminho:
            raise HTTPException(status_code=400, detail="Informe o campo 'arquivo'.")

        alvo: Optional[Path] = None
        cand = Path(str(nome_ou_caminho))
        if cand.exists() and cand.is_file():
            alvo = cand
        else:
            for d in I5_DIRS:
                if d.exists() and (d / str(nome_ou_caminho)).exists():
                    alvo = d / str(nome_ou_caminho)
                    break

        if alvo is None:
            raise HTTPException(status_code=404, detail=f"Arquivo I5 '{nome_ou_caminho}' não encontrado.")

        with open(alvo, "r", encoding="utf-8") as fp:
            evento = json.load(fp)

        if origem_override:
            evento["source_id"] = origem_override
            if "payload" in evento and isinstance(evento["payload"], dict):
                evento["payload"]["origem"] = origem_override
            else:
                evento["origem"] = origem_override

        return process_event(evento)

    @app.delete("/sessoes/{origem}")
    def encerrar_sessao(origem: str) -> Dict[str, Any]:
        origem = _normalize_origem(origem)
        if not manager.encerrar_sessao(origem):
            raise HTTPException(status_code=404, detail="Sessão não encontrada.")
        payload = {"origem": origem, "mensagem": "Sessão encerrada.", "estado": "COMPLETED"}
        connections.publish(payload)
        return payload

    @app.websocket("/ws/sessao")
    async def websocket_sessao(websocket: WebSocket, origem: Optional[str] = Query(default=None)) -> None:
        await connections.connect(websocket, origem)
        try:
            await websocket.send_json({"tipo": "conectado", "origem": origem})
            while True:
                text = await websocket.receive_text()
                try:
                    event_payload = json.loads(text)
                except json.JSONDecodeError:
                    await websocket.send_json({"tipo": "erro", "mensagem": "JSON inválido.", "status": 400})
                    continue
                try:
                    process_event(event_payload)
                except Exception as exc:
                    await websocket.send_json({"tipo": "erro", "mensagem": str(exc), "status": 400})
        except WebSocketDisconnect:
            connections.disconnect(websocket)

    return app


app = create_app()
