"""
Chat "Criar meu relatório" — conversa com a IA (Claude + skill autolac-relatorios)
que gera o par .rtm + .lab do Autolac.

Funciona em dois modos, decididos em tempo de execução:
  • IA ligada  — ANTHROPIC_API_KEY definida E skill enviada pelo admin. Cada mensagem
    do usuário dispara um turno do Claude em segundo plano (o front consulta o
    status a cada poucos segundos), com a skill carregada num container de
    execução de código. Arquivos que a skill gera em $OUTPUT_DIR viram downloads.
  • IA desligada — o chat fica indisponível: as mensagens são recusadas com aviso
    (não abre pedido para o suporte).

O módulo não importa nada de main.py: main chama build_router(...) passando as
dependências de auth/DB e as funções de storage.
"""
import asyncio
import base64
import io
import json
import logging
import os
import re
import tempfile
import uuid
import zipfile
from typing import Callable, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

log = logging.getLogger("ai_chat")

# ──────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────
ANTHROPIC_API_KEY  = os.environ.get("ANTHROPIC_API_KEY", "").strip()
AI_MODEL           = os.environ.get("AI_MODEL", "claude-opus-5-5")
AI_EFFORT          = os.environ.get("AI_EFFORT", "high")          # low|medium|high|xhigh|max
AI_CODE_EXEC_TOOL  = os.environ.get("AI_CODE_EXEC_TOOL", "code_execution_20250825")
AI_DAILY_MSG_LIMIT = int(os.environ.get("AI_DAILY_MSG_LIMIT", "40"))  # por usuário (admins isentos)
AI_CLIENT_DAILY_MSG_LIMIT = int(os.environ.get("AI_CLIENT_DAILY_MSG_LIMIT", str(AI_DAILY_MSG_LIMIT)))
AI_MAX_CONTINUES   = 8          # limite de pause_turn por mensagem
AI_MAX_FILE_MB     = 20         # por arquivo gerado/anexado
MAX_SKILL_MB       = 30         # limite da API de Skills (descompactado)
MAX_MESSAGE_CHARS  = 20000      # cliente costuma colar resultado de consulta
AI_OFF_MSG = "O assistente de relatórios está indisponível no momento. Tente de novo mais tarde."
MAX_ATTACHMENTS    = 3          # anexos por mensagem do usuário
MAX_PDF_MB         = 10         # PDF anexado (vai para a IA ler)
MAX_IMG_MB         = 5          # limite da API para imagem

SKILL_FOLDER_DEFAULT = "autolac-relatorios"

SYSTEM_PROMPT = """Você é o assistente de criação de relatórios do Portal de Relatórios da WMI, para o sistema Autolac (laboratórios de análises clínicas). Siga a skill autolac-relatorios para entender o pedido, levantar o banco, escrever o SQL e gerar os arquivos.

Quem conversa com você pode ser um cliente (pessoa do laboratório, muitas vezes sem conhecimento técnico) ou um analista da WMI. Escreva em português do Brasil, com frases curtas e linguagem simples.

Regras desta conversa:
- Você não tem acesso ao banco do cliente. Quando precisar de uma informação do banco, mande UMA consulta pronta dentro de um bloco ```sql, diga em uma frase o que ela verifica e peça para a pessoa rodar e colar o resultado aqui no chat.
- Faça no máximo uma rodada de perguntas por vez. Se um ponto for ambíguo, adote o padrão mais seguro, siga e diga a premissa.
- A entrega é sempre o par .rtm + .lab (ou só o .rtm, nos casos em que a skill diz isso). Para que o portal receba os arquivos, copie-os para o diretório $OUTPUT_DIR no mesmo comando que os gera ou confere, e liste o diretório. Exemplo: cp Relatorio.rtm Relatorio.lab "$OUTPUT_DIR/" && ls "$OUTPUT_DIR". Arquivos fora de $OUTPUT_DIR não chegam à pessoa. Sempre que corrigir algo, envie de novo os arquivos completos.
- Não fale de $OUTPUT_DIR, container, scripts internos ou da skill com a pessoa. Diga apenas que os arquivos estão disponíveis para baixar logo abaixo da mensagem.
- Ao entregar, inclua um passo a passo curto de como importar no Autolac, as premissas que você adotou e um pedido para testar e colar aqui qualquer erro que aparecer.
- Se o pedido não for sobre relatórios do Autolac, explique com gentileza que este chat só ajuda com isso.
- Se você não conseguir resolver, diga com clareza o que faltou e peça à pessoa os detalhes ou o resultado de consulta que ajudariam. Não mande a pessoa abrir chamado.
- A pessoa pode anexar o PDF do relatório impresso no Autolac ou um print da tela. Leia o anexo e confira com o que foi pedido: colunas, filtros, totais, quebras e se há linhas faltando ou sobrando. Diga em poucas linhas se está certo. Se algo estiver errado, corrija e envie os arquivos de novo.
- Você não publica nada no repositório de relatórios. Se a pessoa pedir para publicar, diga que, depois de testado no Autolac, a equipe WMI publica pelo botão "Publicar" desta tela, e que ela pode anexar o PDF de exemplo tirado no teste."""

