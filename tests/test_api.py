import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from src.modulo_backend.api import create_app
from src.modulo_backend.sales_store import SalesMetricsStore


def make_client(tmp_path: Path):
    return TestClient(create_app(sales_store=SalesMetricsStore(tmp_path / "vendas.json")))


def login_admin(client: TestClient) -> None:
    assert client.post("/api/admin/login", json={"password": "admin123"}).status_code == 200


def test_health_menu_cart_and_session_routes(tmp_path):
    client = make_client(tmp_path)

    assert client.get("/health").json().get("status") == "ok"
    assert client.get("/health").status_code == 200

    menu = client.get("/cardapio")
    assert menu.status_code == 200
    assert len(menu.json()["produtos"]) == 18

    assert client.get("/carrinho/mesa_teste").status_code == 404

    event = {
        "payload": {
            "origem": "mesa_teste",
            "texto_transcrito": "quero duas x-saladas",
            "confianca_geral": 0.95,
        }
    }
    result = client.post("/eventos/nlu", json=event)
    assert result.status_code == 200
    assert result.json()["carrinho"]["total"] == 45.8

    session = client.get("/sessoes/mesa_teste")
    assert session.status_code == 200
    assert session.json()["estado"] == "ACTIVE"

    reset = client.post("/sessoes/mesa_teste/reset")
    assert reset.status_code == 200
    assert reset.json()["carrinho"]["total"] == 0.0


def test_cancel_delete_and_invalid_event(tmp_path):
    client = make_client(tmp_path)

    event = {
        "payload": {
            "origem": "cancelar_teste",
            "texto_transcrito": "me vê uma coca cola",
            "confianca_geral": 0.95,
        }
    }
    assert client.post("/eventos/voz", json=event).status_code == 200
    assert client.post("/sessoes/cancelar_teste/cancelar").status_code == 200
    assert client.delete("/sessoes/cancelar_teste").status_code == 200
    assert client.get("/sessoes/cancelar_teste").status_code == 404

    invalid = client.post("/eventos/nlu", json={"payload": {"origem": "mesa_teste"}})
    assert invalid.status_code == 400


def test_websocket_broadcast_and_latency(tmp_path):
    client = make_client(tmp_path)

    with client.websocket_connect("/ws/sessao?origem=mesa_ws") as websocket:
        welcome = websocket.receive_json()
        assert welcome["tipo"] == "conectado"

        started = time.perf_counter()
        websocket.send_json({
            "payload": {
                "origem": "mesa_ws",
                "texto_transcrito": "quero uma coca cola lata",
                "confianca_geral": 0.95,
            }
        })

        update = websocket.receive_json()
        elapsed_ms = (time.perf_counter() - started) * 1000

        assert update["origem"] == "mesa_ws"
        assert update["estado"] == "ACTIVE"
        assert update["carrinho"]["total"] == 6.5
        assert elapsed_ms < 200, f"Broadcast levou {elapsed_ms:.2f} ms"


def test_frontend_ui_and_lexie_voice_flow(tmp_path):
    client = make_client(tmp_path)

    # Verifica servimento da interface B6
    ui_resp = client.get("/")
    assert ui_resp.status_code == 200
    assert "lexie" in ui_resp.text

    with client.websocket_connect("/ws/sessao") as websocket:
        welcome = websocket.receive_json()
        assert welcome["tipo"] == "conectado"

        # 1. Abertura de pedido por voz ("Fazer pedido")
        websocket.send_json({
            "payload": {
                "origem": "mesa_05",
                "texto_transcrito": "Fazer pedido",
                "confianca_geral": 0.98,
            }
        })
        abertura = websocket.receive_json()
        assert abertura["origem"] == "mesa_05"
        assert abertura["estado"] == "ACTIVE"
        assert abertura["intencao"] == "INICIAR_PEDIDO"

        # 2. Pedido múltiplo da inspiração ("Gostaria de dois X-Bacon e um suco de laranja.")
        websocket.send_json({
            "payload": {
                "origem": "mesa_05",
                "texto_transcrito": "Gostaria de dois X-Bacon e um suco de laranja.",
                "confianca_geral": 0.96,
            }
        })
        pedido = websocket.receive_json()
        assert pedido["estado"] == "ACTIVE"
        assert len(pedido["carrinho"]["itens"]) == 2
        assert pedido["carrinho"]["total"] == 61.0  # 2 * 26.50 + 8.00

        # 3. Alerta PENDING por dúvida explícita do I5 (confiança < 0.5)
        websocket.send_json({
            "payload": {
                "origem": "mesa_05",
                "texto_transcrito": "ruído baixo",
                "confianca_geral": 0.30,
            }
        })
        alerta = websocket.receive_json()
        assert alerta["estado"] == "PENDING"
        assert alerta["pending_reason"] is not None
        assert len(alerta["carrinho"]["itens"]) == 2  # Carrinho preservado

        # 4. Confirmação via endpoint REST mapeado
        conf_resp = client.post("/sessoes/mesa_05/confirmar")
        assert conf_resp.status_code == 200
        assert conf_resp.json()["estado"] == "CONFIRMADO"
        login_admin(client)
        sales = client.get("/api/admin/dashboard").json()["sales"]
        assert sales["summary"]["total_orders"] > 0


