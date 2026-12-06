# src/modulo_nlu/slm_classifier.py
"""Classificador de intenções baseado em SLM (Small Language Model).

Esta classe implementa a integração com um SLM local (ex.: Ollama com llama3.2 / Qwen)
e gerencia o fallback algorítmico baseado em similaridade dinâmica (RapidFuzz/Levenshtein).

Configurações centralizadas no arquivo YAML: `config/slm_config.yaml`.
"""

import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, Any, List, Optional

try:
    import yaml
except ImportError:
    yaml = None

# Garante a raiz do projeto no sys.path para permitir execução direta do script
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.modulo_catalogo.repository import CatalogoRepository
from src.modulo_nlu.slot_extractor import SlotExtractor


class SLMIntentClassifier:
    """
    Classificador de intenções via SLM orientado a catálogo e configurações em YAML.
    """

    def __init__(
        self,
        config_path: str = "config/slm_config.yaml",
        intencoes_json_path: Optional[str] = None,
        catalogo_repo: Optional[CatalogoRepository] = None,
        model_name_or_path: Optional[str] = None,
        perfil: Optional[str] = None,
    ):
        self.config_path = config_path
        self.config = self._carregar_config(config_path)

        # Resolução dos caminhos de catálogo e intenções
        caminhos_cfg = self.config.get("caminhos", {})
        caminho_intencoes_cfg = intencoes_json_path or caminhos_cfg.get("intencoes_json", "data/intencoes_catalogo.json")
        self.intencoes_path = str(self._resolver_caminho(caminho_intencoes_cfg))

        caminho_catalogo_cfg = caminhos_cfg.get("catalogo_json", "data/cardapio_mock.json")
        caminho_catalogo_resolvido = str(self._resolver_caminho(caminho_catalogo_cfg))

        if catalogo_repo is not None:
            self.catalogo_repo = catalogo_repo
        else:
            self.catalogo_repo = CatalogoRepository(json_path=caminho_catalogo_resolvido)

        # Resolução do perfil ativo do modelo
        perfis_dict = self.config.get("perfis", {})
        perfil_chave = perfil or os.getenv("SLM_PROFILE") or self.config.get("modelo_ativo")
        if perfil_chave and isinstance(perfis_dict, dict) and perfil_chave in perfis_dict:
            modelo_cfg = perfis_dict[perfil_chave]
            self.perfil_ativo = perfil_chave
        else:
            modelo_cfg = self.config.get("modelo", {})
            self.perfil_ativo = perfil_chave or "default"

        self.provedor = str(modelo_cfg.get("provedor", "ollama")).lower()
        self.model_name = model_name_or_path or os.getenv("SLM_MODEL_NAME") or modelo_cfg.get("nome", "llama3.2:1b")
        self.endpoint_url = os.getenv(
            "OLLAMA_ENDPOINT_URL",
            modelo_cfg.get("endpoint_url", "http://127.0.0.1:11434"),
        ).rstrip("/")
        self.temperatura = float(modelo_cfg.get("temperatura", 0.0))
        self.max_tokens = int(modelo_cfg.get("max_tokens", 150))
        self.timeout_segundos = float(modelo_cfg.get("timeout_segundos", 8.0))
        self.structured_outputs = bool(modelo_cfg.get("structured_outputs", True))

        self.slot_extractor = SlotExtractor(catalogo_repo=self.catalogo_repo)
        
        # Carrega o catálogo de intenções do disco
        self.intencoes: List[Dict[str, Any]] = self._carregar_intencoes()
        
        # Inicializa conexão com o provedor (ex: Ollama)
        self.model_driver: Optional[str] = None
        self._inicializar_driver_slm()

    def _resolver_caminho(self, caminho: str) -> Path:
        """Resolve caminhos relativos ao diretório atual ou à raiz do projeto."""
        p = Path(caminho)
        if p.exists():
            return p
        alt = ROOT_DIR / caminho
        if alt.exists():
            return alt
        return p

    def _carregar_config(self, config_path: str) -> Dict[str, Any]:
        """Carrega o arquivo YAML de configuração com fallback seguro."""
        resolved = self._resolver_caminho(config_path)
        if resolved.exists() and yaml is not None:
            try:
                with open(resolved, "r", encoding="utf-8") as f:
                    dados = yaml.safe_load(f)
                    if isinstance(dados, dict):
                        return dados
            except Exception as e:
                print(f"[Aviso] Falha ao ler YAML '{resolved}': {e}. Usando configuração padrão.")

        return {
            "modelo_ativo": "llama3.2_ollama",
            "perfis": {
                "llama3.2_ollama": {
                    "nome": "llama3.2:1b",
                    "provedor": "ollama",
                    "endpoint_url": "http://127.0.0.1:11434",
                    "temperatura": 0.0,
                    "max_tokens": 150,
                    "timeout_segundos": 8.0,
                    "structured_outputs": True,
                },
                "bonsai2_27b": {
                    "nome": "Ternary-Bonsai-2-27B",
                    "provedor": "llama_server",
                    "endpoint_url": "http://127.0.0.1:8080",
                    "temperatura": 0.0,
                    "max_tokens": 150,
                    "timeout_segundos": 15.0,
                    "structured_outputs": True,
                },
            },
            "modelo": {
                "nome": "llama3.2:1b",
                "provedor": "ollama",
                "endpoint_url": "http://127.0.0.1:11434",
                "temperatura": 0.0,
                "max_tokens": 150,
                "timeout_segundos": 8.0,
                "structured_outputs": True
            },
            "caminhos": {
                "catalogo_json": "data/cardapio_mock.json",
                "intencoes_json": "data/intencoes_catalogo.json"
            },
            "prompt": {
                "instrucao_sistema": (
                    "Você é o motor de NLU inteligente de uma lanchonete/restaurante de varejo.\n"
                    "Sua missão é entender a fala do cliente, classificar a intenção e extrair APENAS produtos que REALMENTE constam no CARDÁPIO OFICIAL fornecido.\n"
                    "Desconsidere conversas paralelas e hesitações.\n"
                    "Tolere transcrições imperfeitas ou variações fonéticas.\n"
                    "Se o cliente pedir produtos que NÃO constam no cardápio, liste-os em 'itens_invalidos'."
                ),
                "regras": [
                    "Responda ESTRITAMENTE em formato JSON puro, sem explicações e sem markdown.",
                    "A chave 'intencao' deve ser uma das opções permitidas ou 'DESCONHECIDO'.",
                    "A chave 'itens' deve conter APENAS itens reconhecidos no cardápio oficial: [{\"produto_id\": <int>, \"nome\": \"<nome_oficial>\", \"quantidade\": <int>}].",
                    "A chave 'itens_invalidos' deve listar nomes de produtos pedidos que NÃO existem no cardápio oficial: [\"<nome_pedido>\"].",
                    "Se a intenção não envolver itens (ex: CONFIRMAR_PEDIDO, CANCELAR_PEDIDO, CONSULTAR_CARDAPIO, DESCONHECIDO), retorne 'itens': [] e 'itens_invalidos': []."
                ],
                "exemplos_few_shot": []
            },
            "fallback": {
                "habilitado": True,
                "fuzzy_cutoff": 0.6,
                "confianca_padrao": 0.85
            }
        }

    def _carregar_intencoes(self) -> List[Dict[str, Any]]:
        """Lê o arquivo JSON com a lista de intenções e descrições."""
        path = Path(self.intencoes_path)
        if not path.exists():
            return [
                {"nome": "ADICIONAR_ITEM", "descricao": "Pedir ou adicionar produtos ao carrinho."},
                {"nome": "REMOVER_ITEM", "descricao": "Retirar ou excluir itens do pedido."},
                {"nome": "CONFIRMAR_PEDIDO", "descricao": "Confirmar, fechar a comanda ou pedir a conta."},
                {"nome": "CANCELAR_PEDIDO", "descricao": "Cancelar a compra inteira."},
                {"nome": "CONSULTAR_CARDAPIO", "descricao": "Abrir ou visualizar o cardápio na tela."},
            ]
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _inicializar_driver_slm(self) -> None:
        """
        Verifica se o servidor configurado (Ollama ou llama-server) está ativo.
        """
        import urllib.request
        if self.provedor == "ollama":
            try:
                url = f"{self.endpoint_url}/api/tags"
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    if resp.status == 200:
                        dados = json.loads(resp.read().decode("utf-8"))
                        modelos = [m.get("name") for m in dados.get("models", [])]
                        
                        # 1. Tenta correspondência exata ou parcial do modelo configurado
                        candidato = None
                        for m in modelos:
                            if self.model_name and (self.model_name == m or self.model_name in m):
                                candidato = m
                                break
                        
                        # 2. Se não encontrar o configurado, tenta algum com "llama3.2" ou o primeiro disponível
                        if not candidato:
                            for m in modelos:
                                if "llama3.2" in m:
                                    candidato = m
                                    break
                        if not candidato and modelos:
                            candidato = modelos[0]

                        if candidato:
                            self.model_driver = "ollama"
                            self.model_name = candidato
            except Exception:
                self.model_driver = None
        elif self.provedor in ["llama_server", "openai", "bonsai"]:
            try:
                # Testa se o llama-server está responsivo em /health ou /v1/models
                url = f"{self.endpoint_url}/health"
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=1.5) as resp:
                    if resp.status in [200, 204]:
                        self.model_driver = "llama_server"
            except Exception:
                try:
                    url_models = f"{self.endpoint_url}/v1/models"
                    req_models = urllib.request.Request(url_models, method="GET")
                    with urllib.request.urlopen(req_models, timeout=1.5) as resp_models:
                        if resp_models.status == 200:
                            self.model_driver = "llama_server"
                except Exception:
                    self.model_driver = None

        if self.model_driver is None:
            if self.provedor in ["llama_server", "openai", "bonsai"]:
                print(f"[Aviso NLU] Servidor Bonsai/llama-server ({self.endpoint_url}) está offline. Inicie com 'BONSAI_NGL=20 ./scripts/start_llama_server.sh' em outro terminal.")
            else:
                print(f"[Aviso NLU] Servidor Ollama ({self.endpoint_url}) está offline. Inicie com 'ollama serve' em outro terminal.")

    def _obter_resumo_cardapio(self) -> str:
        """Gera string resumida de ID e Nome dos produtos do cardápio para o prompt."""
        if not self.catalogo_repo or not self.catalogo_repo.produtos:
            return ""
        return "\n".join([f"- ID {p.id}: {p.nome}" for p in self.catalogo_repo.produtos])

    def _obter_system_prompt(self) -> str:
        """Gera o prompt de sistema idêntico ao utilizado no fine-tuning e na configuração."""
        resumo_cardapio = self._obter_resumo_cardapio()
        return (
            "Você é o motor de NLU de uma lanchonete/restaurante de varejo.\n"
            "Classifique a intenção do cliente e extraia os itens do cardápio oficial ESTRITAMENTE em JSON puro.\n\n"
            f"CARDÁPIO OFICIAL:\n{resumo_cardapio}"
        )

    def montar_prompt(self, texto_usuario: str) -> str:
        """
        Gera o prompt para o SLM baseado na configuração declarativa em YAML.
        """
        prompt_cfg = self.config.get("prompt", {})
        instrucao_sistema = prompt_cfg.get("instrucao_sistema", "").strip()

        descricoes_intencoes = "\n".join([
            f"- {item['nome']}: {item['descricao']}"
            for item in self.intencoes
        ])
        resumo_cardapio = self._obter_resumo_cardapio()

        regras_lista = prompt_cfg.get("regras", [])
        regras_formatadas = "\n".join([f"{i+1}. {r}" for i, r in enumerate(regras_lista)])

        exemplos_lista = prompt_cfg.get("exemplos_few_shot", [])
        exemplos_formatados = ""
        if exemplos_lista:
            blocos = []
            for ex in exemplos_lista:
                entrada = ex.get("entrada", "")
                saida = ex.get("saida", "")
                blocos.append(f"Entrada: \"{entrada}\"\nSaída: {saida}")
            exemplos_formatados = "\nEXEMPLOS:\n" + "\n\n".join(blocos) + "\n"

        prompt = f"""{instrucao_sistema}

CARDÁPIO OFICIAL (ID e Nome):
{resumo_cardapio}

INTENÇÕES PERMITIDAS:
{descricoes_intencoes}
- DESCONHECIDO: Caso a fala não se enquadre em nenhuma das opções.

REGRAS:
{regras_formatadas}
{exemplos_formatados}
FALA DO CLIENTE:
"{texto_usuario}"

RESPOSTA JSON:"""
        return prompt

    def _gerar_json_schema(self) -> Dict[str, Any]:
        """
        Constrói dinamicamente o JSON Schema estrito para Grammar-based Decoding (GBNF)
        a partir das intenções cadastradas no catálogo JSON.
        """
        nomes_intencoes = [item["nome"] for item in self.intencoes if "nome" in item]
        if "DESCONHECIDO" not in nomes_intencoes:
            nomes_intencoes.append("DESCONHECIDO")

        return {
            "type": "object",
            "properties": {
                "intencao": {
                    "type": "string",
                    "enum": nomes_intencoes,
                    "description": "Intenção canônica classificada a partir da fala do cliente",
                },
                "confianca": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "Grau de confiança da classificação entre 0.0 e 1.0",
                },
                "itens": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "produto_id": {
                                "type": "integer",
                                "description": "ID numérico oficial do produto no cardápio",
                            },
                            "nome": {
                                "type": "string",
                                "description": "Nome oficial do produto no cardápio",
                            },
                            "quantidade": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 20,
                                "description": "Quantidade inteira solicitada do item",
                            },
                            "variacoes": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Variações do produto solicitadas (ex: lata, zero, grande)",
                            },
                        },
                        "required": ["produto_id", "nome", "quantidade"],
                    },
                },
                "itens_invalidos": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Lista de produtos mencionados que não existem no cardápio oficial",
                },
            },
            "required": ["intencao", "confianca", "itens", "itens_invalidos"],
        }

    def _validar_e_sanitizar_resposta(
        self, parsed: Dict[str, Any], nomes_validos: List[str]
    ) -> Dict[str, Any]:
        """
        Valida e sanitiza o dicionário retornado pelo SLM para garantir conformidade
        estrita de tipos antes de enviar ao gestor de sessão.
        """
        if not isinstance(parsed, dict):
            parsed = {}

        intencao = str(parsed.get("intencao", "")).strip().upper()
        try:
            confianca = float(parsed.get("confianca", 0.95))
            confianca = max(0.0, min(1.0, confianca))
        except (ValueError, TypeError):
            confianca = 0.95

        itens_brutos = parsed.get("itens", [])
        if not isinstance(itens_brutos, list):
            itens_brutos = []

        itens_sanitizados = []
        for it in itens_brutos:
            if not isinstance(it, dict):
                continue
            try:
                prod_id = int(it.get("produto_id", 0))
            except (ValueError, TypeError):
                prod_id = 0
            nome_prod = str(it.get("nome", "")).strip()
            try:
                qtd = int(it.get("quantidade", 1))
                qtd = max(1, min(20, qtd))
            except (ValueError, TypeError):
                qtd = 1

            variacoes_raw = it.get("variacoes", [])
            if isinstance(variacoes_raw, list):
                variacoes = [str(v).strip() for v in variacoes_raw if str(v).strip()]
            else:
                variacoes = []

            if prod_id > 0 or nome_prod:
                item_dict: Dict[str, Any] = {
                    "produto_id": prod_id,
                    "nome": nome_prod,
                    "quantidade": qtd,
                }
                if variacoes:
                    item_dict["variacoes"] = variacoes
                itens_sanitizados.append(item_dict)

        invalidos_brutos = parsed.get("itens_invalidos", [])
        if isinstance(invalidos_brutos, list):
            itens_invalidos = [str(inv).strip() for inv in invalidos_brutos if str(inv).strip()]
        else:
            itens_invalidos = []

        # Validação e normalização da intenção contra o enum permitido
        if intencao not in nomes_validos:
            for nv in nomes_validos:
                if intencao and (nv in intencao or intencao in nv):
                    intencao = nv
                    break
            else:
                intencao = "ADICIONAR_ITEM" if itens_sanitizados else "DESCONHECIDO"

        return {
            "intencao": intencao,
            "confianca": confianca,
            "itens": itens_sanitizados,
            "itens_invalidos": itens_invalidos,
        }

    def invocar_slm(self, prompt: str, texto_usuario: str = "") -> Dict[str, Any]:
        """
        Executa a inferência no Llama/Ollama local via API REST com Structured Outputs (JSON Schema).
        Caso o Ollama esteja offline, executa o fallback algorítmico dinâmico (Fuzzy Matching).
        """
        nomes_validos = [item["nome"] for item in self.intencoes] + ["DESCONHECIDO"]

        if self.model_driver is None and os.getenv("OLLAMA_AUTO_RECONNECT", "").lower() in ("1", "true", "yes"):
            self._inicializar_driver_slm()

        if self.model_driver == "ollama":
            import urllib.error
            import urllib.request

            formato_preferido: Any = (
                self._gerar_json_schema() if self.structured_outputs else "json"
            )
            formatos_tentativa = (
                [formato_preferido, "json"]
                if isinstance(formato_preferido, dict)
                else ["json"]
            )

            system_prompt = self._obter_system_prompt()
            user_prompt = (
                f'FALA DO CLIENTE:\n"{texto_usuario}"\n\nRESPOSTA JSON:'
                if texto_usuario
                else prompt
            )

            for formato_atual in formatos_tentativa:
                try:
                    payload_req = {
                        "model": self.model_name,
                        "system": system_prompt,
                        "prompt": user_prompt,
                        "stream": False,
                        "format": formato_atual,
                        "options": {
                            "temperature": self.temperatura,
                            "num_predict": self.max_tokens,
                        },
                    }
                    req = urllib.request.Request(
                        f"{self.endpoint_url}/api/generate",
                        data=json.dumps(payload_req).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=self.timeout_segundos) as resp:
                        if resp.status == 200:
                            res_json = json.loads(resp.read().decode("utf-8"))
                            texto_resposta = res_json.get("response", "").strip()
                            parsed = json.loads(texto_resposta)
                            sanitizado = self._validar_e_sanitizar_resposta(
                                parsed, nomes_validos
                            )
                            modo_fmt = (
                                "JSON Schema Estrito"
                                if isinstance(formato_atual, dict)
                                else "JSON"
                            )
                            sanitizado["justificativa"] = (
                                f"Inferência realizada pelo modelo {self.model_name} via Ollama ({modo_fmt})"
                            )
                            return self._aplicar_salvaguarda_fallback(sanitizado, texto_usuario)
                except urllib.error.HTTPError as http_err:
                    # Se versão legada do Ollama rejeitar objeto de schema com HTTP 400, tenta 'json'
                    if http_err.code == 400 and isinstance(formato_atual, dict):
                        continue
                    break
                except Exception:
                    break

        elif self.model_driver in ["llama_server", "openai", "bonsai"]:
            import urllib.error
            import urllib.request

            schema = self._gerar_json_schema() if self.structured_outputs else None
            # 1. Tenta endpoint nativo /completion do llama.cpp com json_schema
            try:
                payload_req: Dict[str, Any] = {
                    "prompt": prompt,
                    "temperature": self.temperatura,
                    "n_predict": self.max_tokens,
                }
                if schema:
                    payload_req["json_schema"] = schema

                req = urllib.request.Request(
                    f"{self.endpoint_url}/completion",
                    data=json.dumps(payload_req).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=self.timeout_segundos) as resp:
                    if resp.status == 200:
                        res_json = json.loads(resp.read().decode("utf-8"))
                        texto_resposta = res_json.get("content", "").strip()
                        parsed = json.loads(texto_resposta)
                        sanitizado = self._validar_e_sanitizar_resposta(parsed, nomes_validos)
                        modo_fmt = "JSON Schema Estrito" if schema else "Livre"
                        sanitizado["justificativa"] = (
                            f"Inferência realizada pelo modelo {self.model_name} via llama-server ({modo_fmt})"
                        )
                        return self._aplicar_salvaguarda_fallback(sanitizado, texto_usuario)
            except Exception:
                # 2. Tenta fallback para /v1/chat/completions (OpenAI compatível)
                try:
                    payload_chat: Dict[str, Any] = {
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": self.temperatura,
                        "max_tokens": self.max_tokens,
                    }
                    if schema:
                        payload_chat["response_format"] = {
                            "type": "json_object",
                            "schema": schema,
                        }

                    req_chat = urllib.request.Request(
                        f"{self.endpoint_url}/v1/chat/completions",
                        data=json.dumps(payload_chat).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_chat, timeout=self.timeout_segundos) as resp_chat:
                        if resp_chat.status == 200:
                            res_chat = json.loads(resp_chat.read().decode("utf-8"))
                            choices = res_chat.get("choices", [])
                            if choices:
                                texto_resposta = (
                                    choices[0].get("message", {}).get("content", "").strip()
                                )
                                parsed = json.loads(texto_resposta)
                                sanitizado = self._validar_e_sanitizar_resposta(
                                    parsed, nomes_validos
                                )
                                sanitizado["justificativa"] = (
                                    f"Inferência realizada pelo modelo {self.model_name} via llama-server (/v1/chat/completions)"
                                )
                                return self._aplicar_salvaguarda_fallback(sanitizado, texto_usuario)
                except Exception:
                    pass

        return self._classificar_fallback(texto_usuario or prompt)

    def _aplicar_salvaguarda_fallback(
        self, sanitizado: Dict[str, Any], texto_usuario: str
    ) -> Dict[str, Any]:
        """Recupera comandos explícitos caso o SLM retorne DESCONHECIDO ou omita itens na remoção."""
        if not texto_usuario:
            return sanitizado
        if sanitizado["intencao"] == "DESCONHECIDO":
            fb = self._classificar_fallback(texto_usuario)
            if fb["intencao"] != "DESCONHECIDO":
                fb["justificativa"] = f"{sanitizado.get('justificativa', '')} [recuperado via fallback]"
                return fb
        elif (
            sanitizado["intencao"] in ("ADICIONAR_ITEM", "REMOVER_ITEM")
            and not sanitizado["itens"]
            and not sanitizado["itens_invalidos"]
        ):
            itens_fb = self._extrair_itens_fallback(texto_usuario.lower())
            if itens_fb:
                sanitizado["itens"] = itens_fb
        return sanitizado

    def _extrair_itens_fallback(self, fala_lower: str) -> List[Dict[str, Any]]:
        """Extrai produtos do cardápio em segmentos da fala via correspondência exata ou fuzzy."""
        if not self.catalogo_repo:
            return []
        itens_extraidos: List[Dict[str, Any]] = []
        fuzzy_cutoff = float(self.config.get("fallback", {}).get("fuzzy_cutoff", 0.6))
        stop_pattern = (
            r"\b(lexie|lex|léx|alex|eu|vou|pedir|quero|queria|me|vê|ve|gostaria|adiciona|adicione|adicionar|"
            r"bota|manda|pede|desejo|tira|tire|tirar|retira|retire|retirar|remove|remova|remover|"
            r"exclui|exclua|excluir|apaga|apague|apagar|deleta|delete|deletar|cancela|cancele|cancelar|"
            r"não|nao|mais|por|favor|de|do|da|dos|das|no|na|o|a|os|as|meu|minha|pedido|carrinho|comanda|"
            r"um|uma|dois|duas|três|tres|quatro|cinco|\d+)\b"
        )
        segmentos = [s.strip() for s in re.split(r"\s+e\s+|[,;]+", fala_lower) if s.strip()]
        for seg in segmentos:
            seg_sem_pont = re.sub(r"[.!?:]+", " ", seg)
            seg_limpo = re.sub(stop_pattern, " ", seg_sem_pont)
            seg_limpo = re.sub(r"\s+", " ", seg_limpo).strip()
            if not seg_limpo:
                continue

            seg_norm = seg_limpo.replace("-", " ")
            produto_encontrado = None
            for produto in self.catalogo_repo.produtos:
                nome_prod = produto.nome.lower()
                if nome_prod in seg_limpo or nome_prod.replace("-", " ") in seg_norm:
                    produto_encontrado = produto
                    break

            if produto_encontrado is None:
                produto_encontrado = self.catalogo_repo.buscar_produto_com_fuzzy(
                    seg_limpo, cutoff=fuzzy_cutoff
                )

            if produto_encontrado and not any(
                it["produto_id"] == produto_encontrado.id for it in itens_extraidos
            ):
                qtd = 1
                match_qtd = re.search(r"\b(um|uma|dois|duas|três|tres|quatro|cinco|\d+)\b", seg)
                if match_qtd:
                    val = match_qtd.group(1)
                    qtd = {
                        "um": 1, "uma": 1, "dois": 2, "duas": 2,
                        "três": 3, "tres": 3, "quatro": 4, "cinco": 5,
                    }.get(val, int(val) if val.isdigit() else 1)
                itens_extraidos.append(
                    {
                        "produto_id": produto_encontrado.id,
                        "nome": produto_encontrado.nome,
                        "quantidade": qtd,
                    }
                )
        return itens_extraidos

    def _classificar_fallback(self, texto: str) -> Dict[str, Any]:
        """Fallback algorítmico dinâmico (regex de intenções + Fuzzy Matching no cardápio)."""
        fala_lower = texto.lower()
        intencao_detectada = None
        gatilhos_rapidos = [
            ("INICIAR_PEDIDO", r"\b(fazer pedido|fazer um pedido|iniciar pedido|novo pedido|começar pedido|abrir pedido)\b"),
            ("REMOVER_ITEM", r"\b(tira|tire|tirar|retira|retire|retirar|remove|remova|remover|exclui|exclua|excluir|apaga|apague|apagar|deleta|delete|deletar|não quero mais|nao quero mais)\b"),
            ("CONFIRMAR_PEDIDO", r"\b(fechar|fecha|feche|confirmar|confirmo|confirme|confirma|finalizar|finalize|só isso|so isso|certo|conta|pagamento|pagar|nota)\b"),
            ("CANCELAR_PEDIDO", r"\b(cancela|cancele|cancelar|desisto|desisti|desiste|zerar|zera|zere|limpa|limpe|limpar)\b"),
            ("CONSULTAR_CARDAPIO", r"\b(cardápio|cardapio|menu)\b"),
        ]
        for intent_cand, pattern in gatilhos_rapidos:
            if re.search(pattern, fala_lower):
                intencao_detectada = intent_cand
                break

        # "cancela o x-salada" (com produto específico e sem falar pedido/tudo) -> REMOVER_ITEM
        itens_extraidos: List[Dict[str, Any]] = []
        if intencao_detectada == "CANCELAR_PEDIDO" and not re.search(r"\b(tudo|pedido|carrinho|comanda)\b", fala_lower):
            itens_cand = self._extrair_itens_fallback(fala_lower)
            if itens_cand:
                intencao_detectada = "REMOVER_ITEM"
                itens_extraidos = itens_cand

        if not intencao_detectada:
            verbos_pedido = r"\b(quero|queria|me vê|me ve|gostaria|adiciona|adicione|adicionar|bota|manda|pede|desejo)\b"
            if re.search(verbos_pedido, fala_lower) or "x-" in fala_lower or "batata" in fala_lower:
                intencao_detectada = "ADICIONAR_ITEM"
            else:
                intencao_detectada = "DESCONHECIDO"

        if not itens_extraidos and intencao_detectada in ("ADICIONAR_ITEM", "REMOVER_ITEM"):
            itens_extraidos = self._extrair_itens_fallback(fala_lower)

        confianca_padrao = float(self.config.get("fallback", {}).get("confianca_padrao", 0.85))
        return {
            "intencao": intencao_detectada,
            "confianca": confianca_padrao,
            "itens": itens_extraidos,
            "itens_invalidos": [],
            "justificativa": "Fallback algorítmico dinâmico (Fuzzy Levenshtein) [Ollama indisponível]",
        }

    def classify(self, text: str) -> Dict[str, Any]:
        """
        Interface NLU:
        Recebe texto -> passa pelo SLM -> extrai itens reconhecidos e inválidos.
        """
        text_clean = text.strip()
        prompt = self.montar_prompt(text_clean)
        resposta_slm = self.invocar_slm(prompt, texto_usuario=text_clean)

        intencao_detectada = resposta_slm.get("intencao", "DESCONHECIDO")
        confianca_slm = resposta_slm.get("confianca", 0.8)
        itens_detectados = resposta_slm.get("itens", [])
        itens_invalidos = resposta_slm.get("itens_invalidos", [])

        # Formato de retrocompatibilidade com 'entidades'
        if itens_detectados:
            primeiro = itens_detectados[0]
            entidades = {
                "produto_id": primeiro.get("produto_id"),
                "produto": primeiro.get("nome"),
                "quantidade": primeiro.get("quantidade", 1),
                "disponivel": True,
                "itens": itens_detectados
            }
        else:
            entidades = self.slot_extractor.extract_slots(text_clean)
            entidades["itens"] = []

        return {
            "intencao": intencao_detectada,
            "confianca_nlu": confianca_slm,
            "texto_bruto": text_clean,
            "itens": itens_detectados,
            "itens_invalidos": itens_invalidos,
            "entidades": entidades,
            "prompt_gerado": prompt,
            "justificativa": resposta_slm.get("justificativa", ""),
            "metodo": f"SLM_{self.model_driver.upper()}" if self.model_driver else "FALLBACK_FUZZY"
        }