# US$ por milhão de tokens (entrada, saída, escrita no cache de 5 min, leitura do cache).
# Preço oficial da API em 12/2026. Modelo fora da tabela usa o do Opus 5.5.
AI_PRICES = {
    "claude-opus-5-5":   (4.00, 20.00, 5.00, 0.20),
    "claude-opus-5":     (5.00, 25.00, 6.25, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-fable-5-2":  (8.00, 40.00, 10.00, 0.20),
}
USD_BRL = float(os.environ.get("AI_USD_BRL", "5.50"))   # só para exibir em reais


def usage_cost_usd(model: str, usage: dict) -> float:
    """Custo de uma resposta da API a partir do bloco 'usage'.
    O tempo de container da execução de código não entra (a cota gratuita
    mensal da API cobre o uso do portal)."""
    pin, pout, pcw, pcr = AI_PRICES.get(model) or AI_PRICES["claude-opus-5-5"]
    u = usage or {}
    return ((u.get("input_tokens") or 0) * pin + (u.get("output_tokens") or 0) * pout
            + (u.get("cache_creation_input_tokens") or 0) * pcw
            + (u.get("cache_read_input_tokens") or 0) * pcr) / 1_000_000


MIME_BY_EXT = {
    ".rtm": "application/octet-stream", ".lab": "application/octet-stream",
    ".sql": "text/plain", ".txt": "text/plain", ".csv": "text/csv",
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".zip": "application/zip", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ai_skill (
    id           SERIAL PRIMARY KEY,
    filename     TEXT NOT NULL,
    storage_key  TEXT NOT NULL,
    size_bytes   BIGINT,
    skill_name   TEXT,
    anthropic_skill_id   TEXT,
    anthropic_version_id TEXT,
    sync_error   TEXT,
    uploaded_by  TEXT,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ai_conversations (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_email     TEXT NOT NULL,
    title          TEXT NOT NULL,
    -- idle | processing | waiting_support | error
    status         TEXT NOT NULL DEFAULT 'idle',
    help_requested BOOLEAN NOT NULL DEFAULT FALSE,
    container_id   TEXT,
    last_error     TEXT,
    published_report_id UUID,
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    updated_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ai_messages (
    id              SERIAL PRIMARY KEY,
    conversation_id UUID NOT NULL REFERENCES ai_conversations(id) ON DELETE CASCADE,
    -- user | assistant | support | note
    role            TEXT NOT NULL,
    author          TEXT,
    text            TEXT NOT NULL DEFAULT '',
    api_content     JSONB,           -- conteúdo bruto da resposta do Claude (replay)
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ai_files (
    id              SERIAL PRIMARY KEY,
    conversation_id UUID NOT NULL REFERENCES ai_conversations(id) ON DELETE CASCADE,
    message_id      INT REFERENCES ai_messages(id) ON DELETE CASCADE,
    original_name   TEXT NOT NULL,
    storage_key     TEXT NOT NULL,
    mime_type       TEXT,
    size_bytes      BIGINT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Uma linha por chamada à API: tokens e custo, para medir o gasto por cliente.
-- Sem chave estrangeira: o custo continua registrado se a conversa for apagada.
CREATE TABLE IF NOT EXISTS ai_usage (
    id              SERIAL PRIMARY KEY,
    conversation_id UUID,
    message_id      INT,
    user_email      TEXT NOT NULL,
    company         TEXT,
    model           TEXT,
    input_tokens    INT NOT NULL DEFAULT 0,
    output_tokens   INT NOT NULL DEFAULT 0,
    cache_write_tokens INT NOT NULL DEFAULT 0,
    cache_read_tokens  INT NOT NULL DEFAULT 0,
    cost_usd        NUMERIC(12,6) NOT NULL DEFAULT 0,
    raw_usage       JSONB,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_time ON ai_usage(created_at);
CREATE INDEX IF NOT EXISTS idx_ai_usage_conv ON ai_usage(conversation_id);

CREATE INDEX IF NOT EXISTS idx_ai_conv_user    ON ai_conversations(user_email, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_msg_conv     ON ai_messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_ai_files_conv   ON ai_files(conversation_id);
"""


# ──────────────────────────────────────────
# HELPERS PUROS
# ──────────────────────────────────────────
def key_configured() -> bool:
    return bool(ANTHROPIC_API_KEY)


def _safe_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._")
    return (base or "arquivo")[:120]


def _display_name(name: str) -> str:
    return re.sub(r"[\r\n\x00-\x1f\x7f/\\]", "", (name or "")).strip()[:200] or "arquivo"


_DFM_PIECE = re.compile(r"'((?:[^']|'')*)'|#(\d+)")


def _dfm_string(expr: str) -> str:
    """Decodifica uma string de .rtm/.dfm: 'Laudos N'#227'o' -> 'Laudos Não'."""
    out = []
    for lit, code in _DFM_PIECE.findall(expr):
        out.append(chr(int(code)) if code else lit.replace("''", "'"))
    return "".join(out)


def rtm_title(data: bytes) -> Optional[str]:
    """Título do relatório: o primeiro texto do cabeçalho do .rtm que pareça um
    título (não é rótulo 'Período:', nem só o nome do sistema)."""
    try:
        text = data.decode("cp1252", errors="replace")
    except Exception:
        return None
    lines = text.splitlines()
    in_header = False
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if re.match(r"object \w+: Tpp(Title|Header)Band", line):
            in_header = True
        elif re.match(r"object \w+: Tpp\w*Band", line):
            if in_header:
                break
        elif in_header and re.match(r"(Caption|Text) =", line):
            expr = line.split("=", 1)[1].strip()
            # Valor em várias linhas: Caption =\n 'parte 1' +\n 'parte 2'
            while (not expr or expr.endswith("+")) and i + 1 < len(lines):
                i += 1
                expr = expr.rstrip("+ ") + " " + lines[i].strip()
            value = re.sub(r"\s+", " ", _dfm_string(expr)).strip()
            if (len(value) >= 6 and not value.endswith(":")
                    and value.lower() not in ("autolac", "wmi", "wmi solutions", "report")
                    and re.search(r"[A-Za-zÀ-ú]{3}", value)):
                return value[:120]
        i += 1
    return None


_KW_GRAMMAR = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "em", "no", "na", "nos", "nas",
    "para", "por", "com", "sem", "ou", "um", "uma", "que", "não", "nao", "ao", "à",
}
_KW_STOP = _KW_GRAMMAR | {
    "relatório", "relatorio", "report", "autolac", "wmi", "data", "total", "geral", "página",
    "pagina", "até", "ate", "período", "periodo", "mostrar", "local", "locais", "qtde", "qtd",
    "quantidade", "valor", "sim", "todos", "todas", "filtros", "filtro", "emissão", "emissao",
    "pend", "lib", "obs", "nº",
}


def _rtm_captions(data: bytes) -> list:
    """Todos os textos fixos (Caption) do .rtm, já decodificados."""
    lines = data.decode("cp1252", errors="replace").splitlines()
    out, i = [], 0
    while i < len(lines):
        line = lines[i].strip()
        if re.match(r"Caption =", line):
            expr = line.split("=", 1)[1].strip()
            while (not expr or expr.endswith("+")) and i + 1 < len(lines):
                i += 1
                expr = expr.rstrip("+ ") + " " + lines[i].strip()
            out.append(re.sub(r"\s+", " ", _dfm_string(expr)).strip())
        i += 1
    return out


def rtm_keywords(data: bytes, title: Optional[str] = None, limit: int = 10) -> list:
    """Palavras-chave para a busca: palavras do título e rótulos das colunas do .rtm."""
    seen, out = set(), []

    def add(term: str):
        term = re.sub(r"[.:;,()\[\]]+", " ", term or "")
        term = re.sub(r"\s+", " ", term).strip().lower()
        if (len(term) < 4 or term in _KW_STOP or term in seen or re.search(r"\d", term)
                or not re.search(r"[a-zà-ú]{3}", term)):
            return
        seen.add(term)
        out.append(term)

    for word in re.findall(r"[A-Za-zÀ-ú]+", title or ""):
        add(word)
    for cap in _rtm_captions(data):
        if cap == title or len(cap) > 30 or "=" in cap:
            continue
        words = re.findall(r"[A-Za-zÀ-ú]+", cap)
        main = [w for w in words if w.lower() not in _KW_STOP]
        if not main:
            continue
        generic = any(w.lower() in _KW_STOP and w.lower() not in _KW_GRAMMAR for w in words)
        if len(words) <= 4 and len(main) <= 3 and not generic:
            add(" ".join(words))          # "Exames não enviados" entra inteiro
        else:
            for w in main[:3]:            # "Total de atendimentos" -> "atendimentos"
                add(w)
    return out[:limit]


def _short_title(text: str, limit: int = 80) -> str:
    """Título da conversa a partir da 1ª mensagem, cortado numa palavra inteira."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return (cut or t[:limit]) + "…"


def _mime(name: str) -> str:
    return MIME_BY_EXT.get(os.path.splitext(name)[1].lower(), "application/octet-stream")


def _iso(dt):
    return dt.isoformat() if dt else None


def parse_skill_zip(data: bytes):
    """Valida o .skill (zip) e devolve (lista de (caminho, bytes), nome_da_skill).
    Garante uma pasta raiz única contendo SKILL.md, como a API de Skills exige."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(400, "Arquivo inválido: o .skill precisa ser um zip")

    entries, total = [], 0
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if info.is_dir() or "__MACOSX" in name or name.split("/")[-1].startswith("."):
            continue
        if ".." in name.split("/") or name.startswith("/"):
            raise HTTPException(400, "O .skill contém caminhos inválidos")
        total += info.file_size
        if total > MAX_SKILL_MB * 1024 * 1024:
            raise HTTPException(413, f"A skill passa do limite de {MAX_SKILL_MB} MB")
        entries.append((name, zf.read(info)))

    skill_md = [n for n, _ in entries if n.split("/")[-1] == "SKILL.md"]
    if not skill_md:
        raise HTTPException(400, "O .skill não tem o arquivo SKILL.md")
    top = min(skill_md, key=lambda n: n.count("/"))
    prefix = top[: -len("SKILL.md")]            # "" ou "pasta/"
    if prefix.count("/") > 1:
        raise HTTPException(400, "SKILL.md precisa estar na raiz ou numa única pasta")

    content = dict(entries)[top].decode("utf-8", errors="replace")
    m = re.search(r"^name:\s*[\"']?([A-Za-z0-9-]+)", content, re.M)
    skill_name = m.group(1) if m else SKILL_FOLDER_DEFAULT

    folder = prefix.rstrip("/") or skill_name
    files = []
    for name, blob in entries:
        if prefix and not name.startswith(prefix):
            continue
        rel = name[len(prefix):]
        files.append((f"{folder}/{rel}", blob))
    return files, skill_name


def attachment_block(mime: str, data: bytes):
    """Bloco da API para um anexo do usuário (PDF ou imagem); None se o tipo não for lido."""
    b64 = base64.standard_b64encode(data).decode("ascii")
    if mime == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": mime, "data": b64}}
    if mime in ("image/png", "image/jpeg"):
        return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}
    return None


def build_api_messages(rows, attachments: Optional[dict] = None) -> list:
    """Monta o histórico para a API a partir das mensagens salvas (append-only).
    Respostas do Claude voltam exatamente como vieram (api_content); mensagens do
    suporte entram como fala do usuário, marcadas.
    attachments: {message_id: [(nome, mime, bytes)]} com os anexos do usuário."""
    attachments = attachments or {}
    msgs = []
    for r in rows:
        role = r["role"]
        if role == "user":
            blocks = []
            for _name, mime, data in attachments.get(r["id"], []):
                b = attachment_block(mime, data)
                if b:
                    blocks.append(b)
            if blocks:
                blocks.append({"type": "text", "text": r["text"]})
                msgs.append({"role": "user", "content": blocks})
            else:
                msgs.append({"role": "user", "content": r["text"]})
        elif role == "support":
            msgs.append({"role": "user",
                         "content": f"[Mensagem da equipe de suporte WMI]\n{r['text']}"})
        elif role == "assistant" and r["api_content"]:
            content = r["api_content"]
            if isinstance(content, str):
                content = json.loads(content)
            msgs.append({"role": "assistant", "content": content})
    # A API exige que a conversa comece pelo usuário.
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    return msgs


def extract_text(content: list) -> str:
    parts = [b.get("text", "") for b in content if b.get("type") == "text"]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def extract_file_ids(content: list) -> list:
    """file_id dos arquivos que a execução de código deixou em $OUTPUT_DIR."""
    ids = []
    for item in content:
        if item.get("type") != "bash_code_execution_tool_result":
            continue
        inner = item.get("content") or {}
        if inner.get("type") != "bash_code_execution_result":
            continue
        for f in inner.get("content") or []:
            if f.get("file_id"):
                ids.append(f["file_id"])
    return ids


# ──────────────────────────────────────────
# CHAMADAS SÍNCRONAS À API (rodam em threadpool)
# ──────────────────────────────────────────
def _client():
    import anthropic
    return anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, max_retries=3, timeout=900.0)


def _sync_skill_to_anthropic(files: list, skill_id: Optional[str]):
    """Cria a skill na API (ou uma nova versão completa). Devolve (skill_id, version_id)."""
    client = _client()
    payload = [(path, blob, _mime(path) if not path.endswith(".md") else "text/markdown")
               for path, blob in files]
    if skill_id:
        ver = client.skills.versions.create(skill_id=skill_id, files=payload)
        version_id = getattr(ver, "version", None) or getattr(ver, "id", None)
        return skill_id, str(version_id) if version_id else None
    skill = client.skills.create(files=payload)
    return skill.id, getattr(skill, "latest_version_id", None)


def _stream_message(params: dict) -> dict:
    client = _client()
    with client.messages.stream(**params) as stream:
        msg = stream.get_final_message()
    return json.loads(msg.to_json())


def _call_claude(params: dict) -> dict:
    """Uma chamada, com nova tentativa sem o container se ele tiver expirado
    (containers duram 30 dias; um expirado devolve erro em vez de restaurar)."""
    import anthropic
    try:
        return _stream_message(params)
    except anthropic.BadRequestError as e:
        if params.get("container", {}).get("id") and "container" in str(e).lower():
            log.info("container expirado; repetindo sem container")
            params = dict(params)
            params["container"] = {k: v for k, v in params["container"].items() if k != "id"}
            return _stream_message(params)
        raise


def _download_file(file_id: str):
    """Baixa um arquivo gerado na execução. Devolve (nome, bytes)."""
    client = _client()
    meta = client.files.retrieve_metadata(file_id=file_id)
    content = client.files.download(file_id=file_id)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "f")
        content.write_to_file(path)
        with open(path, "rb") as fh:
            data = fh.read()
    return meta.filename, data


# ──────────────────────────────────────────
# ROUTER
# ──────────────────────────────────────────
def build_router(*, get_pool: Callable, current_user: Callable, put_object: Callable,
                 get_object: Callable, delete_object: Callable,
                 content_disposition: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/ai")
    running: set = set()   # referências das tasks em segundo plano

    # ── auth ──────────────────────────────
    async def require_user(user: dict = Depends(current_user)) -> dict:
        if user.get("anonymous"):
            raise HTTPException(401, "Faça login para usar o chat")
        return user

    async def require_admin(user: dict = Depends(current_user)) -> dict:
        if not user.get("is_admin"):
            raise HTTPException(403, "Requer login de administrador")
        return user

    def _conv_uuid(value: str) -> uuid.UUID:
        try:
            return uuid.UUID(value)
        except (ValueError, TypeError):
            raise HTTPException(400, "ID inválido")

    async def _load_conv(conn, conv_id: uuid.UUID, user: dict):
        row = await conn.fetchrow("SELECT * FROM ai_conversations WHERE id=$1", conv_id)
        if not row:
            raise HTTPException(404, "Conversa não encontrada")
        if row["user_email"] != user["email"] and not user.get("is_admin"):
            raise HTTPException(404, "Conversa não encontrada")
        return row

    async def _current_skill(conn):
        return await conn.fetchrow("SELECT * FROM ai_skill ORDER BY id DESC LIMIT 1")

    async def _ai_enabled(conn) -> bool:
        if not key_configured():
            return False
        skill = await _current_skill(conn)
        return skill is not None

    async def _serialize(conn, conv) -> dict:
        msgs = await conn.fetch(
            "SELECT id, role, author, text, created_at FROM ai_messages "
            "WHERE conversation_id=$1 ORDER BY id", conv["id"])
        files = await conn.fetch(
            "SELECT id, message_id, original_name, size_bytes, created_at FROM ai_files "
            "WHERE conversation_id=$1 ORDER BY id", conv["id"])
        by_msg = {}
        for f in files:
            by_msg.setdefault(f["message_id"], []).append({
                "id": f["id"], "name": f["original_name"], "size_bytes": f["size_bytes"],
                "download_url": f"/api/ai/files/{f['id']}",
            })
        out_msgs = []
        for m in msgs:
            item_files = by_msg.get(m["id"], [])
            if m["role"] == "assistant" and not m["text"] and not item_files:
                continue   # passo intermediário do Claude sem texto para mostrar
            out_msgs.append({
                "id": m["id"], "role": m["role"], "author": m["author"],
                "text": m["text"], "created_at": _iso(m["created_at"]), "files": item_files,
            })
        return {
            "id": str(conv["id"]), "title": conv["title"], "status": conv["status"],
            "help_requested": conv["help_requested"], "user_email": conv["user_email"],
            "last_error": conv["last_error"],
            "published_report_id": str(conv["published_report_id"]) if conv["published_report_id"] else None,
            "created_at": _iso(conv["created_at"]), "updated_at": _iso(conv["updated_at"]),
            "messages": out_msgs,
        }

    async def _store_file(conn, conv_id, message_id, name: str, data: bytes):
        name = _display_name(name)
        key = f"ai/{conv_id}/{uuid.uuid4().hex[:12]}-{_safe_name(name)}"
        await run_in_threadpool(put_object, data, key, _mime(name))
        await conn.execute(
            """INSERT INTO ai_files (conversation_id, message_id, original_name, storage_key, mime_type, size_bytes)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            conv_id, message_id, name, key, _mime(name), len(data))

    async def _check_daily_limit(conn, user: dict):
        if user.get("is_admin"):
            return
        used = await conn.fetchval(
            """SELECT COUNT(*) FROM ai_messages m JOIN ai_conversations c ON c.id = m.conversation_id
               WHERE c.user_email=$1 AND m.role='user' AND m.created_at > NOW() - INTERVAL '24 hours'""",
            user["email"])
        limit = AI_CLIENT_DAILY_MSG_LIMIT if user.get("is_client") else AI_DAILY_MSG_LIMIT
        if used >= limit:
            raise HTTPException(429, f"Você chegou ao limite de {limit} mensagens em 24 horas. "
                                     "Tente de novo mais tarde.")

    # ── processamento em segundo plano ─────
    async def _ensure_skill_synced(conn):
        """Garante que a skill atual está na API. Devolve o skill_id."""
        skill = await _current_skill(conn)
        if skill is None:
            raise RuntimeError("Nenhuma skill enviada")
        if skill["anthropic_skill_id"]:
            return skill["anthropic_skill_id"]
        data = await run_in_threadpool(get_object, skill["storage_key"])
        files, _ = parse_skill_zip(data)
        prev = await conn.fetchval(
            "SELECT anthropic_skill_id FROM ai_skill WHERE anthropic_skill_id IS NOT NULL ORDER BY id DESC LIMIT 1")
        try:
            skill_id, version_id = await run_in_threadpool(_sync_skill_to_anthropic, files, prev)
        except Exception as e:
            await conn.execute("UPDATE ai_skill SET sync_error=$1 WHERE id=$2", str(e)[:500], skill["id"])
            raise
        await conn.execute(
            "UPDATE ai_skill SET anthropic_skill_id=$1, anthropic_version_id=$2, sync_error=NULL WHERE id=$3",
            skill_id, version_id, skill["id"])
        return skill_id

    async def _run_turn(conv_id: uuid.UUID):
        pool = get_pool()
        try:
            async with pool.acquire() as conn:
                skill_id = await _ensure_skill_synced(conn)
                conv = await conn.fetchrow("SELECT * FROM ai_conversations WHERE id=$1", conv_id)
                rows = await conn.fetch(
                    "SELECT id, role, text, api_content FROM ai_messages WHERE conversation_id=$1 ORDER BY id",
                    conv_id)
                att_rows = await conn.fetch(
                    """SELECT f.message_id, f.original_name, f.mime_type, f.storage_key
                       FROM ai_files f JOIN ai_messages m ON m.id = f.message_id
                       WHERE f.conversation_id=$1 AND m.role='user' ORDER BY f.id""", conv_id)
            attachments = {}
            for a in att_rows:
                data = await run_in_threadpool(get_object, a["storage_key"])
                attachments.setdefault(a["message_id"], []).append((a["original_name"], a["mime_type"], data))
            messages = build_api_messages(rows, attachments)
            container_id = conv["container_id"]

            for _ in range(AI_MAX_CONTINUES):
                container = {"skills": [{"type": "custom", "skill_id": skill_id, "version": "latest"}]}
                if container_id:
                    container["id"] = container_id
                params = {
                    "model": AI_MODEL,
                    "max_tokens": 64000,
                    "system": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                    "output_config": {"effort": AI_EFFORT},
                    "container": container,
                    "tools": [{"type": AI_CODE_EXEC_TOOL, "name": "code_execution"}],
                    "messages": messages,
                }
                msg = await run_in_threadpool(_call_claude, params)
                content = msg.get("content") or []
                container_id = (msg.get("container") or {}).get("id") or container_id

                async with pool.acquire() as conn:
                    message_id = await conn.fetchval(
                        """INSERT INTO ai_messages (conversation_id, role, text, api_content)
                           VALUES ($1, 'assistant', $2, $3::jsonb) RETURNING id""",
                        conv_id, extract_text(content), json.dumps(content))
                    usage = msg.get("usage") or {}
                    owner = conv["user_email"]
                    await conn.execute(
                        """INSERT INTO ai_usage (conversation_id, message_id, user_email, company, model,
                               input_tokens, output_tokens, cache_write_tokens, cache_read_tokens,
                               cost_usd, raw_usage)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb)""",
                        conv_id, message_id, owner, owner.rsplit("@", 1)[-1], msg.get("model") or AI_MODEL,
                        usage.get("input_tokens") or 0, usage.get("output_tokens") or 0,
                        usage.get("cache_creation_input_tokens") or 0, usage.get("cache_read_input_tokens") or 0,
                        round(usage_cost_usd(msg.get("model") or AI_MODEL, usage), 6), json.dumps(usage))
                    # Se a IA gerar o mesmo arquivo mais de uma vez no turno,
                    # fica só a versão mais recente de cada nome.
                    latest = {}
                    for fid in extract_file_ids(content):
                        try:
                            name, data = await run_in_threadpool(_download_file, fid)
                        except Exception:
                            log.exception("falha ao baixar arquivo %s", fid)
                            continue
                        latest.pop(name, None)
                        latest[name] = data
                    for name, data in latest.items():
                        if len(data) <= AI_MAX_FILE_MB * 1024 * 1024:
                            await _store_file(conn, conv_id, message_id, name, data)
                    # Com um .rtm novo, a conversa passa a ter o título do relatório.
                    new_title = next((rtm_title(d) for n, d in reversed(list(latest.items()))
                                      if n.lower().endswith(".rtm")), None)
                    if new_title:
                        await conn.execute("UPDATE ai_conversations SET title=$1 WHERE id=$2",
                                           new_title, conv_id)
                    await conn.execute(
                        "UPDATE ai_conversations SET container_id=$1, updated_at=NOW() WHERE id=$2",
                        container_id, conv_id)

                messages.append({"role": "assistant", "content": content})
                stop = msg.get("stop_reason")
                if stop == "pause_turn":
                    continue
                note = None
                if stop == "refusal":
                    note = ("A IA não conseguiu seguir com este pedido. "
                            "Tente descrever o relatório de outro jeito.")
                elif stop == "max_tokens":
                    note = "A resposta ficou longa demais e foi cortada. Peça para a IA continuar."
                async with pool.acquire() as conn:
                    if note:
                        await conn.execute(
                            "INSERT INTO ai_messages (conversation_id, role, text) VALUES ($1, 'note', $2)",
                            conv_id, note)
                    await conn.execute(
                        "UPDATE ai_conversations SET status='idle', last_error=NULL, updated_at=NOW() WHERE id=$1",
                        conv_id)
                return

            async with pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO ai_messages (conversation_id, role, text) VALUES ($1, 'note', $2)",
                    conv_id, "A IA levou mais etapas do que o esperado e parou. Envie \"continue\" para seguir.")
                await conn.execute(
                    "UPDATE ai_conversations SET status='idle', updated_at=NOW() WHERE id=$1", conv_id)
        except Exception as e:
            log.exception("falha no turno da IA (conversa %s)", conv_id)
            async with pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO ai_messages (conversation_id, role, text) VALUES ($1, 'note', $2)",
                    conv_id, "Não foi possível falar com a IA agora. Tente enviar de novo em instantes.")
                await conn.execute(
                    "UPDATE ai_conversations SET status='error', last_error=$1, updated_at=NOW() WHERE id=$2",
                    f"{type(e).__name__}: {str(e)[:400]}", conv_id)

    def _spawn(conv_id: uuid.UUID):
        task = asyncio.create_task(_run_turn(conv_id))
        running.add(task)
        task.add_done_callback(running.discard)

    async def _accept_user_message(conn, conv_id: uuid.UUID, user: dict, text: str, files=()):
        """Grava a mensagem (e os anexos) e dispara o turno da IA."""
        if not await _ai_enabled(conn):
            raise HTTPException(503, AI_OFF_MSG)
        status = "processing"
        async with conn.transaction():
            message_id = await conn.fetchval(
                "INSERT INTO ai_messages (conversation_id, role, author, text) VALUES ($1, 'user', $2, $3) RETURNING id",
                conv_id, user["email"], text)
            for name, data in files:
                await _store_file(conn, conv_id, message_id, name, data)
            await conn.execute(
                "UPDATE ai_conversations SET status=$1, last_error=NULL, updated_at=NOW() WHERE id=$2",
                status, conv_id)
        _spawn(conv_id)

    async def _read_message(request: Request):
        """Aceita JSON {message} ou multipart (message + files). Devolve (texto, [(nome, bytes)])."""
        ctype = request.headers.get("content-type", "")
        if not ctype.startswith("multipart/form-data"):
            try:
                body = await request.json()
            except Exception:
                raise HTTPException(400, "Requisição inválida")
            return _clean_text((body or {}).get("message", "")), []
        form = await request.form()
        uploads = [u for u in form.getlist("files") if getattr(u, "filename", None)]
        if len(uploads) > MAX_ATTACHMENTS:
            raise HTTPException(400, f"Envie no máximo {MAX_ATTACHMENTS} arquivos por mensagem")
        files = []
        for up in uploads:
            name = _display_name(up.filename)
            ext = os.path.splitext(name)[1].lower()
            if ext not in (".pdf", ".png", ".jpg", ".jpeg"):
                raise HTTPException(400, f"'{name}': anexe um PDF ou uma imagem (PNG ou JPG)")
            limit = MAX_PDF_MB if ext == ".pdf" else MAX_IMG_MB
            data = await up.read(limit * 1024 * 1024 + 1)
            if len(data) > limit * 1024 * 1024:
                raise HTTPException(413, f"'{name}' passa de {limit} MB")
            if ext == ".pdf":
                magic_ok = data.startswith(b"%PDF")
            elif ext == ".png":
                magic_ok = data.startswith(b"\x89PNG")
            else:
                magic_ok = data.startswith(b"\xff\xd8")
            if not magic_ok:
                raise HTTPException(400, f"'{name}' não parece ser um arquivo {ext} válido")
            files.append((name, data))
        text = str(form.get("message") or "").replace("\x00", "").strip()
        if not text and files:
            text = "Segue em anexo o relatório impresso no Autolac."
        return _clean_text(text), files

    def _clean_text(text: str) -> str:
        text = (text or "").replace("\x00", "").strip()
        if not text:
            raise HTTPException(400, "Escreva uma mensagem")
        if len(text) > MAX_MESSAGE_CHARS:
            raise HTTPException(413, f"Mensagem muito longa (máximo de {MAX_MESSAGE_CHARS} caracteres)")
        return text

    # ── rotas ──────────────────────────────
    @router.get("/status")
    async def status(user: dict = Depends(current_user)):
        async with get_pool().acquire() as conn:
            skill = await _current_skill(conn)
            used = 0
            if not user.get("anonymous"):
                used = await conn.fetchval(
                    """SELECT COUNT(*) FROM ai_messages m JOIN ai_conversations c ON c.id = m.conversation_id
                       WHERE c.user_email=$1 AND m.role='user' AND m.created_at > NOW() - INTERVAL '24 hours'""",
                    user["email"])
        out = {
            "ai_enabled": key_configured() and skill is not None,
            "logged_in": not user.get("anonymous"),
            "daily_limit": None if user.get("is_admin") else (
                AI_CLIENT_DAILY_MSG_LIMIT if user.get("is_client") else AI_DAILY_MSG_LIMIT),
            "used_today": used,
        }
        if user.get("is_admin"):
            out["key_configured"] = key_configured()
            out["model"] = AI_MODEL
            out["skill"] = None if skill is None else {
                "filename": skill["filename"], "name": skill["skill_name"],
                "uploaded_by": skill["uploaded_by"], "uploaded_at": _iso(skill["created_at"]),
                "synced": bool(skill["anthropic_skill_id"]), "sync_error": skill["sync_error"],
            }
        return out

    @router.get("/conversations")
    async def list_conversations(scope: str = "mine", user: dict = Depends(require_user)):
        async with get_pool().acquire() as conn:
            if scope == "all" and user.get("is_admin"):
                rows = await conn.fetch(
                    "SELECT * FROM ai_conversations ORDER BY help_requested DESC, updated_at DESC LIMIT 200")
            else:
                rows = await conn.fetch(
                    "SELECT * FROM ai_conversations WHERE user_email=$1 ORDER BY updated_at DESC LIMIT 100",
                    user["email"])
        return [{
            "id": str(r["id"]), "title": r["title"], "status": r["status"],
            "help_requested": r["help_requested"], "user_email": r["user_email"],
            "updated_at": _iso(r["updated_at"]),
        } for r in rows]

    @router.post("/conversations")
    async def create_conversation(request: Request, user: dict = Depends(require_user)):
        text, files = await _read_message(request)
        title = _short_title(text)
        async with get_pool().acquire() as conn:
            if not await _ai_enabled(conn):
                raise HTTPException(503, AI_OFF_MSG)
            await _check_daily_limit(conn, user)
            conv_id = await conn.fetchval(
                "INSERT INTO ai_conversations (user_email, title) VALUES ($1, $2) RETURNING id",
                user["email"], title)
            await _accept_user_message(conn, conv_id, user, text, files)
            conv = await conn.fetchrow("SELECT * FROM ai_conversations WHERE id=$1", conv_id)
            return await _serialize(conn, conv)

    @router.get("/conversations/{conv_id}")
    async def get_conversation(conv_id: str, user: dict = Depends(require_user)):
        async with get_pool().acquire() as conn:
            conv = await _load_conv(conn, _conv_uuid(conv_id), user)
            out = await _serialize(conn, conv)
            if user.get("is_admin"):
                out["cost_usd"] = float(await conn.fetchval(
                    "SELECT COALESCE(SUM(cost_usd), 0) FROM ai_usage WHERE conversation_id=$1", conv["id"]))
            return out

    @router.get("/usage")
    async def usage_report(days: int = 30, user: dict = Depends(require_admin)):
        """Gasto com a IA nos últimos N dias: total, por empresa, por pessoa e por conversa."""
        days = max(1, min(int(days), 366))
        since = f"NOW() - INTERVAL '{days} days'"
        cols = """COUNT(DISTINCT u.conversation_id) AS conversas, COUNT(*) AS chamadas,
                  SUM(u.input_tokens + u.cache_write_tokens + u.cache_read_tokens) AS tokens_entrada,
                  SUM(u.output_tokens) AS tokens_saida, SUM(u.cost_usd) AS custo_usd"""
        async with get_pool().acquire() as conn:
            total = await conn.fetchrow(f"SELECT {cols} FROM ai_usage u WHERE u.created_at > {since}")
            by_company = await conn.fetch(
                f"""SELECT u.company AS chave, {cols} FROM ai_usage u WHERE u.created_at > {since}
                    GROUP BY u.company ORDER BY custo_usd DESC""")
            by_user = await conn.fetch(
                f"""SELECT u.user_email AS chave, {cols} FROM ai_usage u WHERE u.created_at > {since}
                    GROUP BY u.user_email ORDER BY custo_usd DESC LIMIT 100""")
            by_conv = await conn.fetch(
                f"""SELECT u.conversation_id, MAX(u.user_email) AS user_email,
                           COALESCE(MAX(c.title), '(conversa apagada)') AS titulo,
                           MIN(u.created_at) AS inicio, {cols}
                    FROM ai_usage u LEFT JOIN ai_conversations c ON c.id = u.conversation_id
                    WHERE u.created_at > {since}
                    GROUP BY u.conversation_id ORDER BY custo_usd DESC LIMIT 100""")

        def row(r):
            d = dict(r)
            for k in ("custo_usd",):
                d[k] = float(d[k] or 0)
            d["custo_brl"] = round(d["custo_usd"] * USD_BRL, 2)
            for k in ("tokens_entrada", "tokens_saida"):
                d[k] = int(d[k] or 0)
            if "conversation_id" in d:
                d["conversation_id"] = str(d["conversation_id"]) if d["conversation_id"] else None
            if "inicio" in d:
                d["inicio"] = _iso(d["inicio"])
            return d

        return {"days": days, "usd_brl": USD_BRL, "total": row(total),
                "by_company": [row(r) for r in by_company], "by_user": [row(r) for r in by_user],
                "by_conversation": [row(r) for r in by_conv]}

    @router.post("/conversations/{conv_id}/messages")
    async def send_message(conv_id: str, request: Request, user: dict = Depends(require_user)):
        text, files = await _read_message(request)
        cid = _conv_uuid(conv_id)
        async with get_pool().acquire() as conn:
            conv = await _load_conv(conn, cid, user)
            if conv["status"] == "processing":
                raise HTTPException(409, "A IA ainda está respondendo a mensagem anterior")
            await _check_daily_limit(conn, user)
            await _accept_user_message(conn, cid, user, text, files)
            conv = await conn.fetchrow("SELECT * FROM ai_conversations WHERE id=$1", cid)
            return await _serialize(conn, conv)


    @router.get("/conversations/{conv_id}/suggestions")
    async def publish_suggestions(conv_id: str, user: dict = Depends(require_user)):
        """Sugestões para publicar, tiradas do .rtm mais recente da conversa:
        o título escrito no relatório e palavras-chave para a busca."""
        cid = _conv_uuid(conv_id)
        async with get_pool().acquire() as conn:
            await _load_conv(conn, cid, user)
            row = await conn.fetchrow(
                "SELECT storage_key FROM ai_files WHERE conversation_id=$1 AND lower(original_name) LIKE '%.rtm' "
                "ORDER BY id DESC LIMIT 1", cid)
        if not row:
            return {"name": None, "keywords": []}
        data = await run_in_threadpool(get_object, row["storage_key"])
        title = rtm_title(data)
        return {"name": title, "keywords": rtm_keywords(data, title)}

    @router.post("/conversations/{conv_id}/publish")
    async def publish(
        conv_id: str,
        name: str = Form(...),
        category: str = Form(...),
        description: str = Form(""),
        application: str = Form("AUTOLAC"),
        keywords: str = Form(""),
        pdf_file: Optional[UploadFile] = File(None),
        img_file: Optional[UploadFile] = File(None),
        user: dict = Depends(require_admin),
    ):
        """Publica no repositório o .rtm e o .lab mais recentes da conversa,
        com o PDF de exemplo e o print opcionais (vindos do teste no cliente)."""
        cid = _conv_uuid(conv_id)
        name = (name or "").strip()
        if not name:
            raise HTTPException(400, "Nome obrigatório")
        attachments = []   # (role, nome, bytes, mime)
        for up, role, exts in ((pdf_file, "pdf", (".pdf",)), (img_file, "img", (".png", ".jpg", ".jpeg"))):
            if not up or not up.filename:
                continue
            ext = os.path.splitext(up.filename)[1].lower()
            if ext not in exts:
                raise HTTPException(400, f"'{up.filename}': envie um arquivo {' ou '.join(exts)}")
            data = await up.read(AI_MAX_FILE_MB * 1024 * 1024 + 1)
            if len(data) > AI_MAX_FILE_MB * 1024 * 1024:
                raise HTTPException(413, f"'{up.filename}' passa de {AI_MAX_FILE_MB} MB")
            attachments.append((role, _display_name(up.filename), data, _mime(up.filename)))
        async with get_pool().acquire() as conn:
            conv = await _load_conv(conn, cid, user)
            if not await conn.fetchval("SELECT 1 FROM categories WHERE name=$1", category):
                raise HTTPException(400, f"Categoria inexistente: {category}")
            picked = {}
            for role, ext in (("main", ".rtm"), ("extra", ".lab")):
                row = await conn.fetchrow(
                    "SELECT * FROM ai_files WHERE conversation_id=$1 AND lower(original_name) LIKE $2 "
                    "ORDER BY id DESC LIMIT 1", cid, f"%{ext}")
                if row:
                    picked[role] = row
            if "main" not in picked:
                raise HTTPException(400, "Esta conversa ainda não tem um arquivo .rtm")
            # Sem PDF no formulário, usa o PDF mais recente anexado na conversa.
            if not any(a[0] == "pdf" for a in attachments):
                pdf_row = await conn.fetchrow(
                    "SELECT * FROM ai_files WHERE conversation_id=$1 AND lower(original_name) LIKE '%.pdf' "
                    "ORDER BY id DESC LIMIT 1", cid)
                if pdf_row:
                    data = await run_in_threadpool(get_object, pdf_row["storage_key"])
                    attachments.append(("pdf", pdf_row["original_name"], data, "application/pdf"))

            report_id = uuid.uuid4()
            new_keys = []
            try:
                metas = []
                for role, row in picked.items():
                    data = await run_in_threadpool(get_object, row["storage_key"])
                    key = f"{report_id}/{role}/{uuid.uuid4().hex[:12]}-{_safe_name(row['original_name'])}"
                    await run_in_threadpool(put_object, data, key, "application/octet-stream")
                    new_keys.append(key)
                    metas.append((role, row["original_name"], key, len(data), "application/octet-stream"))
                for role, oname, data, mime in attachments:
                    key = f"{report_id}/{role}/{uuid.uuid4().hex[:12]}-{_safe_name(oname)}"
                    await run_in_threadpool(put_object, data, key, mime)
                    new_keys.append(key)
                    metas.append((role, oname, key, len(data), mime))
                async with conn.transaction():
                    await conn.execute(
                        """INSERT INTO reports (id, name, description, author, category, application, keywords)
                           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                        report_id, name, description.strip(), "Criado com IA (portal)",
                        category, application.strip(), keywords.strip())
                    for role, oname, key, size, mime in metas:
                        await conn.execute(
                            """INSERT INTO report_files (report_id, role, original_name, storage_key, mime_type, size_bytes)
                               VALUES ($1, $2, $3, $4, $5, $6)""",
                            report_id, role, oname, key, mime, size)
                    await conn.execute(
                        "UPDATE ai_conversations SET published_report_id=$1, updated_at=NOW() WHERE id=$2",
                        report_id, cid)
            except Exception:
                for key in new_keys:
                    delete_object(key)
                raise
        return {"report_id": str(report_id)}

    @router.get("/files/{file_id}")
    async def download(file_id: int, user: dict = Depends(require_user)):
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow(
                """SELECT f.*, c.user_email FROM ai_files f JOIN ai_conversations c ON c.id = f.conversation_id
                   WHERE f.id=$1""", file_id)
        if not row or (row["user_email"] != user["email"] and not user.get("is_admin")):
            raise HTTPException(404, "Arquivo não encontrado")
        data = await run_in_threadpool(get_object, row["storage_key"])
        return StreamingResponse(
            iter([data]), media_type="application/octet-stream",
            headers={"Content-Disposition": content_disposition(_display_name(row["original_name"]), True),
                     "X-Content-Type-Options": "nosniff"})

    @router.get("/messages/{message_id}/files.zip")
    async def download_message_zip(message_id: int, user: dict = Depends(require_user)):
        """Todos os arquivos de uma mensagem num .zip só (ex.: .rtm + .lab),
        para o navegador não pedir permissão de "vários downloads"."""
        async with get_pool().acquire() as conn:
            rows = await conn.fetch(
                """SELECT f.original_name, f.storage_key, c.user_email, c.title
                   FROM ai_files f JOIN ai_conversations c ON c.id = f.conversation_id
                   WHERE f.message_id=$1 ORDER BY f.id""", message_id)
        if not rows or (rows[0]["user_email"] != user["email"] and not user.get("is_admin")):
            raise HTTPException(404, "Arquivos não encontrados")
        buf = io.BytesIO()
        used = set()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for r in rows:
                name = _safe_name(r["original_name"])
                base, ext = os.path.splitext(name)
                n = 2
                while name in used:
                    name = f"{base}_{n}{ext}"; n += 1
                used.add(name)
                zf.writestr(name, await run_in_threadpool(get_object, r["storage_key"]))
        main = next((os.path.splitext(_safe_name(r["original_name"]))[0] for r in rows
                     if r["original_name"].lower().endswith(".rtm")), None)
        zip_name = f"{main or 'arquivos'}.zip"
        return StreamingResponse(
            iter([buf.getvalue()]), media_type="application/zip",
            headers={"Content-Disposition": content_disposition(zip_name, True),
                     "X-Content-Type-Options": "nosniff"})

    @router.post("/skill")
    async def upload_skill(file: UploadFile = File(...), user: dict = Depends(require_admin)):
        data = await file.read(MAX_SKILL_MB * 1024 * 1024 + 1)
        if len(data) > MAX_SKILL_MB * 1024 * 1024:
            raise HTTPException(413, f"A skill passa do limite de {MAX_SKILL_MB} MB")
        files, skill_name = parse_skill_zip(data)
        key = f"ai/skill/{uuid.uuid4().hex[:12]}-{_safe_name(file.filename or 'skill.zip')}"
        await run_in_threadpool(put_object, data, key, "application/zip")
        async with get_pool().acquire() as conn:
            await conn.execute(
                """INSERT INTO ai_skill (filename, storage_key, size_bytes, skill_name, uploaded_by)
                   VALUES ($1, $2, $3, $4, $5)""",
                _display_name(file.filename or "skill.zip"), key, len(data), skill_name, user["email"])
            synced, error = False, None
            if key_configured():
                try:
                    await _ensure_skill_synced(conn)
                    synced = True
                except Exception as e:
                    log.exception("falha ao enviar skill para a API")
                    error = f"{type(e).__name__}: {str(e)[:300]}"
        return {"name": skill_name, "files": len(files), "synced": synced, "sync_error": error}

    async def recover_interrupted():
        """No start: turnos que estavam rodando quando o processo caiu viram erro."""
        async with get_pool().acquire() as conn:
            ids = await conn.fetch("SELECT id FROM ai_conversations WHERE status='processing'")
            for r in ids:
                await conn.execute(
                    "INSERT INTO ai_messages (conversation_id, role, text) VALUES ($1, 'note', $2)",
                    r["id"], "A resposta foi interrompida (o portal reiniciou). Envie sua mensagem de novo.")
            await conn.execute(
                "UPDATE ai_conversations SET status='error', last_error='interrompido' WHERE status='processing'")

    router.recover_interrupted = recover_interrupted   # chamado no lifespan do main
    return router