def test_confirmed_order_is_persisted_once_in_local_sales_file(tmp_path):
    client = make_client(tmp_path)
    login_admin(client)
    before = client.get("/api/admin/dashboard").json()["sales"]["summary"]

    event = {
        "payload": {
            "origem": "mesa_venda",
            "texto_transcrito": "quero duas x-saladas",
            "confianca_geral": 0.95,
        }
    }
    assert client.post("/eventos/nlu", json=event).status_code == 200
    first_confirmation = client.post("/sessoes/mesa_venda/confirmar")
    assert first_confirmation.status_code == 200
    first_order_id = first_confirmation.json()["order_id"]

    second_confirmation = client.post("/sessoes/mesa_venda/confirmar")
    assert second_confirmation.status_code == 200
    assert second_confirmation.json()["order_id"] == first_order_id

    dashboard = client.get("/api/admin/dashboard").json()["sales"]
    assert dashboard["summary"]["total_orders"] == before["total_orders"] + 1
    assert round(dashboard["summary"]["total_revenue"] - before["total_revenue"], 2) == 45.8

    stored = (tmp_path / "vendas.json").read_text(encoding="utf-8")
    assert stored.count(first_order_id) == 1


def test_voice_confirmed_order_is_recorded_from_session_event(tmp_path):
    client = make_client(tmp_path)

    with client.websocket_connect("/ws/sessao?origem=mesa_voz") as websocket:
        assert websocket.receive_json()["tipo"] == "conectado"
        websocket.send_json({
            "payload": {
                "origem": "mesa_voz",
                "texto_transcrito": "quero duas x-saladas",
                "confianca_geral": 0.95,
            }
        })
        assert websocket.receive_json()["estado"] == "ACTIVE"

        websocket.send_json({
            "payload": {
                "origem": "mesa_voz",
                "texto_transcrito": "confirmo o pedido",
                "confianca_geral": 0.95,
            }
        })
        confirmation = websocket.receive_json()
        assert confirmation["estado"] == "CONFIRMADO"
        assert confirmation["order_id"]

    login_admin(client)
    sales = client.get("/api/admin/dashboard").json()["sales"]
    assert sales["summary"]["total_orders"] == 1


def test_admin_auth_and_protected_routes(tmp_path):
    client = make_client(tmp_path)

    # Rotas redundantes removidas
    assert client.get("/gestor", follow_redirects=False).status_code == 404
    assert client.get("/metricas", follow_redirects=False).status_code == 404

    # Arquivos administrativos isolados fora do mount público /web
    for path in ("/web/gestor.html", "/web/admin.html", "/web/admin/gestor.html", "/web/sidebar.js"):
        assert client.get(path, follow_redirects=False).status_code == 404

    # Terminal público e seus assets continuam acessíveis sem login
    assert client.get("/web/styles.css").status_code == 200
    assert client.get("/web/app.js").status_code == 200

    # Sem login: /admin exibe tela de login e rotas protegidas bloqueiam/redirecionam
    login_page = client.get("/admin", follow_redirects=False)
    assert login_page.status_code == 200
    assert "Área do Administrador" in login_page.text

    for path in ("/admin/gestor", "/admin/metricas"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"].startswith("/admin")

    assert client.get("/admin/assets/admin.js").status_code == 401
    assert client.get("/admin/assets/sidebar.css").status_code == 401
    assert client.get("/api/admin/dashboard").status_code == 401

    # Senha errada -> 401
    assert client.post("/api/admin/login", json={"password": "errada"}).status_code == 401

    # Senha correta ("admin123") -> define cookie e libera acesso
    ok = client.post("/api/admin/login", json={"password": "admin123", "next": "/admin/metricas"})
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "redirect": "/admin/metricas"}
    assert "a7_admin_session" in ok.cookies

    assert client.get("/admin", follow_redirects=False).status_code == 302
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin/gestor"
    assert client.get("/admin/gestor", follow_redirects=False).status_code == 200
    assert client.get("/admin/metricas", follow_redirects=False).status_code == 200
    assert client.get("/admin/assets/admin.js").status_code == 200
    assert client.get("/admin/assets/sidebar.css").status_code == 200
    assert client.get("/admin/assets/gestor.html").status_code == 404
    assert client.get("/api/admin/dashboard").status_code == 200

    # Logout bloqueia novamente
    assert client.post("/api/admin/logout").status_code == 200
    assert client.get("/admin/gestor", follow_redirects=False).status_code == 302
    assert client.get("/admin/assets/admin.js").status_code == 401
    assert client.get("/api/admin/dashboard").status_code == 401


def test_item_timer_restaurant_visibility_and_admin_cancel_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("A7_ITEM_CONFIRM_SECONDS", "0.15")

    with TestClient(create_app(sales_store=SalesMetricsStore(tmp_path / "vendas.json"))) as client:
        assert client.get("/api/admin/sessoes").status_code == 401

        add_resp = client.post(
            "/eventos/voz",
            json={
                "payload": {
                    "origem": "mesa_timer_api",
                    "texto_transcrito": "quero dois x-bacons",
                    "confianca_geral": 0.96,
                }
            },
        )
        assert add_resp.status_code == 200
        item = add_resp.json()["carrinho"]["itens"][0]
        item_id = item["item_id"]
        assert item["status"] == "AGUARDANDO"

        login_admin(client)
        assert client.get("/api/admin/sessoes").json()["sessoes"] == []

        time.sleep(0.25)
        sessoes_rest = client.get("/api/admin/sessoes").json()["sessoes"]
        assert len(sessoes_rest) == 1
        assert sessoes_rest[0]["carrinho"]["itens"][0]["status"] == "ENVIADO"

        rem_resp = client.post(
            "/eventos/voz",
            json={
                "payload": {
                    "origem": "mesa_timer_api",
                    "texto_transcrito": "tira um x-bacon",
                    "confianca_geral": 0.96,
                }
            },
        )
        assert rem_resp.status_code == 200
        it_after = rem_resp.json()["carrinho"]["itens"][0]
        assert it_after["status"] == "CANCELAMENTO_SOLICITADO"
        assert it_after["quantidade"] == 2
        assert it_after["cancel_requested_qty"] == 1

        rec_resp = client.post(f"/api/admin/sessoes/mesa_timer_api/itens/{item_id}/recusar-cancelamento")
        assert rec_resp.status_code == 200
        assert rec_resp.json()["carrinho"]["itens"][0]["status"] == "ENVIADO"

        client.post(
            "/eventos/voz",
            json={
                "payload": {
                    "origem": "mesa_timer_api",
                    "texto_transcrito": "tira um x-bacon",
                    "confianca_geral": 0.96,
                }
            },
        )
        apr_resp = client.post(f"/api/admin/sessoes/mesa_timer_api/itens/{item_id}/aprovar-cancelamento")
        assert apr_resp.status_code == 200
        assert apr_resp.json()["carrinho"]["itens"][0]["quantidade"] == 1
        assert apr_resp.json()["carrinho"]["itens"][0]["status"] == "ENVIADO"

        client.post("/api/admin/logout")
        assert client.post(f"/api/admin/sessoes/mesa_timer_api/itens/{item_id}/aprovar-cancelamento").status_code == 401
